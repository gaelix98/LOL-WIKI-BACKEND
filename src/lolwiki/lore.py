"""Lore of the League of Legends universe: documents, canon status and deterministic pages.

Pipeline (see ``lolwiki.ingestion.lore`` for the snapshots): ``ingest`` parses the immutable snapshots in
``raw/lore`` into *revisions*, ``classify`` gives every revision a canon status and ``build_pages`` writes
``wiki/facts/lore``. Everything here is deterministic: the same snapshots give byte-identical pages.
Gemini never decides a status (``lolwiki.lore_compiler`` only summarises text and inherits it).

Canon status, assigned by code from the source only:

- ``canon``: Riot's current Universe publication, or a wiki article with no marker below.
- ``multiverse``: an alternate universe (skin universe, wiki "Alternate Universe" article). A skinline that
  belongs to no CommunityDragon universe is in the generic multiverse. Not a retcon of the canon.
- ``retconned``: was canon and no longer is: wiki "Old lore" categories, or an older revision of a document
  that Riot (or the wiki) has since republished. The newer version always prevails.
- ``non-canon``: the source explicitly declares the content non-canonical (wiki "Non-canonical lore").
  Never inferred.

"Canon" always means canon *as of* the revision date of the document.
"""

import hashlib
import json
import posixpath
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import duckdb

from lolwiki.catalog import write_if_changed
from lolwiki.config import Settings
from lolwiki.ingestion.integrity import verify_snapshot
from lolwiki.ingestion.lore import ensure_lore_schema, html_to_text
from lolwiki.wiki_paths import entity_path

LORE_ROOT = "facts/lore"
KNOWLEDGE_ROOT = "knowledge/lore"
LORE_HOME_LINE = (f"- [Lore of the League of Legends universe]({LORE_ROOT}/index.md): canon status of every lore "
                  "document (canon, non-canon, retconned, multiverse).")
GENERIC_MULTIVERSE = "Generic multiverse"
STATUSES = ("canon", "multiverse", "retconned", "non-canon")
RETCON_CATEGORIES = frozenset({"Old lore", "Old Legacy lore", "Old places"})
NONCANON_CATEGORIES = frozenset({"Non-canonical lore"})
LOR_CATEGORIES = frozenset({"Legends of Runeterra", "Legends of Runeterra lore", "Path of Champions"})
INCONSISTENT_CATEGORY = "Articles with canonical inconsistencies"
SOURCE_RANK = {"riot-universe": 0, "cdragon": 1, "lol-wiki": 2, "fandom": 3}
SOURCE_LABELS = {"riot-universe": "Riot Games Universe API", "cdragon": "CommunityDragon (Riot client data)",
                 "lol-wiki": "League of Legends Wiki", "fandom": "League of Legends Fandom Wiki"}
RIOT_LICENSE = "© Riot Games; kept locally for personal use, not for redistribution"
KIND_LABELS = {"champion": "champion biography", "region": "region", "race": "race", "story": "story",
               "comic": "comic", "universe": "skin universe", "skinline": "skinline", "article": "wiki article"}
KIND_DIRS = {"champion": "champions", "region": "regions", "race": "races", "story": "stories",
             "universe": "universes", "article": "articles"}
COMICS_PAGE = f"{LORE_ROOT}/media/comics.md"
STATUS_HELP = {
    "canon": "Part of the current canon (Runeterra Prime), as of the revision date shown.",
    "multiverse": "Set in an alternate universe (skin universes, spin-offs); canon within its own universe, "
                  "not part of Runeterra Prime.",
    "retconned": "Was canon once and is not any more: replaced by newer lore. Never present it as current.",
    "non-canon": "Declared non-canonical by its source.",
}


