"""Lore snapshots: Riot Universe API, CommunityDragon universes/skinlines and two MediaWiki sites.

Every response is stored unchanged under ``raw/lore/<source>/<kind>/<key>/<sha256>.json`` and registered in
``lore_snapshots`` (and ``sources``). A changed response is a new snapshot: old ones are never overwritten,
so the lore layer can show what an entity's lore said before. ``as_of`` is the moment the content was
valid: the fetch time for Riot and CommunityDragon (they publish only their current state), the revision
timestamp for wiki pages.

The Riot Universe API is undocumented: parsers in ``lolwiki.lore`` fail loudly when its schema changes.
"""

import hashlib
import json
import re
import ssl
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

import duckdb
from bs4 import BeautifulSoup, Comment, Declaration, Doctype, NavigableString, ProcessingInstruction, Tag

from lolwiki import __version__
from lolwiki.config import Settings
from lolwiki.ingestion.integrity import verify_snapshot

USER_AGENT = f"lolwiki/{__version__} (local knowledge base; lore research)"
CDRAGON_V1 = "latest/plugins/rcp-be-lol-game-data/global/default/v1"
CDRAGON_FILES = ("universes", "skinlines", "skins", "champion-summary")

# Python 3.13 enables strict X.509 checks by default, which reject some corporate TLS-inspection CAs.
# Chain and host name are still verified; only the strict extension checks are relaxed.
_TLS = ssl.create_default_context()
_TLS.verify_flags &= ~ssl.VERIFY_X509_STRICT

Download = Callable[[str], bytes]


def http_get(url: str, attempts: int = 5) -> bytes:
    for attempt in range(attempts):
        try:
            with urlopen(Request(url, headers={"User-Agent": USER_AGENT}), timeout=60, context=_TLS) as response:
                return response.read()
        except HTTPError as error:
            if error.code in (400, 403, 404) or attempt == attempts - 1:
                raise
            delay = int(error.headers.get("Retry-After", 0) or 0) if error.code == 429 else 0
        except OSError:
            if attempt == attempts - 1:
                raise
            delay = 0
        time.sleep(max(delay, 2 ** attempt))
    raise AssertionError("unreachable")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


SKIPPED_TAGS = frozenset({"table", "aside", "figure", "style", "script", "nav", "sup", "noscript"})
SKIPPED_CLASSES = (
    "toc", "navbox", "thumb", "mw-references", "reference",
    "scribunto-error", "collection-widget", "character-roster", "game-navigation", "mw-editsection",
)
_NON_TEXT_NODES = (Comment, Declaration, Doctype, ProcessingInstruction)


def html_to_text(html: str | None, heading_level: int = 3) -> str:
    """Paragraphs separated by blank lines; headings become ``#`` lines, list items ``-``.

    Tables, figures, navigation boxes, HTML comments and scripts are dropped: only running text is kept."""
    soup = BeautifulSoup(html or "", "html.parser")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    blocks: list[str] = []

    def clean(text: str) -> str:
        return "\n".join(line for line in (" ".join(l.split()) for l in text.split("\n")) if line)

    def skipped(tag: Tag) -> bool:
        classes = " ".join(tag.get("class") or [])
        if tag.name in SKIPPED_TAGS or any(name in classes for name in SKIPPED_CLASSES):
            return True
        if "error" in classes.split() and tag.get_text().lstrip().startswith("Lua error"):
            return True
        return False

    def walk(node: Tag) -> None:
        for child in node.children:
            if isinstance(child, _NON_TEXT_NODES):
                continue
            if isinstance(child, NavigableString):
                if text := clean(str(child)):
                    blocks.append(text)
            elif not isinstance(child, Tag) or skipped(child):
                continue
            elif child.name in {"h1", "h2", "h3", "h4", "h5", "h6"}:
                if text := clean(child.get_text()):
                    blocks.append(f"{'#' * heading_level} {text}")
            elif child.name in {"ul", "ol"}:
                blocks.extend(f"- {clean(li.get_text())}" for li in child.find_all("li") if clean(li.get_text()))
            elif child.name in {"div", "section", "article"}:
                walk(child)
            elif text := clean(child.get_text()):
                blocks.append(text)

    walk(soup)
    return "\n\n".join(blocks)


