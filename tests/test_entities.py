import json
from urllib.error import HTTPError

import pytest
from fastapi.testclient import TestClient

from lolwiki.api import app
from lolwiki.catalog import sync_versions
from lolwiki.config import get_settings
from lolwiki.entities import diff


def champion(cooldown):
    spells = [dict(name=f"{slot} spell", description="Effect", cost=[50], cooldown=cooldown if slot == "W" else [5])
              for slot in "QWER"]
    return dict(name="Example", title="the Test", tags=["Mage"], stats={"hp": 600},
                passive={"name": "Passive", "description": "Effect"}, spells=spells)


VERSIONS = {
    # oldest → newest
    "1.0.1": dict(cooldown=[20, 18, 16], items={"1": {"11": True}}, flash=True),
    "1.1.1": dict(cooldown=[20, 18, 16], items={"1": {"11": True, "30": False}, "2": {"11": True}}, flash=True),
    "1.2.1": dict(cooldown=[18, 16, 14], items={"1": {"11": True, "30": False}, "2": {"11": True}}, flash=False),
}


@pytest.fixture
def client(tmp_path, monkeypatch):
    for var, value in {"RAW_DIR": tmp_path / "raw", "DATABASE_PATH": tmp_path / "db.duckdb",
                       "WIKI_DIR": tmp_path / "wiki"}.items():
        monkeypatch.setenv(var, str(value))

    def download(url):
        if url.endswith("versions.json"):
            # Data Dragon feeds list ≥ 10 versions; only the newest 3 get imported.
            return json.dumps([*reversed(VERSIONS), *(f"0.{n}.1" for n in range(9, 0, -1))]).encode()
        if url.endswith("realms/euw.json"):
            return json.dumps({"v": "1.2.1", "n": {"champion": "1.2.1", "summoner": "1.2.1"}}).encode()
        if "/mode/" in url:
            raise HTTPError(url, 403, "Forbidden", None, None)
        version, stem = url.split("/cdn/")[1].split("/")[0], url.rsplit("/", 1)[1][:-5]
        spec = VERSIONS[version]
        docs = {
            "championFull": {"data": {"Example": champion(spec["cooldown"])}},
            "item": {"data": {key: dict(name=f"Item {key}", gold={"total": 100}, stats={}, description="Steel",
                                        maps=maps) for key, maps in spec["items"].items()}},
            "runesReforged": [{"name": "Style", "slots": [{"runes": [{"id": 9, "name": "Rune", "longDesc": "x"}]}]}],
            "summoner": {"data": {key: dict(name=key, description="Blink", cooldown=[300], modes=["CLASSIC"],
                                            summonerLevel=7) for key in (["Flash"] if spec["flash"] else ["Heal"])}},
        }
        return json.dumps(docs[stem]).encode()

    s = get_settings()
    sync_versions(s, 3, download)
    notes = s.wiki_dir / "knowledge" / "patches"
    notes.mkdir(parents=True)
    (notes / "26.2.md").write_text("# Patch 26.2\n\nPublished: 2026-02-01T18:00:00.000Z\n\n"
                                   "## Champions\n### Example\n- W cooldown: 20 ⇒ 18\n", encoding="utf-8")
    (notes / "26.1.md").write_text("# Patch 26.1\n\n## Arena\n- Example is now playable.\n", encoding="utf-8")
    return TestClient(app)


def test_champion_profile_has_current_state_and_both_tracks(client):
    profile = client.get("/api/entities/champions/Example").json()
    assert profile["name"] == "Example"
    assert profile["current"]["version"] == "1.2.1"
    assert profile["current"]["live_version"] == "1.2.1" and profile["current"]["realm"] == "euw"
    assert profile["current"]["path"] == "facts/champions/Example.md"
    assert profile["current"]["facts"]["W"]["Cooldown"] == [18, 16, 14]

    data, notes, game = profile["history"]
    assert game == {"source": "game_data", "coverage": [], "entries": []}
    assert data["source"] == "ddragon" and data["coverage"] == ["1.0.1", "1.1.1", "1.2.1"]
    assert [(e["version"], e["event"], e["path"]) for e in data["entries"]] == [
        ("1.2.1", "changed", "facts/champions/Example/patch-history.md")]
    assert data["entries"][0]["changes"] == [
        {"field": "W / Cooldown", "change": "changed", "before": [20, 18, 16], "after": [18, 16, 14]}]

    assert notes["source"] == "patch_notes" and notes["coverage"] == ["26.1", "26.2"]
    newest = notes["entries"][0]
    assert (newest["version"], newest["event"], newest["path"]) == ("26.2", "mentioned", "knowledge/patches/26.2.md")
    assert newest["published_at"].startswith("2026-02-01T18:00")
    assert newest["notes"] == [{"group": "Summoner's Rift / Main Game",
                                "items": [{"context": "Champions / Example", "text": "W cooldown: 20 ⇒ 18"}]}]
    assert notes["entries"][1]["notes"][0]["group"] == "Arena"


def test_introduced_removed_and_empty_noise(client):
    item = client.get("/api/entities/items/2").json()
    assert [(e["version"], e["event"]) for e in item["history"][0]["entries"]] == [("1.1.1", "introduced")]

    # Map "30": false appearing in 1.1.1 is not a change.
    assert client.get("/api/entities/items/1").json()["history"][0]["entries"] == []

    flash = client.get("/api/entities/summoner-spells/Flash").json()
    assert flash["current"]["version"] == "1.1.1"
    assert flash["current"]["latest_catalog"] == "1.2.1"
    assert [(e["version"], e["event"]) for e in flash["history"][0]["entries"]] == [("1.2.1", "removed")]


def test_unknown_entities(client):
    assert client.get("/api/entities/champions/Nobody").status_code == 404
    assert client.get("/api/entities/skins/Example").status_code == 422


def test_diff_orders_fields_and_reports_removals():
    assert diff({"a": 1, "gone": "x", "flag": False}, {"a": 2, "new": [1]}) == [
        {"field": "a", "change": "changed", "before": 1, "after": 2},
        {"field": "new", "change": "added", "before": None, "after": [1]},
        {"field": "gone", "change": "removed", "before": "x", "after": None},
    ]
