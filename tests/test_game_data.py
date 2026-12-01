import json
from urllib.error import HTTPError

import pytest
from fastapi.testclient import TestClient

from lolwiki.api import app
from lolwiki.catalog import build_facts, lookup, sync_versions
from lolwiki.config import get_settings
from lolwiki.game_data import sync_game_data

VERSION = "1.2.1"


def champion(cid, key, name="Example"):
    spells = [dict(id=f"{cid}{slot}", name=f"{slot} spell", description="Effect", cooldown=[8, 7], cost=[50, 60],
                   maxrank=2, tooltip="Deals {{ TotalDamage }} damage, {{ Mystery }} more.", effectBurn=[None],
                   vars=[], image={"full": f"{cid}{slot}.png"}) for slot in "QWER"]
    return dict(id=cid, key=key, name=name, title="the Test", tags=["Mage"], partype="Mana", stats={"hp": 600},
                passive={"name": "Passive", "description": "Effect", "image": {"full": "P.png"}}, spells=spells,
                image={"full": f"{cid}.png"}, skins=[{"num": 0, "name": "default", "chromas": False}])


def item(name, maps, **extra):
    return dict(name=name, gold={"total": 100}, stats={}, description="Steel", maps=maps, image={"full": "x.png"},
                **extra)


DDRAGON = {
    "championFull": {"data": {"Example": champion("Example", "999")}},
    "item": {"data": {"1001": item("Boots", {"11": True, "12": True}),
                      "3901": item("<rarityLegendary>Fire at Will</rarityLegendary><br><subtitleLeft>500</subtitleLeft>",
                                   {"11": False}),
                      "2008": item("", {"11": False}),
                      "1018": item("Cloak of Agility", {"11": True, "12": True, "453": True}),
                      "771018": item("Cloak of Agility", {"12": True, "453": True}),
                      "1501": item("Fortification (modern)", {"11": True})}},
    "runesReforged": [{"name": "Domination", "slots": [{"runes": [{"id": 9, "name": "Shock", "longDesc": "x"}]}]}],
    "summoner": {"data": {"SummonerFlash": dict(name="Flash", description="Blink", cooldown=[300],
                                                modes=["CLASSIC", "ARAM"], summonerLevel=7)}},
}
CLASSIC = {
    "championFull": {"data": {"Jade_Example": champion("Jade_Example", "60999")}},
    "item": {"data": {"1501": item("Fortification", {"453": True}),
                      "1018": item("Cloak of Agility", {"453": True})}},
    "summoner": {"data": {"SummonerFlash_Jade": dict(name="Flash", description="Blink", cooldown=[255],
                                                     modes=["JADE"], summonerLevel=1)}},
}


def bin_file(cid):
    calc = {"__type": "GameCalculation", "mFormulaParts": [
        {"__type": "NamedDataValueCalculationPart", "mDataValue": "Base"},
        {"__type": "StatByCoefficientCalculationPart", "mCoefficient": 0.5}]}
    return {f"Characters/{cid}/Spells/{cid}{slot}": {
        "__type": "SpellObject", "mScriptName": f"{cid}{slot}",
        "mSpell": {"DataValues": [{"name": "Base", "values": [0, 40, 80, 120, 160, 200, 240]}],
                   "mSpellCalculations": {"TotalDamage": calc}}} for slot in "QWER"}


def client_champion(key, name, alias, classic_skin=False):
    def skin(num, label, base=False):
        folder = f"/lol-game-data/assets/ASSETS/Characters/{alias}/Skins/S{num}"
        return dict(id=key * 1000 + num, name=label, isBase=base, uncenteredSplashPath=f"{folder}/splash_{num}.jpg",
                    splashPath=f"{folder}/centered_{num}.jpg", loadScreenPath=f"{folder}/load_{num}.jpg",
                    tilePath=f"{folder}/tile_{num}.jpg")
    skins = [skin(0, name, True)] + ([skin(301, f"Classic {name}")] if classic_skin else [])
    return dict(id=key, name=name, alias=alias, squarePortraitPath=f"/lol-game-data/assets/v1/champion-icons/{key}.png",
                skins=skins, spells=[], passive={})


CDRAGON = {
    "content-metadata.json": {"version": "1.2.123+test"},
    "game/data/characters/example/example.bin.json": bin_file("Example"),
    "game/data/characters/jade_example/jade_example.bin.json": bin_file("Jade_Example"),
    "plugins/rcp-be-lol-game-data/global/default/v1/champions/999.json": client_champion(999, "Example", "Example"),
    "plugins/rcp-be-lol-game-data/global/default/v1/champions/60999.json":
        client_champion(60999, "Example", "Jade_Example", classic_skin=True),
    "plugins/rcp-be-lol-game-data/global/default/v1/items.json":
        [{"id": 1001, "iconPath": "/lol-game-data/assets/ASSETS/Items/Icons2D/1001_Boots.png"}],
}


@pytest.fixture
def s(tmp_path, monkeypatch):
    for var, value in {"RAW_DIR": tmp_path / "raw", "DATABASE_PATH": tmp_path / "db.duckdb",
                       "WIKI_DIR": tmp_path / "wiki"}.items():
        monkeypatch.setenv(var, str(value))
    settings = get_settings()

    def download(url):
        if url.endswith("versions.json"):
            return json.dumps([VERSION] * 10).encode()
        if url.endswith("realms/euw.json"):
            return json.dumps({"v": VERSION}).encode()
        if "communitydragon" in url:
            relative = url.split("/1.2/", 1)[1]
            if relative not in CDRAGON:
                raise HTTPError(url, 404, "Not Found", None, None)
            return json.dumps(CDRAGON[relative]).encode()
        stem = url.rsplit("/", 1)[1][:-5]
        docs = CLASSIC if "/mode/classic/" in url else DDRAGON
        if stem not in docs:
            raise HTTPError(url, 403, "Forbidden", None, None)
        return json.dumps(docs[stem]).encode()

    sync_versions(settings, 1, download)
    assert sync_game_data(settings, 1, download, workers=2) == ["1.2"]
    build_facts(settings)
    return settings


