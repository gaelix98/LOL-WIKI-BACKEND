import json
from dataclasses import replace
from urllib.parse import parse_qs, urlparse

import duckdb
import pytest

from lolwiki import lore
from lolwiki.agent import Navigation, Step
from lolwiki.config import Settings
from lolwiki.ingestion.lore import OFFICIAL_WIKI, sync_cdragon, sync_riot, sync_wiki
from lolwiki.lore import Revision, classify
from lolwiki.lore_compiler import Passage, Passages, compile_document, compile_lore
from lolwiki.wiki_pages import prune

BIO = ("Ahri was a mystery to herself for most of her life, the history of her vastayan tribe nearly lost to time. "
       "She ran with icefoxes in the northern reaches of Shon-Xan and felt drawn to the world of mortals.")
NEW_BIO = BIO + " Years later she learned that her ancestors were the Vesani, a vastayan tribe long thought extinct."
OLD_STAMP, NEW_STAMP = "2026-01-01T00:00:00+00:00", "2026-06-01T00:00:00+00:00"


def champion(bio):
    return {"champion": {"name": "Ahri", "title": "the Nine-Tailed Fox", "associated-faction-slug": "ionia",
                         "races": [{"slug": "vastaya"}],
                         "biography": {"full": f"<p>{bio}</p><p>Second paragraph about Ahri and the icefoxes she loved.</p>",
                                       "short": "<p>A fox-like vastaya.</p>", "quote": "Emotions are volatile.",
                                       "quote-author": "Ahri"}},
            "modules": [{"type": "story-preview", "story-slug": "a-fair-trade", "title": "A Fair Trade"}]}


def riot_download(bio):
    docs = {
        "search/index.json": {"champions": [{"slug": "ahri"}], "factions": [{"slug": "ionia"}]},
        "champions/ahri/index.json": champion(bio),
        "factions/ionia/index.json": {"name": "Ionia", "faction": {"name": "Ionia", "overview": {
            "short": "<p>Ionia is a land of wild magic and spirits.</p>"}}},
        "comics/index.json": {"sections": {"recent": {"title": "Recently Added", "data": [
            {"title": "Convince Me", "description": "<p>Xayah searches for allies.</p>", "url": "/comic/sg/issue-1"}]}}},
        "story/a-fair-trade/index.json": {"release-date": "2017-04-23T15:00:00.000Z", "story": {
            "title": "A Fair Trade", "story-sections": [{"title": None, "featured-champions": [{"name": "Ahri"}],
                                                          "story-subsections": [{"content": "<p>A fox bargains.</p>"}]}]}},
        "races/vastaya/index.json": {"race": {"name": "Vastaya", "overview": {"short": "<p>Spirit-touched people.</p>"}}},
    }
    return lambda url: json.dumps(docs[url.split("/en_us/")[1]]).encode()


def cdragon_download(url):
    docs = {
        "universes": [{"id": 0, "name": "", "description": "", "skinSets": []},
                      {"id": 100, "name": "Star Guardian", "description": "Magical girls.", "skinSets": [20]}],
        "skinlines": [{"id": 20, "name": "Star Guardian Season 2", "description": "Guardians return."},
                      {"id": 30, "name": "Pool Party", "description": "Summer fun."}],
        "skins": {
            "103001": {"id": 103001, "name": "Star Guardian Ahri", "description": "A charismatic captain.",
                       "skinLines": [{"id": 20}]},
            "103002": {"id": 103002, "name": "Pool Party Ahri", "description": "Sunny day.",
                       "skinLines": [{"id": 30}]},
            "103003": {"id": 103003, "name": "Standalone Ahri", "description": "No skinline assigned."},
        },
        "champion-summary": [{"id": -1, "name": "None"}, {"id": 103, "name": "Ahri"}],
    }
    return json.dumps(docs[url.rsplit("/", 1)[1][:-5]]).encode()


