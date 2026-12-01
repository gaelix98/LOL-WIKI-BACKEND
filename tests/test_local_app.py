import json
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest
from fastapi.testclient import TestClient

from lolwiki import agent
from lolwiki.api import app
from lolwiki.catalog import build_facts, lookup, sync_catalog
from lolwiki.config import Settings, get_settings


@pytest.fixture
def local(tmp_path, monkeypatch):
    for var, value in {"RAW_DIR": tmp_path / "raw", "DATABASE_PATH": tmp_path / "db.duckdb",
                       "WIKI_DIR": tmp_path / "wiki", "GEMINI_API_KEY": "test-only"}.items():
        monkeypatch.setenv(var, str(value))
    s = get_settings()
    spells = [dict(name=x, description=x, cost=[1], cooldown=[2]) for x in "QWER"]
    champ = dict(name="Example", title="Test", tags=["Mage"], stats={"attackrange": 550},
                 passive={"name": "Passive", "description": "Effect"}, spells=spells)
    docs = {"versions": ["1.0.1"] * 10, "championFull": {"data": {"Example": champ}},
            "item": {"data": {"1": dict(name="Sword", gold={"total": 50}, stats={}, description="Steel")}},
            "runesReforged": [{"name": "Style", "slots": [{"runes": [
                {"id": 9, "name": "Rune", "longDesc": "Effect"}]}]}],
            "summoner": {"data": {"Flash": dict(name="Flash", description="Blink", cooldown=[300],
                                                modes=["CLASSIC"], summonerLevel=7)}},
            "euw": {"v": "1.0.1", "n": {"champion": "1.0.1"}}}
    def download(url):
        if "/mode/" in url:
            raise HTTPError(url, 403, "Forbidden", None, None)
        return json.dumps(docs[url.rsplit("/", 1)[1][:-5]]).encode()
    sync_catalog(s, download)
    assert build_facts(s) == 4
    return s, download


def test_catalog_reuse_integrity_and_pages(local):
    s, download = local
    def cached(url):
        assert url.endswith(("versions.json", "realms/euw.json"))
        return download(url)
    page = s.wiki_dir / lookup(s, "Example")[0]["path"]
    before = page.read_bytes()
    sync_catalog(s, cached)
    build_facts(s)
    assert page.read_bytes() == before
    next(s.raw_dir.rglob("item.json")).write_bytes(b"changed")
    with pytest.raises(ValueError, match="digest"):
        sync_catalog(s, cached)


def test_ten_catalogs_have_one_canonical_page_per_entity(local):
    from lolwiki.catalog import sync_versions, status
    s, download = local
    feed = [f"1.{n}.1" for n in range(10, -1, -1)]
    seen = []
    def historical(url):
        seen.append(url)
        if url.endswith("versions.json"):
            return json.dumps(feed).encode()
        if url.endswith("euw.json"):
            return json.dumps({"v": feed[0], "n": {"champion": feed[0]}}).encode()
        return download(url)
    assert sync_versions(s, 10, historical) == feed[:10]
    assert not any("/cdn/1.0.1/" in url for url in seen)
    build_facts(s)
    assert status(s)["version"] == feed[0] == lookup(s, "Example")[0]["version"]
    assert status(s)["realm"] == dict(name="euw", version=feed[0], data={"champion": feed[0]}, imported=True)
    pages = sorted(p.relative_to(s.wiki_dir / "facts").as_posix() for p in (s.wiki_dir / "facts").rglob("*.md")
                   if "modes" not in p.parts)
    assert pages == ["champions/Example.md", "champions/Example/patch-history.md", "index.md",
                     "items/sword.md", "items/sword/patch-history.md", "runes/rune.md", "runes/rune/patch-history.md",
                     "summoner-spells/flash.md", "summoner-spells/flash/patch-history.md"]
    history = (s.wiki_dir / "facts" / "champions" / "Example" / "patch-history.md").read_text(encoding="utf-8")
    assert all(v in history for v in [*feed[:10], "1.0.1"])
    assert "live on realm EUW" in (s.wiki_dir / "facts" / "champions" / "Example.md").read_text(encoding="utf-8")


def test_web_search_reader_chat(local, monkeypatch):
    s, _ = local
    client = TestClient(app)
    assert client.get("/api/status").json()["counts"]["runes"] == 1
    assert "Example" in client.get("/api/champions").json()
    assert "Ask Gemini" in client.get("/").text
    hits = client.get("/api/search", params={"q": "attackrange"}).json()
    assert "550" in client.get("/api/wiki/" + hits[0]["path"]).text
    assert client.get("/api/wiki/facts/champions/Example/patch-history.md").status_code == 200
    assert client.get("/api/wiki/missing.md").status_code == 404
    assert client.get("/api/wiki").json()
    replies = iter([{"action": "lookup", "reason": "Catalog facts.", "entity": "Example"},
                    {"action": "answer", "reason": "Range found."},
                    {"answer": "Data Dragon 1.0.1: 550 [1].", "citations": [1], "supported": True}])
    class Client:
        def __init__(self, **kwargs):
            self.models = SimpleNamespace(generate_content=lambda **kw: SimpleNamespace(text=json.dumps(next(replies))))
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
    monkeypatch.setattr(agent.genai, "Client", Client)
    r = client.post("/api/chat", json={"question": "What is Example's range?"})
    assert r.status_code == 200
    assert r.json()["sources"][0]["path"] == lookup(s, "Example")[0]["path"]


def test_chat_trace_prints_to_terminal_without_logging_configuration(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(agent.logger, "handlers", [])
    monkeypatch.setattr(agent.logger, "propagate", False)
    settings = Settings(_env_file=None, gemini_api_key="test-only", wiki_dir=tmp_path)
    with pytest.raises(ValueError, match="1-2000"):
        agent.ask(settings, " ")
    output = capsys.readouterr().err
    assert '"event": "request.started"' in output
    assert '"reason": "invalid_question"' in output
    assert '"event": "request.failed"' in output