def test_ability_values_and_client_art_in_profile(s):
    profile = TestClient(app).get("/api/entities/champions/Example").json()
    q = profile["current"]["facts"]["Q"]
    assert q["Tooltip"] == "Deals 40 / 80 (+ 50% AP) damage, {{ Mystery }} more."
    assert q["Values"] == {"TotalDamage": "40 / 80 (+ 50% AP)"} and q["Unresolved"] == ["Mystery"]
    assert profile["current"]["game_patch"] == "1.2"
    media = profile["current"]["media"]
    cd = "https://raw.communitydragon.org/1.2/plugins/rcp-be-lol-game-data/global/default/"
    assert media["source"] == "communitydragon" and media["icon"] == cd + "v1/champion-icons/999.png"
    assert media["splash"] == cd + "assets/characters/example/skins/s0/splash_0.jpg"
    assert [t["source"] for t in profile["history"]] == ["ddragon", "patch_notes", "game_data"]
    assert lookup(s, "Example")[0]["ability_values"] == "CommunityDragon 1.2"


def test_league_classic_variants_use_their_own_data_and_art(s):
    client = TestClient(app)
    jade = client.get("/api/entities/champions/Jade_Example", params={"mode": "classic"}).json()
    assert jade["game_mode"] == "League Classic" and jade["current"]["path"] == "facts/classic/champions/Jade_Example.md"
    assert jade["current"]["media"]["splash_skin"] == "301"  # the "Classic Example" skin
    assert jade["current"]["facts"]["Q"]["Values"]["TotalDamage"] == "40 / 80 (+ 50% AP)"
    classic_item = client.get("/api/entities/items/1501", params={"mode": "classic"}).json()
    assert classic_item["name"] == "Fortification"
    assert client.get("/api/entities/items/1501").json()["name"] == "Fortification (modern)"
    assert client.get("/api/entities/champions/Jade_Example").status_code == 404
    assert (s.wiki_dir / "facts" / "classic" / "items" / "fortification.md").exists()
    assert "Fire at Will" in (s.wiki_dir / "facts" / "items" / "fire-at-will.md").read_text(encoding="utf-8")


def test_mode_specific_variants_replace_generic_items(s):
    """Same item name, three variants: each mode lists only its most specific one."""
    client = TestClient(app)
    tree = {m["id"]: m for m in client.get("/api/modes").json()}
    cloaks = {mode: [(e["id"], e["mode"], e["path"]) for e in tree[mode]["groups"]["items"]
                     if e["name"] == "Cloak of Agility"] for mode in ("summoners-rift", "aram", "league-classic")}
    assert cloaks == {
        "summoners-rift": [("1018", "", "facts/items/cloak-of-agility.md")],
        "aram": [("771018", "", "facts/items/cloak-of-agility-aram.md")],
        "league-classic": [("1018", "classic", "facts/classic/items/cloak-of-agility.md")],
    }
    generic = client.get("/api/entities/items/1018").json()
    assert generic["game_modes"] == ["summoners-rift"] and generic["current"]["path"] == "facts/items/cloak-of-agility.md"
    page = (s.wiki_dir / "facts" / "items" / "cloak-of-agility.md").read_text(encoding="utf-8")
    assert "| Game modes | Summoner's Rift |" in page and "| Data Dragon map flags | 11, 12, 453 |" in page
    records = {(r["game_mode"], tuple(r["listed_in"])) for r in lookup(s, "Cloak of Agility")}
    assert records == {("Standard", ("Summoner's Rift",)), ("Standard", ("ARAM (Howling Abyss)",)),
                       ("League Classic", ("League Classic (Classic Rift)",))}


def test_mode_tree_and_pages(s):
    tree = {m["id"]: m for m in TestClient(app).get("/api/modes").json()}
    assert list(tree) == ["summoners-rift", "aram", "arena", "league-classic", "other"]
    ids = lambda mode, kind: [e["id"] for e in tree[mode]["groups"][kind]]  # noqa: E731
    assert ids("summoners-rift", "champions") == ["Example"] and ids("league-classic", "champions") == ["Jade_Example"]
    assert ids("summoners-rift", "items") == ["1001", "1018", "1501"]
    assert ids("aram", "items") == ["1001", "771018"]
    assert [e for e in tree["league-classic"]["groups"]["items"] if e["id"] == "1501"] == [
        {"id": "1501", "name": "Fortification", "mode": "classic", "path": "facts/classic/items/fortification.md"}]
    assert ids("summoners-rift", "runes") == ["9"] and ids("arena", "runes") == []
    assert ids("aram", "summoner-spells") == ["SummonerFlash"]
    assert ids("league-classic", "summoner-spells") == ["SummonerFlash_Jade"]
    assert sorted(ids("other", "items")) == ["2008", "3901"]
    assert {e["name"] for e in tree["other"]["groups"]["items"]} == {"#2008", "Fire at Will"}
    page = (s.wiki_dir / "facts" / "modes" / "league-classic" / "index.md").read_text(encoding="utf-8")
    assert "- [Example](../../classic/champions/Jade_Example.md)" in page
    champion_page = (s.wiki_dir / "facts" / "champions" / "Example.md").read_text(encoding="utf-8")
    assert "> Deals 40 / 80 (+ 50% AP) damage, {{ Mystery }} more." in champion_page
    assert "Values not available in the imported game data: `Mystery`." in champion_page