WIKI_PAGES = {
    "Universe:Old Thing": (["Old lore", "Non-canonical lore"], "An old thing that the first lore described. " * 4),
    "Universe:Star Guardian": (["Alternate Universe"], "Star Guardians defend the cosmos. " * 4),
    "Universe:Timeline": (["Lore", "Articles with canonical inconsistencies"], "== Calendar ==\nThe Noxian calendar mentions Ahri. " * 3),
    "Universe:Ahri (Legacy)": (["Old Legacy lore"], "The old Ahri biography. " * 4),
    "Universe:Declared": (["Non-canonical lore"], "Declared non-canonical by the wiki. " * 4),
}


def wiki_download(url):
    query = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    if query.get("list") == "categorymembers":
        category = query["cmtitle"].removeprefix("Category:")
        members = [{"title": t} for t, (cats, _) in WIKI_PAGES.items() if category in cats]
        return json.dumps({"query": {"categorymembers": members}}).encode()
    pages = []
    for i, title in enumerate(query["titles"].split("|"), 1):
        cats, text = WIKI_PAGES[title]
        pages.append({"pageid": 1000 + list(WIKI_PAGES).index(title), "title": title, "extract": text,
                      "categories": [{"title": f"Category:{c}"} for c in cats],
                      "revisions": [{"revid": 5000 + i, "timestamp": "2026-03-01T10:00:00Z"}]})
    return json.dumps({"query": {"pages": pages}}).encode()


@pytest.fixture
def settings(tmp_path):
    return Settings(_env_file=None, raw_dir=tmp_path / "raw", wiki_dir=tmp_path / "wiki",
                    database_path=tmp_path / "db.duckdb", gemini_api_key="test-key-not-for-logs")


@pytest.fixture
def site():
    return replace(OFFICIAL_WIKI, categories=("Old lore", "Old Legacy lore", "Non-canonical lore", "Alternate Universe",
                                                "Lore"), titles=("Universe:Timeline",))


@pytest.fixture
def built(settings, site):
    sync_riot(settings, riot_download(BIO), now=lambda: OLD_STAMP)
    sync_cdragon(settings, cdragon_download, now=lambda: OLD_STAMP)
    sync_wiki(settings, site, wiki_download)
    lore.build(settings)
    return settings


def docs(settings, **where):
    with duckdb.connect(str(settings.database_path), read_only=True) as db:
        return [d for d in lore.load_documents(db) if all(d[k] == v for k, v in where.items())]


def rev(key, as_of, source="lol-wiki", text="text", categories=(), subject="same", kind="article"):
    return Revision(key, kind, subject, key, text, source, "https://example.org", as_of, "sha", as_of, "CC BY-SA",
                    categories=tuple(categories))


def test_status_rules_follow_the_source(built):
    status = {d["title"]: (d["status"], d["universe"]) for d in docs(built, is_current=True)}
    assert status["Ahri, the Nine-Tailed Fox"] == ("canon", None)
    assert status["Star Guardian Season 2"] == ("multiverse", "Star Guardian")
    assert status["Pool Party"] == ("multiverse", lore.GENERIC_MULTIVERSE)  # skinline without universe: generic
    assert status["Old Thing"][0] == "retconned"  # old lore wins over the non-canonical category
    assert status["Declared"][0] == "non-canon"  # only when the source says so
    assert status["Star Guardian"] == ("multiverse", "Star Guardian")
    assert status["Timeline"][0] == "canon"
    assert docs(built, title="Timeline")[0]["inconsistent"]
    legacy = docs(built, title="Ahri (Legacy)")[0]
    assert legacy["status"] == "retconned" and legacy["superseded_by_key"] == "riot:champion:ahri"