# --- sections the plain-text extract leaves empty ------------------------------------------------
# TextExtracts only returns running text: story cards, tab panels, galleries and Lua-generated lists come
# back as empty headings. The rendered HTML of the same revision still has them.

_EXTRACT_HEADING_RE = re.compile(r"^(={2,6})\s*(.+?)\s*\1\s*$")
_BLOCK_TAGS = frozenset({"p", "li", "dd", "dt", "td", "th", "tr", "div", "ul", "ol", "dl", "table", "caption",
                         "blockquote", "pre", "section", "figure", "figcaption", "center", "details", "summary"})
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_SECTION_SKIPPED_TAGS = frozenset({"style", "script", "noscript", "sup", "nav", "form", "button", "img"})
_SECTION_SKIPPED_CLASSES = ("mw-editsection", "navbox", "toc", "reflist", "mw-references-wrap", "scribunto-error",
                            "collection-widget", "character-roster", "game-navigation")
_UI_NOISE_RE = re.compile(r"[⮜⮞◀▶➤‹›]+|\bEdit\s*•\s*Image\s*•\s*Reference\b|\bEdit\s*•\s*Reference\b")
SECTION_CHARS = 8000


def empty_sections(extract: str) -> list[tuple[int, str, int]]:
    """(level, heading, nth) of every heading of a plain-text extract that has no text before the next heading.

    ``nth`` counts headings with the same level and text, so repeated titles stay distinguishable."""
    found: list[tuple[int, str, int]] = []
    seen: dict[tuple[int, str], int] = {}
    pending: tuple[int, str, int] | None = None
    for line in extract.splitlines():
        heading = _EXTRACT_HEADING_RE.match(line.strip())
        if heading:
            if pending:
                found.append(pending)
            key = (len(heading[1]), " ".join(heading[2].split()))
            pending = (*key, seen.get(key, 0))
            seen[key] = seen.get(key, 0) + 1
        elif line.strip():
            pending = None
    if pending:
        found.append(pending)
    return found


def html_sections(html: str | None) -> dict[tuple[int, str, int], str]:
    """Text of every section of a rendered article, keyed like ``empty_sections``.

    A section runs from its heading to the next heading of any level; tables, tab panels and cards are
    kept as text blocks, edit links, references and navigation boxes are dropped."""
    soup = BeautifulSoup(html or "", "html.parser")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    sections: dict[tuple[int, str, int], str] = {}
    counts: dict[tuple[int, str], int] = {}
    state: dict = {"key": None, "blocks": [], "buffer": []}

    def flush() -> None:
        text = " ".join("".join(state["buffer"]).split())
        state["buffer"].clear()
        text = " ".join(_UI_NOISE_RE.sub(" ", text).split())
        if text and (not state["blocks"] or state["blocks"][-1] != text):
            state["blocks"].append(text)

    def close() -> None:
        flush()
        if state["key"] and state["blocks"]:
            sections[state["key"]] = "\n\n".join(state["blocks"])[:SECTION_CHARS].rstrip()
        state["blocks"] = []

    def skipped(tag: Tag) -> bool:
        classes = " ".join(tag.get("class") or [])
        return tag.name in _SECTION_SKIPPED_TAGS or any(name in classes for name in _SECTION_SKIPPED_CLASSES)

    def walk(node: Tag) -> None:
        for child in node.children:
            if isinstance(child, _NON_TEXT_NODES):
                continue
            if isinstance(child, NavigableString):
                state["buffer"].append(str(child))
            elif not isinstance(child, Tag) or skipped(child):
                continue
            elif child.name in _HEADING_TAGS:
                close()
                key = (int(child.name[1]), " ".join(child.get_text().split()))
                state["key"] = (*key, counts.get(key, 0))
                counts[key] = counts.get(key, 0) + 1
            elif child.name in _BLOCK_TAGS:
                flush()
                if child.name == "li":
                    state["buffer"].append("- ")
                walk(child)
                flush()
            else:
                walk(child)

    walk(soup)
    close()
    return sections


@dataclass
class SyncReport:
    fetched: int = 0
    new: int = 0
    failed: list[str] = field(default_factory=list)

    def add(self, other: "SyncReport") -> "SyncReport":
        self.fetched += other.fetched
        self.new += other.new
        self.failed += other.failed
        return self


# --- storage ------------------------------------------------------------------------------------

