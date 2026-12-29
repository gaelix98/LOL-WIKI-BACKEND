import json
from urllib.error import HTTPError

import pytest

from lolwiki.catalog import build_facts, champion_facts, sync_versions
from lolwiki.config import get_settings
from lolwiki.spell_text import resolve, tooltip, unresolved

# Examples from https://developer.riotgames.com/docs/lol ("Interpreting Spell Text").
AMUMU_Q = {"tooltip": "dealing {{ e1 }} <scaleAP>(+{{ a1 }})</scaleAP> magic damage and stunning for "
                      "{{ e2 }} second.",
           "effectBurn": [None, "80/130/180/230/280", "1", "1350"],
           "vars": [{"key": "a1", "link": "spelldamage", "coeff": [0.7]}]}
MUNDO_Q = {"resource": "{{ e3 }} Health", "cost": [0, 0, 0, 0, 0], "costBurn": "0",
           "effectBurn": ["", "80/130/180/230/280", "15/18/21/23/25", "50/60/70/80/90", "40", "2"]}


def test_documented_placeholders_are_resolved_and_others_kept():
    assert tooltip(AMUMU_Q) == "dealing 80/130/180/230/280 (+0.7) magic damage and stunning for 1 second."
    assert resolve(MUNDO_Q["resource"], MUNDO_Q) == "50/60/70/80/90 Health"
    soraka = {"resource": "10% Max Health, {{ cost }} Mana", "costBurn": "20/25/30/35/40"}
    assert resolve(soraka["resource"], soraka) == "10% Max Health, 20/25/30/35/40 Mana"
    assert resolve("{{ cost }} {{ abilityresourcename }}", {"costBurn": "60"}, "Energy") == "60 Energy"
    text = tooltip({"tooltip": "Deals {{ basedamage }}<br>%i:OnHit% <OnHit>On-Hit</OnHit> {{ e9 }}",
                    "effectBurn": [None]})
    assert text == "Deals {{ basedamage }}\nOn-Hit {{ e9 }}"
    assert unresolved(text) == ["basedamage", "e9"]


def spell(slot, cooldown):
    return dict(id=f"Example{slot}", name=f"{slot} spell", description="Effect", cooldown=cooldown,
                cost=[50, 60], costBurn="50/60", range=[600, 600], maxrank=2,
                tooltip="Deals {{ e1 }} damage.<br>Bonus {{ hidden }}.", effectBurn=[None, "10/20"],
                resource="{{ cost }} {{ abilityresourcename }}", vars=[],
                leveltip={"label": ["Damage"], "effect": ["{{ e1 }} -> {{ e1NL }}"]},
                image={"full": f"Example{slot}.png"})


def champion(hp, cooldown=(8, 7)):
    return dict(id="Example", key="999", name="Example", title="the Test", tags=["Mage"], partype="Mana",
                info={"attack": 2, "defense": 3, "magic": 9, "difficulty": 5},
                image={"full": "Example.png"}, lore="Born in <i>tests</i>.",
                allytips=["Stay safe."], enemytips=["Dodge Q."],
                skins=[{"num": 0, "name": "default", "chromas": True},
                       {"num": 1, "name": "Example (Ruby)", "chromas": False, "parentSkin": 0}],
                stats={"hp": hp, "hpperlevel": 100, "mp": 300, "mpperlevel": 40, "attackrange": 550,
                       "movespeed": 330},
                passive={"name": "Passive", "description": "Passive effect", "image": {"full": "Example_P.png"}},
                spells=[spell(slot, list(cooldown)) for slot in "QWER"])


VERSIONS = {"1.0.1": champion(600), "1.1.1": champion(650, (7, 6)), "1.2.1": champion(700)}


def test_champion_facts_keep_full_data_dragon_payload():
    facts = champion_facts(VERSIONS["1.0.1"])
    assert facts["Q"]["Tooltip"] == "Deals 10/20 damage.\nBonus {{ hidden }}."
    assert facts["Q"]["Resource"] == "50/60 Mana"
    assert facts["Q"]["Level up"] == ["Damage"] and facts["Q"]["Effect values"] == {"e1": "10/20"}
    assert facts["Ratings"]["magic"] == 9 and facts["Resource"] == "Mana" and facts["Key"] == "999"
    assert facts["Skins"] == {"0": {"Name": "default", "Chromas": True},
                              "1": {"Name": "Example (Ruby)", "Chromas": False, "Parent skin": 0}}
    assert "tests" in facts["Lore"] and "<i>" not in facts["Lore"]