def test_newer_version_prevails_and_old_one_is_retconned(settings):
    sync_riot(settings, riot_download(BIO), now=lambda: OLD_STAMP)
    lore.build(settings)
    assert [d["status"] for d in docs(settings, doc_key="riot:champion:ahri")] == ["canon"]
    sync_riot(settings, riot_download(NEW_BIO), now=lambda: NEW_STAMP)
    lore.build(settings)
    old, new = sorted(docs(settings, doc_key="riot:champion:ahri"), key=lambda d: d["as_of"])
    assert (new["is_current"], new["status"]) == (True, "canon") and "Vesani" in new["text"]
    assert (old["is_current"], old["status"]) == (False, "retconned")
    assert (old["superseded_by_key"], old["superseded_by_sha"]) == (new["doc_key"], new["sha256"])
    current = (settings.wiki_dir / new["page"]).read_text(encoding="utf-8")
    previous = (settings.wiki_dir / old["page"]).read_text(encoding="utf-8")
    assert "Canon status: **canon**" in current and "Earlier versions (retconned)" in current and "Vesani" in current
    assert "Canon status: **retconned**" in previous and "Superseded by:" in previous and "Vesani" not in previous
    assert lore.lore_meta(settings.wiki_dir, old["page"]) == {"canon_status": "retconned"}


def test_recency_only_applies_to_the_same_source_and_subject():
    older, newer = rev("wiki:1", "2025-01-01"), rev("wiki:2", "2026-01-01")
    other_source = rev("fandom:3", "2020-01-01", source="fandom")
    result = {d.rev.doc_key: d for d in classify([older, newer, other_source])}
    assert (result["wiki:1"].status, result["wiki:1"].superseded_by) == ("retconned", result["wiki:2"].id)
    assert result["wiki:2"].status == "canon" and result["fandom:3"].status == "canon"
    # an outdated revision of non-canon content keeps its status
    first = rev("wiki:4", "2025-01-01", categories=["Non-canonical lore"])
    second = rev("wiki:4", "2026-01-01", text="changed", categories=["Non-canonical lore"])
    by_current = {d.current: d for d in classify([first, second])}
    assert by_current[False].status == by_current[True].status == "non-canon"


def test_build_is_deterministic_and_owns_only_lore(built):
    def snapshot():
        return {p.relative_to(built.wiki_dir).as_posix(): p.read_bytes()
                for p in (built.wiki_dir / lore.LORE_ROOT).rglob("*.md")}
    first = snapshot()
    stray = built.wiki_dir / lore.LORE_ROOT / "stray.md"
    stray.write_text("# Stray\n", encoding="utf-8")
    lore.build(built)
    assert snapshot() == first and not stray.exists()
    assert {"facts/lore/index.md", "facts/lore/canon.md", "facts/lore/champions/ahri.md",
            "facts/lore/universes/generic-multiverse.md", "facts/lore/media/comics.md"} <= first.keys()
    assert "Region: [Ionia](../regions/ionia.md)" in first["facts/lore/champions/ahri.md"].decode()


def test_facts_prune_never_deletes_lore(tmp_path):
    facts = tmp_path / "facts"
    (facts / "lore").mkdir(parents=True)
    (facts / "lore" / "index.md").write_text("# Lore\n", encoding="utf-8")
    (facts / "old.md").write_text("# Old\n", encoding="utf-8")
    prune(facts, set())
    assert (facts / "lore" / "index.md").exists() and not (facts / "old.md").exists()


def test_pages_declare_status_and_navigation_exposes_it(built):
    assert lore.lore_meta(built.wiki_dir, "facts/lore/universes/star-guardian.md") == {
        "canon_status": "multiverse", "universe": "Star Guardian"}
    assert lore.lore_meta(built.wiki_dir, "facts/champions/Ahri.md") == {}
    ahri_page = (built.wiki_dir / "facts/lore/champions/ahri.md").read_text(encoding="utf-8")
    timeline_page = (built.wiki_dir / "facts/lore/articles/timeline.md").read_text(encoding="utf-8")
    assert "Snapshot fetched: 2026-01-01 (source does not publish a revision date)" in ahri_page
    assert "Revision as of:" not in ahri_page
    assert "Revision as of: 2026-03-01" in timeline_page
    assert "## Related articles & media" in ahri_page
    assert "[Timeline](../articles/timeline.md) — canon (lol-wiki)" in ahri_page
    assert "[Ahri (Legacy)](../articles/ahri-legacy.md) — retconned (lol-wiki)" in ahri_page
    sg_page = (built.wiki_dir / "facts/lore/universes/star-guardian.md").read_text(encoding="utf-8")
    gm_page = (built.wiki_dir / "facts/lore/universes/generic-multiverse.md").read_text(encoding="utf-8")
    assert "#### Star Guardian Ahri" in sg_page and "A charismatic captain." in sg_page
    assert "#### Standalone Ahri" in gm_page and "No skinline assigned." in gm_page
    assert "[Star Guardian](../universes/star-guardian.md) — multiverse (skin universe)" in ahri_page
    nav = Navigation(built, "test")
    observation = nav.run(Step(action="read", reason="lore", path="facts/lore/champions/ahri.md", sections=[0]))
    assert "error" not in observation
    assert nav.records[0]["canon_status"] == "canon"