def ensure_lore_schema(db) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS sources(url VARCHAR, version VARCHAR, sha256 VARCHAR,
                 path VARCHAR, fetched_at TIMESTAMPTZ DEFAULT current_timestamp, PRIMARY KEY(url,sha256))""")
    db.execute("""CREATE TABLE IF NOT EXISTS lore_snapshots(source VARCHAR, kind VARCHAR, key VARCHAR,
                 url VARCHAR, sha256 VARCHAR, path VARCHAR, as_of VARCHAR,
                 fetched_at TIMESTAMPTZ DEFAULT current_timestamp, PRIMARY KEY(url, sha256))""")


def store(db, s: Settings, source: str, kind: str, key: str, url: str, data: bytes, as_of: str) -> bool:
    """Write the snapshot if absent and register it; True when this content was not stored before."""
    sha = hashlib.sha256(data).hexdigest()
    folder = s.raw_dir / "lore" / source / kind / re.sub(r"[^A-Za-z0-9._-]+", "_", key)[:80]
    path = folder / f"{sha}.json"
    if path.exists():
        verify_snapshot(path, sha)
    else:
        folder.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as file:
            file.write(data)
    if db.execute("SELECT 1 FROM lore_snapshots WHERE url=? AND sha256=?", [url, sha]).fetchone():
        return False
    db.execute("INSERT INTO lore_snapshots(source,kind,key,url,sha256,path,as_of) VALUES (?,?,?,?,?,?,?)",
               [source, kind, key, url, sha, str(path), as_of])
    db.execute("INSERT INTO sources(url,version,sha256,path) VALUES (?,?,?,?) ON CONFLICT DO NOTHING",
               [url, source, sha, str(path)])
    return True


def _fetch_all(jobs: list[tuple], download: Download, workers: int) -> list[tuple]:
    """(job, bytes | Exception) for every (kind, key, url, ...) job; downloads run in threads, never DB writes."""
    def fetch(job):
        try:
            return job, download(job[2])
        except Exception as error:  # reported per item, one missing page must not stop the sync
            return job, error
    with ThreadPoolExecutor(workers) as pool:
        return list(pool.map(fetch, jobs))


def _save(db, s: Settings, source: str, results: list[tuple], as_of, report: SyncReport) -> list[tuple]:
    """Store successful downloads; returns them as (job, parsed JSON)."""
    ok = []
    for job, outcome in results:
        kind, key, url = job[:3]
        if isinstance(outcome, Exception):
            report.failed.append(f"{url}: {type(outcome).__name__}")
            continue
        try:
            parsed = json.loads(outcome)
        except ValueError:
            report.failed.append(f"{url}: invalid JSON")
            continue
        report.fetched += 1
        report.new += store(db, s, source, kind, key, url, outcome, as_of(parsed) if callable(as_of) else as_of)
        ok.append((job, parsed))
    return ok


# --- Riot Universe API --------------------------------------------------------------------------

def sync_riot(s: Settings, download: Download = http_get, now: Callable[[], str] = utc_now,
              workers: int = 6) -> SyncReport:
    base = f"{s.universe_base_url.rstrip('/')}/{s.lore_locale}"
    report, stamp = SyncReport(), now()
    index = json.loads(download(f"{base}/search/index.json"))
    jobs = [("champion", c["slug"], f"{base}/champions/{c['slug']}/index.json") for c in index["champions"]]
    jobs += [("region", f["slug"], f"{base}/factions/{f['slug']}/index.json") for f in index["factions"]]
    jobs.append(("comics", "index", f"{base}/comics/index.json"))
    s.database_path.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(s.database_path)) as db:
        ensure_lore_schema(db)
        first = _save(db, s, "riot-universe", _fetch_all(jobs, download, workers), stamp, report)
        stories, races = {}, {}
        for _, champion in first:
            for module in champion.get("modules") or []:
                if module.get("type") == "story-preview" and module.get("story-slug"):
                    stories[module["story-slug"]] = None
            for race in (champion.get("champion") or {}).get("races") or []:
                races[race["slug"]] = None
        try:
            explore = json.loads(download(f"{base}/explore2/index.json"))
            for module in explore.get("modules") or []:
                if module.get("type") == "story-preview" and module.get("story-slug"):
                    stories[module["story-slug"]] = None
        except Exception:
            pass
        second = [("story", slug, f"{base}/story/{slug}/index.json") for slug in sorted(stories)]
        second += [("race", slug, f"{base}/races/{slug}/index.json") for slug in sorted(races)]
        _save(db, s, "riot-universe", _fetch_all(second, download, workers), stamp, report)
    return report


# --- CommunityDragon ----------------------------------------------------------------------------

def sync_cdragon(s: Settings, download: Download = http_get, now: Callable[[], str] = utc_now) -> SyncReport:
    base = f"{s.cdragon_base_url.rstrip('/')}/{CDRAGON_V1}"
    report, stamp = SyncReport(), now()
    jobs = [(name, name, f"{base}/{name}.json") for name in CDRAGON_FILES]
    s.database_path.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(s.database_path)) as db:
        ensure_lore_schema(db)
        _save(db, s, "cdragon", _fetch_all(jobs, download, 2), stamp, report)
    return report


# --- MediaWiki sites ----------------------------------------------------------------------------

@dataclass(frozen=True)
class Wiki:
    name: str
    api: str
    article_url: str  # "{title}" is substituted with the percent-encoded title
    permalink: str  # "{revid}" is substituted
    license: str
    namespaces: tuple[int, ...] | None  # None: every namespace
    categories: tuple[str, ...]
    titles: tuple[str, ...] = ()
    extracts: bool = True  # False: no TextExtracts extension, the text is taken from the parsed HTML


# Categories that decide a page's canon status (see lolwiki.lore.classify) or flag it.
OFFICIAL_WIKI = Wiki(
    "lol-wiki", "https://wiki.leagueoflegends.com/en-us/api.php",
    "https://wiki.leagueoflegends.com/en-us/{title}", "https://wiki.leagueoflegends.com/en-us/index.php?oldid={revid}",
    "CC BY-SA 3.0", (3006,),
    ("Old lore", "Old Legacy lore", "Old places", "Non-canonical lore", "Alternate Universe",
     "Alternate Universe lore", "Alternate Universe places", "Alternate Universe Game", "Alternate Universe Comic",
     "Alternate Universe Short Story", "Lore", "Articles with canonical inconsistencies"),
    ("Universe:Timeline", "Universe:Recent History", "Universe:Canonical inconsistencies",
     "Universe:Runeterra Legacy", "Universe:Legacy", "Universe:Institute of War (Legacy)", "Universe:Ages of Runeterra"))
FANDOM_WIKI = Wiki(
    "fandom", "https://leagueoflegends.fandom.com/api.php", "https://leagueoflegends.fandom.com/wiki/{title}",
    "https://leagueoflegends.fandom.com/index.php?oldid={revid}", "CC BY-SA 3.0 (Fandom)", None,
    ("Articles with canonical inconsistencies",), extracts=False)
WIKIS = {wiki.name: wiki for wiki in (OFFICIAL_WIKI, FANDOM_WIKI)}


def _api(download: Download, site: Wiki, **params) -> dict:
    data = json.loads(download(f"{site.api}?" + urlencode({"format": "json", "formatversion": "2", **params})))
    if "error" in data:
        raise ValueError(f"{site.name} API error: {data['error'].get('code')}")
    return data


def category_titles(download: Download, site: Wiki, category: str) -> list[str]:
    titles, cont = [], {}
    while True:
        params = dict(action="query", list="categorymembers", cmtitle=f"Category:{category}", cmlimit="500",
                      cmtype="page", **cont)
        if site.namespaces:
            params["cmnamespace"] = "|".join(map(str, site.namespaces))
        data = _api(download, site, **params)
        titles += [m["title"] for m in data["query"]["categorymembers"]]
        if "continue" not in data:
            return titles
        cont = data["continue"]


def fetch_pages(download: Download, site: Wiki, titles: list[str]) -> list[dict]:
    """Plain text, categories and revision of up to 20 pages (API continuation merged)."""
    pages: dict[int, dict] = {}
    cont: dict = {}
    props = "extracts|revisions|categories" if site.extracts else "revisions|categories"
    while True:
        extra = dict(explaintext="1", exlimit="max") if site.extracts else {}
        data = _api(download, site, action="query", prop=props, rvprop="ids|timestamp", cllimit="max",
                    titles="|".join(titles), **extra, **cont)
        for page in data["query"]["pages"]:
            if page.get("missing") or "pageid" not in page:
                continue
            merged = pages.setdefault(page["pageid"], dict(pageid=page["pageid"], title=page["title"],
                                                           extract="", categories=[], revisions=[]))
            if page.get("extract"):
                merged["extract"] = page["extract"]
            merged["categories"] += [c["title"].removeprefix("Category:") for c in page.get("categories", [])]
            if page.get("revisions"):
                merged["revisions"] = page["revisions"]
        if "continue" not in data:
            break
        cont = data["continue"]
    if not site.extracts:
        for page in pages.values():
            parsed = _api(download, site, action="parse", pageid=str(page["pageid"]), prop="text",
                          disableeditsection="1", disabletoc="1")
            page["extract"] = html_to_text(parsed["parse"]["text"], heading_level=2)
            page["format"] = "markdown"
    else:
        for page in pages.values():
            if empty := empty_sections(page["extract"]):
                try:
                    parsed = _api(download, site, action="parse", pageid=str(page["pageid"]), prop="text",
                                  disableeditsection="1", disabletoc="1")
                except (OSError, ValueError):
                    continue  # the text is optional: the page is kept and the sections retried on the next sync
                found = html_sections(parsed["parse"]["text"])
                page["sections"] = [dict(level=level, heading=heading, nth=nth, text=found[(level, heading, nth)])
                                    for level, heading, nth in empty if found.get((level, heading, nth))]
    return list(pages.values())


def sync_wiki(s: Settings, site: Wiki, download: Download = http_get, workers: int = 3) -> SyncReport:
    report = SyncReport()
    titles = set(site.titles)
    for category in site.categories:
        try:
            titles.update(category_titles(download, site, category))
        except (OSError, ValueError) as error:
            report.failed.append(f"{site.name} category {category}: {type(error).__name__}")
    ordered = sorted(titles)
    batches = [ordered[i:i + 20] for i in range(0, len(ordered), 20)]

    def fetch(batch):
        try:
            return fetch_pages(download, site, batch)
        except (OSError, ValueError) as error:
            return error
    with ThreadPoolExecutor(workers) as pool:
        results = list(pool.map(fetch, batches))
    s.database_path.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(s.database_path)) as db:
        ensure_lore_schema(db)
        for batch, outcome in zip(batches, results):
            if isinstance(outcome, Exception):
                report.failed.append(f"{site.name} {batch[0]}...: {type(outcome).__name__}")
                continue
            for page in outcome:
                revision = page["revisions"][0] if page["revisions"] else None
                if not revision or not page["extract"].strip():
                    continue
                url = site.permalink.format(revid=revision["revid"])
                payload = dict(site=site.name, pageid=page["pageid"], title=page["title"], revid=revision["revid"],
                               timestamp=revision["timestamp"], categories=sorted(set(page["categories"])),
                               extract=page["extract"],
                               url=site.article_url.format(title=quote(page["title"].replace(" ", "_"), safe=":/(),'")),
                               permalink=url, license=site.license)
                if page.get("format"):
                    payload["format"] = page["format"]
                data = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
                report.fetched += 1
                report.new += store(db, s, site.name, "page", str(page["pageid"]), url, data, revision["timestamp"])
                if page.get("sections"):
                    # A separate snapshot: the page snapshot stays exactly what the API returned.
                    extra = dict(site=site.name, pageid=page["pageid"], title=page["title"],
                                 revid=revision["revid"], sections=page["sections"])
                    report.new += store(db, s, site.name, "page-sections", str(page["pageid"]),
                                        f"{url}&sections=html",
                                        json.dumps(extra, ensure_ascii=False, sort_keys=True).encode(),
                                        revision["timestamp"])
    return report


def sync_lore(s: Settings, source: str = "all", download: Download = http_get) -> dict[str, SyncReport]:
    """Fetch snapshots from the requested sources: universe, cdragon, wiki (official + Fandom) or all."""
    reports: dict[str, SyncReport] = {}
    if source in ("all", "universe"):
        reports["universe"] = sync_riot(s, download)
    if source in ("all", "cdragon"):
        reports["cdragon"] = sync_cdragon(s, download)
    if source in ("all", "wiki"):
        reports["wiki"] = SyncReport()
        for site in WIKIS.values():
            reports["wiki"].add(sync_wiki(s, site, download))
    return reports