def slugify(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().casefold()
    return re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-") or "untitled"


def norm(text: str) -> str:
    return slugify(text).replace("-", "")


# --- text ---------------------------------------------------------------------------------------

_NEWPP_RE = re.compile(r"(?:^|\n{1,2})NewPP limit report\b.*", re.S)
_PARSER_CACHE_RE = re.compile(r"(?:^|\n{1,2})Saved in parser cache with key\b.*", re.S)
_BRACKERN_PREAMBLE_RE = re.compile(
    r"^## Brackern\n\n.*?## Skallashi\n\n.*?considerable prosperity\.\n*",
    re.S,
)
_COLLECTED_WIDGET_RE = re.compile(
    r"(?:^|\n{2})Mark [^\n]+ as collected\nCollected [^\n]+(?:\n{2}Champions\n(?:[^\n]+\n)*?See all)?",
    re.M,
)
_CHAMPIONS_ROSTER_RE = re.compile(r"(?:^|\n{2})Champions\n(?:[^\n]+\n)*?Current\n(?:[^\n]+\n)*?See all", re.M)
_CAROUSEL_ARROW_RE = re.compile(r"^[⮜⮞◀▶➤‹›]+$")
_GALLERY_COUNTER_RE = re.compile(r"^\d+/\d+$")
_LUA_ERROR_RE = re.compile(r"Lua error in Module:([A-Za-z0-9_]+)\s+at line \d+:[^\n.]*\.")
_MEDIA_TYPE_RE = re.compile(
    r"^(?:Game|Short Story(?:\s*[•·]\s*[^\n]+)?|Video|Music Video|Comic|Biography|Entries|Novel|Audio Drama|Webtoon)$"
)
_EMPTY_TRAILING_HEADINGS = frozenset({"## Change log", "## References", "## See also"})
_LOR_NOTICE = (
    "> **Legends of Runeterra — What-If / World-Building (Non-Canon):** "
    "This section includes content from *Legends of Runeterra*. All *Legends of Runeterra* material "
    "is treated as **what-if / world-building**, not main Runeterra Prime canon history."
)
_LOR_CONTENT_RE = re.compile(r"\b(?:Legends of Runeterra|Path of Champions|Xolaani)\b|Module:LoR", re.I)


def _format_read_more_cards(blocks: list[str]) -> list[str]:
    """Convert flattened Fandom media cards under ``## Read More`` into structured Markdown."""
    out: list[str] = []
    i, n = 0, len(blocks)
    while i < n:
        block = blocks[i]
        if _MEDIA_TYPE_RE.fullmatch(block) and i + 1 < n and not blocks[i + 1].startswith("#"):
            media_type = block
            title = blocks[i + 1]
            i += 2
            out.append(f"### {title} *({media_type})*")
            while i < n:
                cur = blocks[i]
                if cur.startswith("#") or _MEDIA_TYPE_RE.fullmatch(cur):
                    break
                if cur.startswith("By ") and "\n" not in cur and len(cur) < 120:
                    out.append(f"*{cur}*")
                elif cur.startswith("Starring:"):
                    out.append(f"- **Starring:** {cur.removeprefix('Starring:').strip()}")
                elif cur.startswith("Mentioned:"):
                    out.append(f"- **Mentioned:** {cur.removeprefix('Mentioned:').strip()}")
                else:
                    out.append(cur)
                i += 1
        else:
            out.append(block)
            i += 1
    return out


def clean_wiki_text(text: str, title: str = "") -> str:
    """Strip MediaWiki debug dumps, Lua errors and Fandom UI chrome; flag LoR sections as non-canon what-if."""
    text = _NEWPP_RE.sub("", text)
    text = _PARSER_CACHE_RE.sub("", text)
    if title.casefold() != "brackern":
        text = _BRACKERN_PREAMBLE_RE.sub("", text)
    text = _COLLECTED_WIDGET_RE.sub("", text)
    text = _CHAMPIONS_ROSTER_RE.sub("", text)

    raw_blocks = [b.strip() for b in re.split(r"\n{2,}", text.strip()) if b.strip()]
    # Remove stray duplicate title paragraph left immediately before removed Fandom widgets.
    if title and raw_blocks and raw_blocks[0].casefold() == title.casefold():
        raw_blocks.pop(0)

    # Split into sections to track LoR provenance before stripping Lua error tokens.
    sections: list[tuple[str | None, list[str]]] = []
    cur_heading: str | None = None
    cur_body: list[str] = []
    for block in raw_blocks:
        if block.startswith("## "):
            if cur_heading is not None or cur_body:
                sections.append((cur_heading, cur_body))
            cur_heading, cur_body = block, []
        else:
            cur_body.append(block)
    if cur_heading is not None or cur_body:
        sections.append((cur_heading, cur_body))

    cleaned_blocks: list[str] = []
    in_read_more = False
    for heading, body in sections:
        if heading and _LUA_ERROR_RE.search(heading):
            continue
        if heading == "## Read More":
            in_read_more = True
        elif heading in _EMPTY_TRAILING_HEADINGS or heading == "## Trivia":
            in_read_more = False

        section_has_lor = any(_LOR_CONTENT_RE.search(b) for b in body)
        out_body: list[str] = []
        for block in body:
            if _CAROUSEL_ARROW_RE.fullmatch(block) or _GALLERY_COUNTER_RE.fullmatch(block) or block == "▲ TOP ▲":
                continue
            # Drop blocks or list items that consist solely of a Lua error.
            stripped = block.lstrip("- ").strip()
            if _LUA_ERROR_RE.fullmatch(stripped):
                continue
            if "Lua error in Module:" in block:
                def _replace_lua(match: re.Match) -> str:
                    module = match.group(1)
                    if module.startswith("LoR"):
                        return "[Legends of Runeterra card reference]"
                    return "[wiki template unavailable]"
                block = _LUA_ERROR_RE.sub(_replace_lua, block)
                block = re.sub(r"\.\.", ".", block)
                block = re.sub(r"\s+([.,;:])", r"\1", block)
                block = re.sub(r" {2,}", " ", block).strip()
            if block:
                out_body.append(block)

        if in_read_more:
            out_body = _format_read_more_cards(out_body)

        if heading in _EMPTY_TRAILING_HEADINGS and not out_body:
            continue
        if heading is not None:
            cleaned_blocks.append(heading)
        if section_has_lor and out_body and not in_read_more:
            cleaned_blocks.append(_LOR_NOTICE)
        cleaned_blocks.extend(out_body)

    return re.sub(r"\n{3,}", "\n\n", "\n\n".join(_drop_empty_headings(cleaned_blocks))).strip()


def _drop_empty_headings(blocks: list[str]) -> list[str]:
    """Remove headings with no text of their own and no non-empty subsection (repeated until stable)."""
    def level(block: str) -> int:
        match = re.match(r"(#{1,6}) \S", block)
        return len(match[1]) if match else 0

    while True:
        empty = {i for i, block in enumerate(blocks) if level(block) and "\n" not in block
                 and (i + 1 == len(blocks) or (level(blocks[i + 1]) and level(blocks[i + 1]) <= level(block)))}
        if not empty:
            return blocks
        blocks = [block for i, block in enumerate(blocks) if i not in empty]


def wiki_text(extract: str) -> str:
    """MediaWiki plain-text extract: ``== Heading ==`` lines become Markdown headings."""
    lines = []
    for line in extract.splitlines():
        heading = re.fullmatch(r"(={2,6})\s*(.+?)\s*\1\s*", line.strip())
        lines.append(f"{'#' * len(heading[1])} {heading[2]}" if heading else line.rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


# --- revisions ----------------------------------------------------------------------------------

@dataclass
class Revision:
    """One version of one lore document, as published by a source at ``as_of``."""
    doc_key: str
    kind: str
    entity_key: str
    title: str
    text: str
    source: str
    url: str
    as_of: str
    source_sha: str
    fetched_at: str
    license: str
    universe: str | None = None
    categories: tuple[str, ...] = ()
    meta: dict = field(default_factory=dict)

    @property
    def sha(self) -> str:
        """Identity of the content: a source file changing elsewhere does not create a new revision."""
        return hashlib.sha256(json.dumps([self.title, self.text, self.universe],
                                         ensure_ascii=False).encode()).hexdigest()


def _need(payload: dict, *path: str):
    value = payload
    for key in path:
        if not isinstance(value, dict) or key not in value:
            raise ValueError(f"Unexpected Riot Universe schema: missing {'.'.join(path)}")
        value = value[key]
    return value


def parse_riot(kind: str, key: str, payload, base: dict) -> list[Revision]:
    base = dict(base, source="riot-universe", license=RIOT_LICENSE)
    if kind == "champion":
        champion = _need(payload, "champion")
        bio = champion.get("biography") or {}
        text = html_to_text(bio.get("full") or bio.get("short"))
        meta = dict(name=_need(champion, "name"), slug=key, tagline=champion.get("title"),
                    region=champion.get("associated-faction-slug") or None,
                    races=[r["slug"] for r in champion.get("races") or []],
                    release_date=champion.get("release-date"), short=html_to_text(bio.get("short")),
                    quote=bio.get("quote") or None, quote_author=bio.get("quote-author") or None,
                    stories=[dict(slug=m["story-slug"], title=m.get("title")) for m in payload.get("modules") or []
                             if m.get("type") == "story-preview" and m.get("story-slug")])
        title = f"{meta['name']}, {meta['tagline']}" if meta["tagline"] else meta["name"]
        return [Revision(f"riot:champion:{key}", "champion", norm(meta["name"]), title, text, meta=meta, **base)]
    if kind in ("region", "race"):
        entry = _need(payload, "faction" if kind == "region" else "race")
        overview = entry.get("overview") or {}
        text = html_to_text(overview.get("full") or overview.get("short"))
        return [Revision(f"riot:{kind}:{key}", kind, norm(key), entry.get("name") or payload.get("name") or key,
                         text, meta=dict(slug=key), **base)]
    if kind == "story":
        story = _need(payload, "story")
        parts, featured = [], []
        for section in story.get("story-sections") or []:
            if section.get("title"):
                parts.append(f"### {section['title']}")
            parts += [html_to_text(sub.get("content")) for sub in section.get("story-subsections") or []]
            featured += [c["name"] for c in section.get("featured-champions") or [] if c.get("name")]
        meta = dict(slug=key, published=payload.get("release-date"), champions=sorted(set(featured)))
        return [Revision(f"riot:story:{key}", "story", norm(key), story.get("title") or key,
                         "\n\n".join(p for p in parts if p), meta=meta, **base)]
    if kind == "comics":
        revisions: dict[str, Revision] = {}
        for series, section in (payload.get("sections") or {}).items():
            for item in section.get("data") or []:
                if not item.get("title") or item.get("isFanArt"):
                    continue
                ref = item.get("url") or item["title"]
                title = item["title"] if series != "series" else f"{item['title']} (series)"
                revisions.setdefault(ref, Revision(
                    f"riot:comic:{slugify(ref)}", "comic", norm(ref), title, html_to_text(item.get("description")),
                    meta=dict(group=section.get("title") or series, url=item.get("url")), **base))
        return list(revisions.values())
    raise ValueError(f"Unknown Riot lore snapshot kind: {kind}")


def fill_sections(text: str, sections: list[dict]) -> str:
    """Put the text of ``sections`` (see ``ingestion.lore.html_sections``) under their empty Markdown headings."""
    wanted = {(s["level"], s["heading"], s["nth"]): s["text"] for s in sections}
    lines, seen = [], {}
    for line in text.split("\n"):
        lines.append(line)
        heading = re.fullmatch(r"(#{2,6}) (.+?)\s*", line)
        if not heading:
            continue
        key = (len(heading[1]), " ".join(heading[2].split()))
        nth = seen[key] = seen.get(key, -1) + 1
        if body := wanted.get((*key, nth)):
            lines += ["", body, ""]
    return "\n".join(lines)


def parse_wiki(source: str, payload: dict, base: dict, extra: dict | None = None) -> list[Revision]:
    title = payload["title"]
    display = title.split(":", 1)[-1] if title.startswith("Universe:") else title
    subject = re.sub(r"\s*\((?:legacy|old)\)$", "", display, flags=re.I)
    raw_text = payload["extract"] if payload.get("format") == "markdown" else wiki_text(payload["extract"])
    if extra and extra.get("revid") == payload.get("revid"):
        raw_text = fill_sections(raw_text, extra["sections"])
    text = clean_wiki_text(raw_text, title=display)
    return [Revision(f"{source}:{payload['pageid']}", "article", norm(subject), display,
                     text, source=source, license=payload.get("license", "CC BY-SA"),
                     categories=tuple(payload.get("categories") or ()),
                     meta=dict(article_title=title, article_url=payload.get("url"), revid=payload.get("revid")),
                     **{**base, "url": payload.get("permalink") or base["url"]})]


def parse_cdragon(kind: str, payload: list, universe_of: dict[int, str], base: dict) -> list[Revision]:
    base = dict(base, source="cdragon", license=RIOT_LICENSE)
    revisions = []
    for entry in payload:
        if not entry.get("id") or not (entry.get("name") or "").strip():
            continue
        text = " ".join((entry.get("description") or "").split())
        if kind == "universes":
            revisions.append(Revision(f"cdragon:universe:{entry['id']}", "universe", norm(entry["name"]),
                                      entry["name"], text, universe=entry["name"],
                                      meta=dict(id=entry["id"], skinlines=list(entry.get("skinSets") or [])), **base))
        else:
            revisions.append(Revision(f"cdragon:skinline:{entry['id']}", "skinline", norm(entry["name"]),
                                      entry["name"], text, universe=universe_of.get(entry["id"], GENERIC_MULTIVERSE),
                                      meta=dict(id=entry["id"]), **base))
    return revisions


def skinline_data(skins, summary) -> tuple[dict[int, list[str]], dict[int, list[dict]], list[dict]]:
    """(champions_by_line, skins_by_line, standalone_skins) from CommunityDragon skins.json."""
    names = {c["id"]: c["name"] for c in summary if isinstance(c, dict) and c.get("id", 0) > 0}
    champions: dict[int, set[str]] = defaultdict(set)
    by_line: dict[int, list[dict]] = defaultdict(list)
    standalone: list[dict] = []
    for skin in (skins.values() if isinstance(skins, dict) else skins):
        if skin.get("isBase"):
            continue
        champion = names.get(int(skin["id"]) // 1000)
        skin_name = (skin.get("name") or "").strip()
        desc = " ".join(html_to_text(skin.get("description")).split())
        entry = dict(name=skin_name, champion=champion or "", description=desc)
        lines = skin.get("skinLines") or []
        if lines:
            for line in lines:
                if champion:
                    champions[line["id"]].add(champion)
                if skin_name:
                    by_line[line["id"]].append(entry)
        elif skin_name and (champion or desc):
            standalone.append(entry)
    sort_key = lambda s: (s["name"].casefold(), s["champion"].casefold())
    return (
        {line: sorted(champs) for line, champs in champions.items()},
        {line: sorted(items, key=sort_key) for line, items in by_line.items()},
        sorted(standalone, key=sort_key),
    )


def read_revisions(rows: list[tuple]) -> list[Revision]:
    """Parse snapshot rows (source, kind, key, url, sha256, path, as_of, fetched_at), oldest first."""
    def load(path: str, sha: str):
        file = Path(path)
        if not file.exists():
            raise ValueError(f"Missing lore snapshot {path}; run lolwiki sync-lore again.")
        verify_snapshot(file, sha)
        return json.loads(file.read_text(encoding="utf-8"))

    def base(row) -> dict:
        return dict(url=row[3], as_of=row[6], source_sha=row[4], fetched_at=str(row[7]))

    revisions: list[Revision] = []
    # Text of sections the API extract left empty, one snapshot per page (the newest wins).
    extra_sections: dict[tuple[str, int], dict] = {}
    for row in rows:
        if row[0] in ("lol-wiki", "fandom") and row[1] == "page-sections":
            extra = load(row[5], row[4])
            extra_sections[(row[0], extra["pageid"])] = extra
    cdragon = [r for r in rows if r[0] == "cdragon"]
    latest = {}
    for row in cdragon:
        latest[row[1]] = row
    universe_of: dict[int, str] = {}
    if "universes" in latest:
        for universe in load(latest["universes"][5], latest["universes"][4]):
            for line in universe.get("skinSets") or []:
                universe_of[line] = universe["name"]
    champions, skins_by_line, standalone_skins = {}, {}, []
    if "skins" in latest and "champion-summary" in latest:
        champions, skins_by_line, standalone_skins = skinline_data(
            load(latest["skins"][5], latest["skins"][4]),
            load(latest["champion-summary"][5], latest["champion-summary"][4]),
        )
    for row in rows:
        source, kind, key = row[:3]
        if source == "riot-universe":
            revisions += parse_riot(kind, key, load(row[5], row[4]), base(row))
        elif source == "cdragon" and kind in ("universes", "skinlines"):
            parsed = parse_cdragon(kind, load(row[5], row[4]), universe_of, base(row))
            if row is latest[kind] and kind == "skinlines":
                for revision in parsed:
                    revision.meta["champions"] = champions.get(revision.meta["id"], [])
                    revision.meta["skins"] = skins_by_line.get(revision.meta["id"], [])
            revisions += parsed
        elif source == "cdragon" and kind == "skins" and row is latest.get("skins") and standalone_skins:
            revisions.append(Revision(
                "cdragon:skinline:standalone", "skinline", "standaloneskins", "Standalone skins",
                "Skins not assigned to any CommunityDragon skinline.", source="cdragon", license=RIOT_LICENSE,
                universe=GENERIC_MULTIVERSE,
                meta=dict(id=0, champions=sorted({s["champion"] for s in standalone_skins if s["champion"]}),
                          skins=standalone_skins),
                **base(row),
            ))
        elif source in ("lol-wiki", "fandom") and kind == "page-sections":
            continue  # merged into its page below
        elif source in ("lol-wiki", "fandom"):
            page = load(row[5], row[4])
            revisions += parse_wiki(source, page, base(row), extra_sections.get((source, page["pageid"])))
    return revisions


# --- canon status -------------------------------------------------------------------------------

@dataclass
class Document:
    rev: Revision
    status: str
    rule: str
    universe: str | None
    inconsistent: bool
    current: bool = True
    superseded_by: tuple[str, str] | None = None  # (doc_key, sha) of the version that prevails
    page: str = ""

    @property
    def id(self) -> tuple[str, str]:
        return self.rev.doc_key, self.rev.sha


def base_status(rev: Revision) -> tuple[str, str, str | None, bool]:
    """(status, basis, universe, inconsistent) according to the source alone."""
    if rev.source == "riot-universe":
        return "canon", "Current Riot Universe publication.", None, False
    if rev.source == "cdragon":
        if rev.universe == GENERIC_MULTIVERSE:
            return "multiverse", "Skinline belonging to no CommunityDragon skin universe: generic multiverse.", \
                GENERIC_MULTIVERSE, False
        return "multiverse", f"Skin universe '{rev.universe}' (CommunityDragon).", rev.universe, False
    cats = set(rev.categories)
    inconsistent = INCONSISTENT_CATEGORY in cats
    if retcon := sorted(cats & RETCON_CATEGORIES):
        return "retconned", f"Wiki category {', '.join(retcon)}: old lore replaced by newer lore.", None, inconsistent
    if any(c.startswith("Alternate Universe") for c in cats):
        universe = rev.title if "Alternate Universe" in cats else None
        return "multiverse", "Wiki category Alternate Universe.", universe, inconsistent
    if cats & LOR_CATEGORIES:
        return "non-canon", "Legends of Runeterra content: treated as what-if / world-building, not main Runeterra Prime canon.", None, inconsistent
    if cats & NONCANON_CATEGORIES:
        return "non-canon", "Wiki category Non-canonical lore.", None, inconsistent
    return "canon", "Wiki article with no retcon, alternate-universe or non-canonical category.", None, inconsistent


def classify(revisions: list[Revision]) -> list[Document]:
    """Documents for every revision. Rule: for the same subject the newest version prevails.

    - Revisions of one document: the latest is current; earlier ones were canon and are now ``retconned``
      (other statuses keep theirs and are marked outdated).
    - Two canon documents of the same source, kind and subject: the newest ``as_of`` prevails.
    - Explicitly retconned wiki documents point at the current canon document of the same subject.
    """
    by_key: dict[str, dict[str, Revision]] = defaultdict(dict)
    for rev in revisions:  # input is oldest first: re-seen content moves to the end of its chain
        by_key[rev.doc_key].pop(rev.sha, None)
        by_key[rev.doc_key][rev.sha] = rev
    documents: list[Document] = []
    for chain in by_key.values():
        *older, current = chain.values()
        status, rule, universe, inconsistent = base_status(current)
        documents.append(Document(current, status, rule, universe, inconsistent))
        for rev in older:
            status, rule, universe, inconsistent = base_status(rev)
            when = current.as_of[:10]
            if status == "canon":
                status, rule = "retconned", f"Replaced by a newer revision as of {when}; the newer version prevails."
            else:
                rule += f" Outdated revision, replaced by a newer one as of {when}."
            documents.append(Document(rev, status, rule, universe, inconsistent, current=False,
                                      superseded_by=(current.doc_key, current.sha)))
    live = [d for d in documents if d.current]
    groups: dict[tuple, list[Document]] = defaultdict(list)
    for doc in live:
        if doc.status == "canon":
            groups[(doc.rev.source, doc.rev.kind, doc.rev.entity_key)].append(doc)
    for group in groups.values():
        group.sort(key=lambda d: (d.rev.as_of, d.rev.doc_key))
        for doc in group[:-1]:
            doc.status, doc.superseded_by = "retconned", group[-1].id
            doc.rule = f"Replaced by a newer document on the same subject as of {group[-1].rev.as_of[:10]}."
    canon = defaultdict(list)
    for doc in live:
        if doc.status == "canon":
            canon[doc.rev.entity_key].append(doc)
    for doc in live:
        if doc.status == "retconned" and doc.superseded_by is None and (targets := canon.get(doc.rev.entity_key)):
            best = min(targets, key=lambda d: (SOURCE_RANK[d.rev.source], d.rev.as_of, d.rev.doc_key))
            doc.superseded_by = best.id
    return sorted(documents, key=lambda d: (d.rev.kind, d.rev.doc_key, d.rev.as_of, d.rev.sha))


def assign_pages(documents: list[Document]) -> None:
    taken: set[str] = set()

    def free(path: str, doc: Document) -> str:
        if path in taken:
            path = path.removesuffix(".md") + f"-{doc.rev.sha[:8]}.md"
        taken.add(path)
        return path

    for doc in sorted(documents, key=lambda d: (not d.current, d.rev.doc_key, d.rev.as_of)):
        rev = doc.rev
        tail = rev.doc_key.split(":", 2)[-1]
        if not doc.current:
            doc.page = free(f"{LORE_ROOT}/legacy/{KIND_DIRS.get(rev.kind, 'media')}/"
                            f"{slugify(rev.title) if rev.kind == 'article' else tail}-{rev.sha[:8]}.md", doc)
        elif rev.kind == "comic":
            doc.page = COMICS_PAGE
        elif rev.kind in ("universe", "skinline"):
            name = rev.universe if rev.kind == "skinline" else rev.title
            doc.page = f"{LORE_ROOT}/universes/{slugify(name or GENERIC_MULTIVERSE)}.md"
        elif rev.kind == "article":
            doc.page = free(f"{LORE_ROOT}/articles/{slugify(rev.title)}.md", doc)
        else:
            doc.page = f"{LORE_ROOT}/{KIND_DIRS[rev.kind]}/{tail}.md"


# --- database -----------------------------------------------------------------------------------

DOCUMENTS_DDL = """CREATE TABLE lore_documents(doc_key VARCHAR, sha256 VARCHAR, kind VARCHAR, entity_key VARCHAR,
    title VARCHAR, status VARCHAR, status_rule VARCHAR, universe VARCHAR, inconsistent BOOLEAN, source VARCHAR,
    url VARCHAR, source_sha256 VARCHAR, as_of VARCHAR, fetched_at VARCHAR, license VARCHAR, is_current BOOLEAN,
    superseded_by_key VARCHAR, superseded_by_sha VARCHAR, page VARCHAR, text VARCHAR, categories JSON, meta JSON,
    PRIMARY KEY(doc_key, sha256))"""
LINKS_DDL = """CREATE TABLE lore_links(doc_key VARCHAR, sha256 VARCHAR, entity_kind VARCHAR, entity_id VARCHAR,
    relation VARCHAR)"""


def has_lore(db) -> bool:
    return bool(db.execute("SELECT 1 FROM information_schema.tables WHERE table_name='lore_documents'").fetchone())


def catalog_champions(db) -> dict[str, str]:
    """Normalised champion name or id → Data Dragon id, for linking lore to catalog champions."""
    if not db.execute("SELECT 1 FROM information_schema.tables WHERE table_name='catalog'").fetchone():
        return {}
    found: dict[str, str] = {}
    for key, name in db.execute("SELECT DISTINCT id, name FROM catalog WHERE kind='champions' AND mode=''").fetchall():
        found[norm(key)] = key
        if name:
            found.setdefault(norm(name), key)
    return found


def links_of(doc: Document, champions: dict[str, str]) -> list[tuple[str, str]]:
    rev = doc.rev
    if rev.kind == "champion":
        names = [rev.meta["name"]]
    elif rev.kind in ("story", "skinline"):
        names = rev.meta.get("champions") or []
    else:
        return []
    return [(champions[norm(n)], "biography" if rev.kind == "champion" else rev.kind)
            for n in names if norm(n) in champions]


def ingest(s: Settings) -> int:
    """Rebuild ``lore_documents`` and ``lore_links`` from the stored snapshots (offline)."""
    if not s.database_path.exists():
        raise ValueError("Run lolwiki sync-lore first.")
    with duckdb.connect(str(s.database_path)) as db:
        ensure_lore_schema(db)
        rows = db.execute("""SELECT source,kind,key,url,sha256,path,as_of,fetched_at FROM lore_snapshots
                             ORDER BY as_of, fetched_at, url""").fetchall()
        if not rows:
            raise ValueError("No lore snapshots: run lolwiki sync-lore first.")
        champions = catalog_champions(db)
        documents = classify(read_revisions(rows))
        assign_pages(documents)
        db.execute("BEGIN")
        db.execute("DROP TABLE IF EXISTS lore_links")
        db.execute("DROP TABLE IF EXISTS lore_documents")
        db.execute(DOCUMENTS_DDL)
        db.execute(LINKS_DDL)
        for doc in documents:
            r = doc.rev
            db.execute("INSERT INTO lore_documents VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       [r.doc_key, r.sha, r.kind, r.entity_key, r.title, doc.status, doc.rule, doc.universe,
                        doc.inconsistent, r.source, r.url, r.source_sha, r.as_of, r.fetched_at, r.license,
                        doc.current, doc.superseded_by[0] if doc.superseded_by else None,
                        doc.superseded_by[1] if doc.superseded_by else None, doc.page, r.text,
                        json.dumps(r.categories), json.dumps(r.meta, ensure_ascii=False)])
            for entity, relation in links_of(doc, champions):
                db.execute("INSERT INTO lore_links VALUES (?,?,?,?,?)", [r.doc_key, r.sha, "champions", entity, relation])
        db.execute("COMMIT")
    return len(documents)


COLUMNS = ("doc_key sha256 kind entity_key title status status_rule universe inconsistent source url source_sha256 "
           "as_of fetched_at license is_current superseded_by_key superseded_by_sha page text categories meta").split()


def load_documents(db) -> list[dict]:
    rows = db.execute(f"SELECT {', '.join(COLUMNS)} FROM lore_documents ORDER BY kind, doc_key, as_of, sha256").fetchall()
    documents = []
    for row in rows:
        doc = dict(zip(COLUMNS, row))
        doc["categories"], doc["meta"] = json.loads(doc["categories"]), json.loads(doc["meta"])
        documents.append(doc)
    return documents


def champion_lore_paths(db) -> dict[str, list[tuple[str, str]]]:
    """Catalog champion id → [(label, wiki path)] of its current lore pages (empty before ``build-lore``)."""
    if not has_lore(db):
        return {}
    rows = db.execute("""SELECT l.entity_id, d.title, d.status, d.page FROM lore_links l
                         JOIN lore_documents d USING (doc_key, sha256)
                         WHERE d.is_current AND d.kind='champion' ORDER BY 1""").fetchall()
    found: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for entity, title, status, page in rows:
        found[entity].append((f"{title} ({status})", page))
    return dict(found)


# --- pages --------------------------------------------------------------------------------------

def rel(frm: str, to: str) -> str:
    return posixpath.relpath(to, posixpath.dirname(frm))


def _day(value: str | None) -> str:
    return (value or "")[:10]


def source_line(doc: dict) -> str:
    label = SOURCE_LABELS[doc["source"]]
    meta = doc["meta"]
    if doc["source"] in ("lol-wiki", "fandom"):
        return (f"{label}: [{meta.get('article_title') or doc['title']}]({meta.get('article_url') or doc['url']}), "
                f"revision [{meta.get('revid')}]({doc['url']}); text by the wiki's contributors")
    return f"{label}: {doc['url']}"


def _date_line(doc: dict) -> str:
    if doc["source"] in ("lol-wiki", "fandom"):
        return (f"- Revision as of: {_day(doc['as_of'])}; fetched {_day(doc['fetched_at'])}; "
                f"source SHA-256 `{doc['source_sha256']}`")
    return (f"- Snapshot fetched: {_day(doc['as_of'])} (source does not publish a revision date); "
            f"source SHA-256 `{doc['source_sha256']}`")


def header(doc: dict, by_id: dict, older: list[dict], here: str) -> list[str]:
    lines = [f"- Canon status: **{doc['status']}**", f"- Status basis: {doc['status_rule']}",
             f"- Document type: {KIND_LABELS[doc['kind']]}"]
    if doc["universe"]:
        lines.append(f"- Universe: {doc['universe']}")
    if doc["inconsistent"]:
        lines.append("- Note: the wiki lists this article among those with canonical inconsistencies.")
    lines += [f"- Source: {source_line(doc)}", _date_line(doc), f"- License: {doc['license']}"]
    if doc["superseded_by_key"]:
        newer = by_id.get((doc["superseded_by_key"], doc["superseded_by_sha"]))
        if newer:
            lines.append(f"- Superseded by: [{newer['title']}]({rel(here, newer['page'])}) "
                         f"(as of {_day(newer['as_of'])}); the newer version prevails.")
    if doc["is_current"] and older:
        lines.append("- Earlier versions (retconned): " + "; ".join(
            f"[as of {_day(o['as_of'])}]({rel(here, o['page'])})" for o in older))
    return lines


def _stories(doc: dict, current: dict[tuple[str, str], dict], extra_stories: list[dict], here: str) -> list[str]:
    lines, seen = [], set()
    for story in doc["meta"].get("stories") or []:
        target = current.get(("story", story["slug"]))
        if target:
            seen.add(target["page"])
            lines.append(f"- [{story['title'] or story['slug']}]({rel(here, target['page'])})")
        else:
            lines.append(f"- {story['title'] or story['slug']}")
    for story in extra_stories:
        if story["page"] not in seen:
            seen.add(story["page"])
            lines.append(f"- [{story['title']}]({rel(here, story['page'])})")
    return lines


def render(doc: dict, by_id: dict, older: dict, current: dict, champion_pages: dict,
           related_for: dict | None = None) -> str:
    here, meta = doc["page"], doc["meta"]
    lines = [f"# {doc['title']}", "", *header(doc, by_id, older.get(doc["doc_key"], []), here)]
    if doc["kind"] == "champion":
        if target := champion_pages.get((doc["doc_key"], doc["sha256"])):
            lines.append(f"- Champion page: [{meta['name']}]({rel(here, target[0])})")
        if region := current.get(("region", meta.get("region") or "")):
            lines.append(f"- Region: [{region['title']}]({rel(here, region['page'])})")
        lines += [f"- Race: [{race['title']}]({rel(here, race['page'])})"
                  for slug in meta.get("races") or [] if (race := current.get(("race", slug)))]
        lines += ["", "## Biography", "", doc["text"], ""]
        if meta.get("short"):
            lines += ["## Short summary", "", meta["short"], ""]
        if meta.get("quote"):
            lines += ["## Quote", "", f"> {meta['quote']}" + (f" — {meta['quote_author']}" if meta.get("quote_author") else ""), ""]
        rel_info = (related_for or {}).get(doc["entity_key"], {})
        if stories := _stories(doc, current, rel_info.get("stories", []), here):
            lines += ["## Stories", "", *stories, ""]
        if media_links := rel_info.get("links", []):
            lines += ["## Related articles & media", "",
                      "Timeline articles, comics and wiki entries mentioning this champion (may contain later "
                      "canon developments or legacy/alternate-universe lore):", "",
                      *[f"- [{label}]({rel(here, target_page)}) — {note}" for label, target_page, note in media_links],
                      ""]
    elif doc["kind"] == "story":
        champions = [f"[{n}]({rel(here, current[('champion', norm(n))]['page'])})" if ("champion", norm(n)) in current
                     else n for n in meta.get("champions") or []]
        if meta.get("published"):
            lines += [f"- Published: {_day(meta['published'])}"]
        if champions:
            lines += [f"- Featured champions: {', '.join(champions)}"]
        lines += ["", "## Story", "", doc["text"], ""]
    else:
        # Articles that open with their own headings need no "Text" wrapper above them.
        lines += [""] if doc["text"].lstrip().startswith("#") else ["", "## Text", ""]
        lines += [doc["text"], ""]
    return "\n".join(lines).rstrip("\n") + "\n"


def render_universe(page: str, docs: list[dict], by_id: dict, older: dict, current: dict) -> str:
    universe = next((d for d in docs if d["kind"] == "universe"), None)
    skinlines = sorted((d for d in docs if d["kind"] == "skinline"), key=lambda d: (d["title"].casefold(), d["doc_key"]))
    if universe:
        lines = [f"# {universe['title']}", "", *header(universe, by_id, older.get(universe["doc_key"], []), page), "",
                 "## Description", "", universe["text"] or "No description published.", ""]
    else:
        lines = [f"# {GENERIC_MULTIVERSE}", "", "- Canon status: **multiverse**",
                 "- Status basis: Skinlines belonging to no CommunityDragon skin universe: generic multiverse.",
                 "- Document type: skin universe", f"- Universe: {GENERIC_MULTIVERSE}",
                 f"- Source: {SOURCE_LABELS['cdragon']}", f"- License: {RIOT_LICENSE}", "",
                 "## Description", "", "Skinlines that CommunityDragon assigns to no skin universe. By decision of this "
                 "wiki they are all treated as one generic multiverse, outside Runeterra Prime.", ""]
    if skinlines:
        lines += [f"## Skinlines ({len(skinlines)})", ""]
    for line in skinlines:
        lines += [f"### {line['title']}", "", f"- Canon status: **{line['status']}** — {line['status_rule']}",
                  f"- Snapshot fetched: {_day(line['as_of'])}; source SHA-256 `{line['source_sha256']}`"]
        names = line["meta"].get("champions") or []
        if names:
            links = [f"[{n}]({rel(page, current[('champion', norm(n))]['page'])})" if ("champion", norm(n)) in current
                     else n for n in names]
            lines.append(f"- Champions with skins in this skinline: {', '.join(links)}")
        lines += ["", line["text"] or "No description published.", ""]
        for skin in line["meta"].get("skins") or []:
            lines += [f"#### {skin['name']}", ""]
            if champ := skin.get("champion"):
                champ_link = (f"[{champ}]({rel(page, current[('champion', norm(champ))]['page'])})"
                              if ("champion", norm(champ)) in current else champ)
                lines.append(f"- Champion: {champ_link}")
            lines += ["", skin["description"] or "No skin lore published.", ""] if skin.get("champion") else [
                skin["description"] or "No skin lore published.", ""]
    return "\n".join(lines).rstrip("\n") + "\n"


def render_comics(docs: list[dict]) -> str:
    sample = docs[0]
    lines = ["# Comics", "", "- Canon status: **canon**", "- Status basis: Current Riot Universe publication; "
             "each comic's own story may be set in an alternate universe (see its description).",
             "- Document type: comic", f"- Source: {SOURCE_LABELS['riot-universe']}: {sample['url']}",
             f"- Snapshot fetched: {_day(sample['as_of'])}", f"- License: {RIOT_LICENSE}", ""]
    groups: dict[str, list[dict]] = defaultdict(list)
    for doc in docs:
        groups[doc["meta"].get("group") or "Comics"].append(doc)
    for group in sorted(groups):
        lines += [f"## {group}", ""]
        for doc in sorted(groups[group], key=lambda d: d["doc_key"]):
            lines += [f"### {doc['title']}", "", doc["text"] or "No description published.", ""]
    return "\n".join(lines).rstrip("\n") + "\n"


def canon_page(documents: list[dict]) -> str:
    live = [d for d in documents if d["is_current"]]
    counts = {status: sum(1 for d in live if d["status"] == status) for status in STATUSES}
    lines = ["# How canon status works", "",
             "Every lore page declares a **canon status** on its second line. The status comes from the source "
             "and from fixed rules, never from a language model.", "",
             "| Status | Meaning | Current documents |", "|---|---|---|",
             *[f"| {status} | {STATUS_HELP[status]} | {counts[status]} |" for status in STATUSES], "",
             "## Rules", "",
             "1. Riot's current Universe publication is **canon**, as of the date of the snapshot.",
             "2. When a source publishes a newer version about the same subject, the newer version is canon and the "
             "older one becomes **retconned** (kept under `facts/lore/legacy/`, linked from the current page).",
             "3. Wiki articles in the categories Old lore, Old Legacy lore and Old places are **retconned**.",
             "4. Skin universes and wiki Alternate Universe articles are **multiverse**. A skinline belonging to no skin "
             "universe is in the generic multiverse.",
             "5. **Non-canon** is used when the source says so (wiki category Non-canonical lore) or for "
             "**Legends of Runeterra** content.",
             "6. **Legends of Runeterra** material (cards, flavour text, expansions such as the Darkin Saga, "
             "Path of Champions) is treated as **what-if / world-building (non-canon)** — it explores the "
             "setting and hypothetical scenarios, but is **not** part of the main Runeterra Prime canon storyline.",
             "7. Articles the wiki lists among canonical inconsistencies are flagged; their status is unchanged.", "",
             "Canon is time-dependent: \"canon\" means canon as of the revision date on the page.", ""]
    return "\n".join(lines)


def index_page(documents: list[dict]) -> str:
    live = [d for d in documents if d["is_current"]]
    old = [d for d in documents if not d["is_current"]]
    lines = ["# Lore of the League of Legends universe", "",
             "Lore documents with their canon status (see [how canon status works](canon.md)). Riot's text is the "
             "canon as of the snapshot date; wiki articles carry their own revision date.", ""]
    seen: set[str] = set()

    def section(title: str, docs: list[dict], note: str = "") -> None:
        docs = [d for d in docs if d["page"] not in seen]
        if not docs:
            return
        lines.extend([f"## {title} ({len(docs)})", "", *([note, ""] if note else [])])
        for d in sorted(docs, key=lambda d: (d["title"].casefold(), d["doc_key"])):
            seen.add(d["page"])
            lines.append(f"- [{d['title']}]({rel(f'{LORE_ROOT}/index.md', d['page'])}) — {d['status']}"
                         + (f" ({d['universe']})" if d["universe"] and d["kind"] != "skinline" else ""))
        lines.append("")

    for kind, title in (("champion", "Champions"), ("region", "Regions"), ("race", "Races"), ("story", "Stories")):
        section(title, [d for d in live if d["kind"] == kind])
    universes = {}
    for d in live:
        if d["kind"] in ("universe", "skinline"):
            name = d["title"] if d["kind"] == "universe" else d["universe"]
            universes.setdefault(d["page"], dict(title=name, page=d["page"], status="multiverse", universe=None,
                                                 kind="universe", doc_key=d["page"]))
    section("Skin universes (with their skinlines)", list(universes.values()))
    if comics := [d for d in live if d["kind"] == "comic"]:
        section("Comics", [dict(title=f"Comics ({len(comics)} entries)", page=COMICS_PAGE, status="canon",
                                universe=None, kind="comic", doc_key=COMICS_PAGE)])
    articles = [d for d in live if d["kind"] == "article"]
    for status, title in (("retconned", "Retconned lore"), ("non-canon", "Non-canon lore"),
                          ("multiverse", "Alternate universe articles"), ("canon", "Canon wiki articles")):
        section(title, [d for d in articles if d["status"] == status])
    if old:
        section("Earlier versions replaced by newer lore", old, "Kept for history; the newer version prevails.")
    return "\n".join(lines).rstrip("\n") + "\n"


def prune(root: Path, keep: set[Path]) -> None:
    if not root.exists():
        return
    for path in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if path.is_file() and path not in keep:
            path.unlink()
        elif path.is_dir() and not any(path.iterdir()):
            path.rmdir()


TIMELINE_PREFIXES = ("recent-history", "timeline", "canonical-inconsistencies", "ages-of-runeterra")
RELATED_STATUS_ORDER = {"canon": 0, "retconned": 1, "non-canon": 2, "multiverse": 3}


def _champion_related(documents: list[dict]) -> dict[str, dict]:
    """Cross-links for each champion lore page: extra stories, comics, timeline and wiki articles."""
    champ_names = {d["entity_key"]: d["meta"]["name"]
                   for d in documents if d["is_current"] and d["kind"] == "champion" and d["meta"].get("name")}
    if not champ_names:
        return {}
    patterns = {key: re.compile(r"(?<!\w)" + re.escape(name) + r"(?!\w)") for key, name in champ_names.items()}
    stories: dict[str, list[dict]] = defaultdict(list)
    raw_links: dict[str, dict[tuple[str, str], tuple[int, int, str, str, str]]] = defaultdict(dict)

    def add_link(champ_key: str, label: str, page: str, status: str, source: str, note: str) -> None:
        raw_links[champ_key].setdefault(
            (page, label),
            (RELATED_STATUS_ORDER.get(status, 9), SOURCE_RANK.get(source, 9), label, page, note),
        )

    for doc in documents:
        if not doc["is_current"]:
            continue
        kind = doc["kind"]
        if kind == "story":
            for name in doc["meta"].get("champions") or []:
                if (key := norm(name)) in champ_names:
                    stories[key].append(doc)
        elif kind == "comic":
            haystack = f"{doc['title']} {doc['text']}"
            for key, pat in patterns.items():
                if pat.search(haystack):
                    add_link(key, f"Comic: {doc['title']}", COMICS_PAGE, doc["status"], doc["source"],
                             f"{doc['status']} (comic)")
        elif kind == "skinline":
            universe = doc["universe"] or GENERIC_MULTIVERSE
            for name in doc["meta"].get("champions") or []:
                if (key := norm(name)) in champ_names:
                    add_link(key, universe, doc["page"], doc["status"], doc["source"],
                             f"{doc['status']} (skin universe)")
        elif kind == "article":
            matched: set[str] = set()
            if doc["entity_key"] in champ_names:
                matched.add(doc["entity_key"])
            for cat in doc["categories"]:
                for candidate in (norm(cat), norm(re.sub(r"\s+lore$", "", cat, flags=re.I))):
                    if candidate in champ_names:
                        matched.add(candidate)
            if slugify(doc["title"]).startswith(TIMELINE_PREFIXES):
                text = doc["text"] or ""
                for key, pat in patterns.items():
                    if pat.search(text):
                        matched.add(key)
            note = f"{doc['status']} ({doc['source']})"
            for key in matched:
                add_link(key, doc["title"], doc["page"], doc["status"], doc["source"], note)

    result: dict[str, dict] = {}
    for key in champ_names:
        ordered_links = sorted(raw_links.get(key, {}).values(), key=lambda x: (x[0], x[1], x[2].casefold(), x[3]))
        ordered_stories = sorted(stories.get(key, []), key=lambda d: (d["title"].casefold(), d["doc_key"]))
        result[key] = dict(stories=ordered_stories, links=[(lbl, pg, nt) for _, _, lbl, pg, nt in ordered_links])
    return result


def build_pages(s: Settings) -> int:
    """Write ``wiki/facts/lore`` from ``lore_documents`` (offline, deterministic)."""
    if not s.database_path.exists():
        raise ValueError("Run lolwiki sync-lore first.")
    with duckdb.connect(str(s.database_path), read_only=True) as db:
        if not has_lore(db):
            raise ValueError("Run lolwiki build-lore after lolwiki sync-lore.")
        documents = load_documents(db)
        champion_pages = {(doc_key, sha): (entity_path(db, "champions", entity_id), entity_id)
                          for doc_key, sha, entity_id in db.execute(
                              "SELECT doc_key, sha256, entity_id FROM lore_links WHERE relation='biography'").fetchall()}
    by_id = {(d["doc_key"], d["sha256"]): d for d in documents}
    current = {(d["kind"], d["entity_key"] if d["kind"] == "champion" else d["doc_key"].split(":", 2)[-1]): d
               for d in documents if d["is_current"]}
    older: dict[str, list[dict]] = defaultdict(list)
    for d in documents:
        if not d["is_current"]:
            older[d["doc_key"]].append(d)
    related_for = _champion_related(documents)
    wiki = s.wiki_dir
    written: set[str] = set()

    def put(rel_path: str, content: str) -> None:
        write_if_changed(wiki / rel_path, content)
        written.add(rel_path)

    shared: dict[str, list[dict]] = defaultdict(list)
    for doc in documents:
        if doc["kind"] in ("universe", "skinline") and doc["is_current"]:
            shared[doc["page"]].append(doc)
        elif doc["kind"] == "comic" and doc["is_current"]:
            shared[COMICS_PAGE].append(doc)
        else:
            put(doc["page"], render(doc, by_id, older, current, champion_pages, related_for))
    for page, docs in shared.items():
        put(page, render_comics(docs) if page == COMICS_PAGE else render_universe(page, docs, by_id, older, current))
    put(f"{LORE_ROOT}/index.md", index_page(documents))
    put(f"{LORE_ROOT}/canon.md", canon_page(documents))
    prune(wiki / LORE_ROOT, {wiki / p for p in written})
    link_home(wiki)
    return len(written)


def link_home(wiki: Path) -> None:
    """Add the lore entry to ``wiki/index.md`` (``build-facts`` writes the same line when lore pages exist)."""
    home = wiki / "index.md"
    if not home.exists():
        return
    text = home.read_text(encoding="utf-8")
    if LORE_HOME_LINE in text:
        return
    marker = "- Game patch notes:"
    if marker in text:
        text = text.replace(marker, f"{LORE_HOME_LINE}\n{marker}", 1)
    else:
        text = text.rstrip("\n") + f"\n{LORE_HOME_LINE}\n"
    write_if_changed(home, text)


def build(s: Settings) -> tuple[int, int]:
    """(documents, pages): ingest the snapshots, then write the deterministic pages."""
    documents = ingest(s)
    return documents, build_pages(s)


# --- navigation helpers -------------------------------------------------------------------------

_STATUS_RE = re.compile(r"^- Canon status: \*\*([a-z-]+)\*\*", re.M)
_UNIVERSE_RE = re.compile(r"^- Universe: (.+)$", re.M)


def lore_meta(root: Path, page: str) -> dict:
    """Canon status (and universe) a lore page declares in its header; empty for any other page."""
    if not page.startswith((LORE_ROOT + "/", KNOWLEDGE_ROOT + "/")):
        return {}
    try:
        with (root / page).open(encoding="utf-8") as file:
            head = "".join(next(file, "") for _ in range(40))
    except OSError:
        return {}
    meta = {}
    if status := _STATUS_RE.search(head):
        meta["canon_status"] = status[1]
    if universe := _UNIVERSE_RE.search(head):
        meta["universe"] = universe[1].strip()
    return meta


def lore_track(s: Settings, ctx: dict) -> dict | None:
    """Profile history track: every lore revision linked to a champion, with its canon status."""
    if ctx["kind"] != "champions" or ctx.get("mode") or not s.database_path.exists():
        return None
    with duckdb.connect(str(s.database_path), read_only=True) as db:
        if not has_lore(db):
            return None
        rows = db.execute("""SELECT d.as_of, d.title, d.kind, d.status, d.status_rule, d.is_current, d.page, d.meta
                             FROM lore_links l JOIN lore_documents d USING (doc_key, sha256)
                             WHERE l.entity_id=? AND l.entity_kind='champions'
                             ORDER BY substr(d.as_of, 1, 10) DESC,
                                      CASE d.status WHEN 'canon' THEN 0 WHEN 'retconned' THEN 1
                                                    WHEN 'non-canon' THEN 2 ELSE 3 END,
                                      CASE d.kind WHEN 'champion' THEN 0 WHEN 'story' THEN 1 ELSE 2 END, d.doc_key""",
                          [ctx["id"]]).fetchall()
    entries = []
    for as_of, title, kind, status, rule, current, page, raw_meta in rows:
        meta = json.loads(raw_meta) if raw_meta else {}
        items = [dict(context=f"{KIND_LABELS[kind]}: {title}", text=f"Canon status {status}. {rule}")]
        if kind == "champion" and (short := (meta.get("short") or "").strip()):
            items.append(dict(context="Short summary", text=short))
        entries.append(dict(version=_day(as_of), event="current" if current else "superseded", path=page,
                            published_at=_day(as_of), changes=[], notes=[dict(group=status, items=items)]))
    return dict(source="lore", coverage=sorted({e["version"] for e in entries}, reverse=True), entries=entries)