def generate(settings, article):
    return Passages(items=[Passage(id=r["id"], text=f"Summary: {r['text'][:40]}", evidence=r["text"].split()[0])
                           for r in json.loads(article)])


def test_compiler_inherits_status_verifies_evidence_and_caches(built):
    pages, failed = compile_lore(built, limit=1, kind="champion", generate=generate)
    assert not failed and len(pages) == 1
    path, cached = pages[0]
    text = path.read_text(encoding="utf-8")
    assert not cached and "Canon status: **canon**" in text and "- Summary: " in text
    assert path.relative_to(built.wiki_dir).as_posix() == "knowledge/lore/champions/ahri.md"
    assert compile_lore(built, limit=1, kind="champion", generate=generate)[0] == []  # up to date
    path.unlink()
    assert compile_lore(built, limit=1, kind="champion", generate=generate)[0][0][1]  # rebuilt from the cache

    def invented(settings, article):
        return Passages(items=[Passage(id=r["id"], text="x", evidence="nowhere") for r in json.loads(article)])

    with duckdb.connect(str(built.database_path)) as db:
        document = next(d for d in lore.load_documents(db) if d["doc_key"] == "riot:region:ionia")
        document = dict(document, text="Ionia keeps spirits. " * 12)
        with pytest.raises(ValueError, match="evidence"):
            compile_document(built, db, document, {}, [], invented)
    assert not (built.wiki_dir / "knowledge/lore/regions/ionia.md").exists()


def test_html_to_text_drops_comments_and_lua_errors():
    from lolwiki.ingestion.lore import html_to_text

    html = (
        "<div><p>Ryze hunts World Runes.</p>"
        "<span class='scribunto-error'>Lua error in Module:LoRData at line 649: nil</span>"
        "<span class='error'>Lua error in Module:LoRCosmetics at line 10: nil</span>"
        "<!-- NewPP limit report Cached time: 20261209 -->"
        "<!-- Saved in parser cache with key foo --></div>"
    )
    text = html_to_text(html)
    assert "Ryze hunts World Runes." in text
    assert "NewPP limit report" not in text
    assert "Saved in parser cache" not in text
    assert "Lua error" not in text