@pytest.fixture
def wiki(tmp_path, monkeypatch):
    for var, value in {"RAW_DIR": tmp_path / "raw", "DATABASE_PATH": tmp_path / "db.duckdb",
                       "WIKI_DIR": tmp_path / "wiki"}.items():
        monkeypatch.setenv(var, str(value))
    realm = {"v": "1.1.1", "n": {"champion": "1.1.1", "item": "1.1.1", "summoner": "1.1.1"}}

    def download(url):
        if url.endswith("versions.json"):
            return json.dumps([*reversed(VERSIONS), *(f"0.{n}.1" for n in range(9, 0, -1))]).encode()
        if url.endswith("realms/euw.json"):
            return json.dumps(realm).encode()
        if "/mode/" in url:
            raise HTTPError(url, 403, "Forbidden", None, None)
        version, stem = url.split("/cdn/")[1].split("/")[0], url.rsplit("/", 1)[1][:-5]
        return json.dumps({
            "championFull": {"data": {"Example": VERSIONS[version]}},
            "item": {"data": {"1": dict(name="Boots", gold={"total": 300, "base": 300, "sell": 210,
                                                            "purchasable": True},
                                        stats={"PercentAttackSpeedMod": 0.25}, description="<stats>Speed</stats>",
                                        into=["2"], maps={"11": True}),
                              "2": dict(name="Greaves", gold={"total": 1100}, stats={}, description="Fast",
                                        **{"from": ["1", "1"]}),
                              "3": dict(name="Boots", gold={"total": 350, "base": 350, "sell": 245,
                                                            "purchasable": True},
                                        stats={"PercentAttackSpeedMod": 0.3}, description="Speed", maps={"12": True})}},
            "runesReforged": [{"name": "Domination", "slots": [{"runes": [
                {"id": 9, "key": "Shock", "name": "Shock", "icon": "perk/shock.png",
                 "shortDesc": "Short <b>text</b>", "longDesc": "Long<br>text"}]}]}],
            "summoner": {"data": {"SummonerFlash": dict(name="Flash", key="4", description="Blink",
                                                        tooltip="Blink {{ e1 }} units", effectBurn=[None, "400"],
                                                        cooldown=[300], range=[425], modes=["CLASSIC"],
                                                        summonerLevel=7)}},
        }[stem]).encode()

    s = get_settings()
    stale = s.wiki_dir / "facts" / "1.0.1" / "en_US" / "champions" / "Example.md"
    stale.parent.mkdir(parents=True)
    stale.write_text("old", encoding="utf-8")
    patches = s.wiki_dir / "knowledge" / "patches"
    patches.mkdir(parents=True)
    (patches / "26.1.md").write_text("# Patch 26.1\n\nPublished: 2026-01-10T18:00:00.000Z\n\n"
                                     "## Champions\n### Example\n- Q damage up.\n", encoding="utf-8")
    sync_versions(s, 3, download)
    assert build_facts(s) == 6
    return s, realm, download


def read(s, rel):
    return (s.wiki_dir / rel).read_text(encoding="utf-8")


def test_champion_page_follows_the_live_realm_version(wiki):
    s, _, _ = wiki
    page = read(s, "facts/champions/Example.md")
    sections = [line for line in page.splitlines() if line.startswith("## ")]
    assert sections == ["## Infobox", "## Base statistics", "## Abilities", "## Skins", "## Tips", "## Lore",
                        "## Patch history", "## References"]
    assert "Data Dragon 1.1.1 (en_US), live on realm EUW" in page
    assert "| Health | `hp`, `hpperlevel` | 650 | 100 |" in page
    assert "| Cooldown | 7 | 6 |" in page
    assert "> Deals 10/20 damage.\\\n> Bonus {{ hidden }}." in page
    assert "Values not available in Data Dragon: `hidden`." in page
    assert "| 1 | Example (Ruby) | Chroma of #0 | — |" in page
    assert "[champion/Example.json](https://ddragon.leagueoflegends.com/cdn/1.1.1/data/en_US/champion/Example.json)" in page
    assert "mentioned in [26.1](../../knowledge/patches/26.1.md)" in page

    history = read(s, "facts/champions/Example/patch-history.md")
    assert "[Overview](../Example.md) | **Patch history**" in history
    assert "| Stats / hp | 650 | 700 |" in history and "| Stats / hp | 600 | 650 |" in history
    assert "[Patch 26.1 notes](../../../knowledge/patches/26.1.md) · published 2026-01-10." in history
    assert "Q damage up" not in history  # knowledge text is linked, not copied into the facts layer


def test_items_runes_spells_index_pruning_and_determinism(wiki):
    s, realm, download = wiki
    # Items, runes and summoner spells are named after their slug, not their numeric ID.
    item = read(s, "facts/items/boots.md")
    assert "| `PercentAttackSpeedMod` | 0.25 | 25% |" in item
    assert "- Builds into: [Greaves](greaves.md)." in item
    assert "- Builds from: [Boots](boots.md) ×2." in read(s, "facts/items/greaves.md")
    assert "## Other versions" in item
    assert "| [Boots (Standard data, ID 3)](boots-aram.md) | ARAM (Howling Abyss) | 350 | 350 | 245 |" in item
    assert "(this page)" in item and "## Other versions" not in read(s, "facts/items/greaves.md")
    assert "[Boots (Standard data, ID 1)](boots.md)" in read(s, "facts/items/boots-aram.md")
    rune = read(s, "facts/runes/shock.md")
    assert "Keystone (slot 0)" in rune and "Short text" in rune and "Long\\\ntext" in rune
    assert "> Blink 400 units" in read(s, "facts/summoner-spells/flash.md")
    index = read(s, "facts/index.md")
    assert "- [Example](champions/Example.md)" in index and "- [Boots](items/boots.md)" in index
    assert "facts/index.md" in read(s, "index.md")
    assert not (s.wiki_dir / "facts" / "1.0.1").exists()
    assert (s.wiki_dir / "knowledge" / "patches" / "26.1.md").exists()

    snapshot = {p: p.read_bytes() for p in s.wiki_dir.rglob("*.md")}
    build_facts(s)
    assert {p: p.read_bytes() for p in s.wiki_dir.rglob("*.md")} == snapshot

    realm.update(v="9.9.9", n={"champion": "9.9.9"})
    from lolwiki.catalog import sync_realm
    sync_realm(s, download)
    build_facts(s)
    page = read(s, "facts/champions/Example.md")
    assert "Realm EUW declares 9.9.9, which is not imported" in page and "| Health | `hp`, `hpperlevel` | 700 |" in page
