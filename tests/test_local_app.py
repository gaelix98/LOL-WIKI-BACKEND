import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from lolwiki import agent
from lolwiki.api import app
from lolwiki.catalog import build_facts, lookup, sync_catalog
from lolwiki.config import get_settings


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
                                                modes=["CLASSIC"], summonerLevel=7)}}}
    def download(url):
        return json.dumps(docs[url.rsplit("/", 1)[1][:-5]]).encode()
    sync_catalog(s, download)
    assert build_facts(s) == 4
    return s, download


def test_catalog_reuse_integrity_and_pages(local):
    s, download = local
    def cached(url):
        assert url.endswith("versions.json")
        return download(url)
    page = s.wiki_dir / lookup(s, "Example")[0]["path"]
    before = page.read_bytes()
    sync_catalog(s, cached)
    build_facts(s)
    assert page.read_bytes() == before
    next(s.raw_dir.rglob("item.json")).write_bytes(b"changed")
    with pytest.raises(ValueError, match="digest"):
        sync_catalog(s, cached)


def test_ten_catalogs_are_browsable_and_latest_is_not_last_import(local):
    from lolwiki.catalog import sync_versions, status
    s, download = local
    feed = [f"1.{n}.1" for n in range(10, -1, -1)]
    seen = []
    def historical(url):
        seen.append(url)
        return json.dumps(feed).encode() if url.endswith("versions.json") else download(url)
    assert sync_versions(s, 10, historical) == feed[:10]
    assert not any("/cdn/1.0.1/" in url for url in seen)
    build_facts(s)
    assert status(s)["version"] == feed[0] == lookup(s, "Example")[0]["version"]
    for v in feed[:10]:
        assert (s.wiki_dir / "facts" / v / "en_US" / "champions" / "Example.md").exists()
        assert v in (s.wiki_dir / "index.md").read_text()


def test_web_search_reader_chat(local, monkeypatch):
    s, _ = local
    client = TestClient(app)
    assert client.get("/api/status").json()["counts"]["runes"] == 1
    assert "Example" in client.get("/api/champions").json()
    assert "Ask Gemini" in client.get("/").text
    hits = client.get("/api/search", params={"q": "attackrange"}).json()
    assert "550" in client.get("/api/wiki/" + hits[0]["path"]).text
    assert client.get("/api/wiki/missing.md").status_code == 404
    assert client.get("/api/wiki").json()
    replies = iter([{"entity": "Example", "query": "attackrange"},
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