def test_sections_the_extract_leaves_empty_are_filled_from_the_rendered_html(settings):
    from lolwiki.ingestion.lore import empty_sections, html_sections

    extract = ("Star Guardians protect the stars. " * 3 +
               "\n\n\n== History ==\n\n\n=== New Stars ===\n\n\n== Trivia ==\n\n\n== See also ==\nInvasion\n\n\n== References ==")
    html = (
        '<div class="mw-parser-output"><p>Intro</p>'
        '<div class="mw-heading mw-heading2"><h2 id="History">History</h2><span class="mw-editsection">[edit]</span></div>'
        '<div class="mw-heading mw-heading3"><h3 id="New_Stars">New Stars</h3></div>'
        '<div class="card"><span>⮞ Edit • Image • Reference</span><div>Short Story New Stars</div>'
        '<p>Star Guardians stand together.</p></div>'
        '<h2>Trivia</h2><div class="tabber"><ul><li>First fact.</li><li>Second fact.</li></ul></div>'
        '<h2>References</h2><div class="reflist"><ol><li>A reference</li></ol></div></div>'
    )
    assert empty_sections(extract) == [(2, "History", 0), (3, "New Stars", 0), (2, "Trivia", 0), (2, "References", 0)]
    found = html_sections(html)
    assert found[(3, "New Stars", 0)] == "Short Story New Stars\n\nStar Guardians stand together."
    assert found[(2, "Trivia", 0)] == "- First fact.\n\n- Second fact."
    assert (2, "History", 0) not in found and (2, "References", 0) not in found

    def download(url):
        query = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        if query.get("action") == "parse":
            return json.dumps({"parse": {"text": html}}).encode()
        page = {"pageid": 7, "title": "Universe:Star Guardian", "extract": extract, "categories": [],
                "revisions": [{"revid": 70, "timestamp": "2026-03-01T10:00:00Z"}]}
        return json.dumps({"query": {"pages": [page]}}).encode()

    sync_wiki(settings, replace(OFFICIAL_WIKI, categories=(), titles=("Universe:Star Guardian",)), download)
    with duckdb.connect(str(settings.database_path), read_only=True) as db:
        kinds = {r[0] for r in db.execute("SELECT kind FROM lore_snapshots").fetchall()}
    assert kinds == {"page", "page-sections"}
    lore.build(settings)
    text = docs(settings, title="Star Guardian")[0]["text"]
    assert "### New Stars\n\nShort Story New Stars\n\nStar Guardians stand together." in text
    assert "- Second fact." in text and "Edit •" not in text
    assert "## See also\nInvasion" in text
    assert "## References" not in text  # still empty: dropped instead of shown as a dead heading


def test_clean_wiki_text_strips_debug_arrows_lua_and_flags_lor():
    raw = "\n\n".join([
        "## Recent events",
        "A battle raged between Aatrox and Xolaani. A Lua error in Module:LoRData at line 649: "
        "attempt to call field 'findCardsByName' (a nil value). appeared from the skies.",
        "## Read More",
        "⮜",
        "⮞",
        "Game",
        "The Mageseeker",
        "By Digital Sun",
        "Play as Sylas in Demacia.",
        "Starring: Garen, Lux, Sylas",
        "Mentioned: Kayle, Ryze",
        "## See also",
        "NewPP limit report\nCached time: 20261209181006\nSaved in parser cache with key abc",
    ])
    cleaned = lore.clean_wiki_text(raw, title="Ryze")
    assert "NewPP limit report" not in cleaned
    assert "Saved in parser cache" not in cleaned
    assert "## See also" not in cleaned
    assert "Lua error" not in cleaned
    assert "⮜" not in cleaned and "⮞" not in cleaned
    assert "[Legends of Runeterra card reference]" in cleaned
    assert "Legends of Runeterra — What-If / World-Building (Non-Canon)" in cleaned
    assert "### The Mageseeker *(Game)*" in cleaned
    assert "*By Digital Sun*" in cleaned
    assert "- **Starring:** Garen, Lux, Sylas" in cleaned
    assert "- **Mentioned:** Kayle, Ryze" in cleaned


def test_legends_of_runeterra_category_is_non_canon():
    lor_rev = rev("wiki:lor", "2026-01-01", categories=["Legends of Runeterra"])
    status, rule, _, _ = lore.base_status(lor_rev)
    assert status == "non-canon"
    assert "what-if" in rule.lower()


def test_sync_riot_discovers_standalone_stories_from_explore2(settings):
    base_download = riot_download(BIO)

    def download(url):
        if url.endswith("/explore2/index.json"):
            return json.dumps({
                "modules": [{"type": "story-preview", "story-slug": "the-faceless-god"}]
            }).encode()
        if url.endswith("/story/the-faceless-god/index.json"):
            return json.dumps({
                "release-date": "2021-12-17T00:00:00.000Z",
                "story": {"title": "The Faceless God", "story-sections": [{
                    "title": None, "featured-champions": [],
                    "story-subsections": [{"content": "<p>The great statue of Xolaani in Xolan.</p>"}],
                }]},
            }).encode()
        return base_download(url)

    sync_riot(settings, download, now=lambda: OLD_STAMP)
    lore.build(settings)
    page = settings.wiki_dir / "facts/lore/stories/the-faceless-god.md"
    assert page.exists()
    assert "Xolaani" in page.read_text(encoding="utf-8")


