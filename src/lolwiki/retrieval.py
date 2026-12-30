import math
import os
import posixpath
import re
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path


def _scan(base: Path, folder: Path | None = None):
    """(relative path, mtime_ns) of every Markdown page below `base`, from the directory listing itself
    (one stat per file would be very slow on synced drives)."""
    with os.scandir(folder or base) as entries:
        for entry in entries:
            if entry.is_dir():
                yield from _scan(base, Path(entry.path))
            elif entry.name.endswith(".md") and entry.is_file():
                # Only symlinks can point outside the wiki.
                if entry.is_symlink() and not Path(entry.path).resolve().is_relative_to(base):
                    continue
                yield Path(entry.path).relative_to(base).as_posix(), entry.stat().st_mtime_ns


def manifest(root: Path) -> tuple[tuple[str, int], ...]:
    return tuple(sorted(_scan(root.resolve())))


def pages(root: Path) -> list[str]:
    return [path for path, _ in manifest(root)]


def tokens(text):
    return re.findall(r"[^\W_]+", text.casefold())


_FLAT_SUBJECT_RE = re.compile(
    r"(?:"
    r"is (?:introduced|the subject of|receiving|added|mentioned in|being adjusted)"
    r"|A new version of\b"
    r"|Balance adjustments were applied to\b"
    r"|receives balance\b"
    r")",
    re.I,
)


def _classify_mode(headings: list[str]) -> str:
    joined = " / ".join(headings).casefold()
    if "classic" in joined:
        return "League Classic"
    if "mayhem" in joined:
        return "ARAM: Mayhem"
    if "aram" in joined:
        return "ARAM"
    if "arena" in joined:
        return "Arena"
    if "bugfix" in joined or "qol" in joined:
        return "Bugfixes & QoL"
    if any(h.casefold() in {"champions", "items", "systems", "runes", "summoner spells"} for h in headings):
        return "Summoner's Rift / Main Game"
    return headings[0] if headings else "Patch Overview"


def patch_history(root: Path, entity: str) -> tuple[list[str], list[dict]]:
    """Read canonical patch pages, preserving subsections and separating game modes."""
    covered, fragments = patch_fragments(root, entity)
    evidence = [dict(source_type="game_patch_notes", game_patch=patch, mode=mode, path=path,
                     text="\n".join(f"{context}: {line}" if context else line for context, line in lines))
                for patch, path, mode, lines in fragments]
    return covered, evidence


@lru_cache(maxsize=64)
def _bullets(path: str, _mtime_ns: int) -> tuple[tuple, ...]:
    """Bullet lines of a patch page with their heading context, parsed once per file version
    (the wiki build matches every catalog entity against the same pages).

    Each bullet: (section, headings, casefolded headings, under "Champions", text, casefolded text,
    starts a new flat subject). `section` changes at every heading.
    """
    bullets, stack, section = [], {}, 0
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if heading := re.match(r"^(#{1,6}) (.+)$", line):
            depth = len(heading[1])
            stack = {k: v for k, v in stack.items() if k < depth}
            stack[depth] = heading[2]
            section += 1
            continue
        if not line.startswith("- "):
            continue
        headings = tuple(v for k, v in stack.items() if k > 1)
        bullets.append((section, headings, frozenset(h.casefold() for h in headings),
                        "champions" in {h.casefold() for h in headings}, line, line.casefold(),
                        bool(_FLAT_SUBJECT_RE.search(line))))
    return tuple(bullets)


def patch_fragments(root: Path, entity: str) -> tuple[list[str], list[tuple[str, str, str, list[tuple[str, str]]]]]:
    """Structured form of `patch_history`: (game_patch, path, mode, [(heading_context, line)])."""
    covered: list[str] = []
    evidence: list[tuple[str, str, str, list[tuple[str, str]]]] = []
    if not entity.strip():
        return covered, evidence
    name = entity.strip()
    folded = name.casefold()
    mention = re.compile(r"(?<!\w)" + re.escape(name) + r"(?!\w)", re.I)
    patches = (p for p in (root / "knowledge" / "patches").glob("*.md")
               if re.fullmatch(r"\d+\.\d+", p.stem))
    for path in sorted(patches, key=lambda p: tuple(map(int, p.stem.split(".")))):
        covered.append(path.stem)
        by_mode: dict[str, list[tuple[str, str]]] = defaultdict(list)
        in_flat_block, current = False, None
        for section, headings, folded_headings, champions, line, folded_line, new_subject in _bullets(
                str(path), path.stat().st_mtime_ns):
            if section != current:
                in_flat_block, current = False, section
            in_entity_heading = folded in folded_headings and any(mention.fullmatch(v) for v in headings)
            in_flat_champions = not in_entity_heading and champions
            line_mentions_entity = folded in folded_line and bool(mention.search(line))
            if in_entity_heading:
                matched = True
            elif in_flat_champions:
                if line_mentions_entity:
                    in_flat_block = True
                    matched = True
                elif in_flat_block:
                    if new_subject:
                        in_flat_block = False
                        matched = False
                    else:
                        matched = True
                else:
                    matched = False
            else:
                matched = line_mentions_entity
            if matched:
                by_mode[_classify_mode(list(headings))].append((" / ".join(headings), line[2:]))
        rel_path = path.relative_to(root).as_posix()
        for mode, fragments in by_mode.items():
            evidence.append((path.stem, rel_path, mode, fragments))
    return covered, evidence


SECTION_CHARS = 6000
SNIPPET_CHARS = 1800
LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)\s]+)\)")


def _split(body: str) -> list[str]:
    """Split a long section at line boundaries, repeating the header of a table cut in two."""
    parts: list[str] = []
    current: list[str] = []
    header: list[str] = []
    size = 0
    previous = ""
    for line in body.splitlines():
        if line.startswith("|"):
            if not previous.startswith("|"):
                header = [line]
            elif len(header) == 1 and re.fullmatch(r"\|[\s:|-]+\|?", line):
                header.append(line)
        else:
            header = []
        if current and size + len(line) + 1 > SECTION_CHARS:
            parts.append("\n".join(current))
            current = header.copy() if line.startswith("|") and line not in header else []
            size = sum(len(h) + 1 for h in current)
        current.append(line)
        size += len(line) + 1
        previous = line
    if current:
        parts.append("\n".join(current))
    return parts


def _links(page: str, text: str) -> list[dict]:
    """Markdown links of a section that point at other wiki pages, as wiki-relative paths."""
    links, seen = [], set()
    for label, target in LINK_RE.findall(text):
        target = target.split("#", 1)[0]
        if "://" in target or target.startswith(("/", "mailto:")) or not target.endswith(".md"):
            continue
        path = posixpath.normpath(posixpath.join(posixpath.dirname(page), target))
        if path.startswith("../") or path in seen:
            continue
        seen.add(path)
        links.append(dict(label=label, path=path))
    return links


@lru_cache(maxsize=1024)
def _sections(file: str, page: str, _mtime_ns: int) -> tuple[str, tuple[dict, ...]]:
    text = Path(file).read_text(encoding="utf-8")
    title = text.split("\n", 1)[0].strip("# ")
    sections: list[dict] = []
    stack: dict[int, str] = {}
    for part in re.split(r"(?m)(?=^#{1,6} )", text):
        if not part.strip():
            continue
        line, _, body = part.partition("\n")
        depth = len(line) - len(line.lstrip("#"))
        stack = {k: v for k, v in stack.items() if k < depth}
        stack[depth] = line.strip("# ")
        heading = " / ".join(stack.values())
        if not body.strip():
            continue
        pieces = _split(body.strip())
        for n, piece in enumerate(pieces, 1):
            label = f"{heading} (part {n}/{len(pieces)})" if len(pieces) > 1 else heading
            sections.append(dict(section=len(sections), heading=label, text=piece, links=_links(page, piece)))
    return title, tuple(sections)


def resolve_page(root: Path, page: str) -> str | None:
    """Wiki-relative path of an existing Markdown page inside `root`, or None."""
    base = root.resolve()
    path = (base / page.strip().lstrip("/")).resolve()
    if path.suffix != ".md" or not path.is_relative_to(base) or not path.is_file():
        return None
    return path.relative_to(base).as_posix()


def page_sections(root: Path, page: str) -> tuple[str, str, tuple[dict, ...]]:
    """Path, title and sections of a wiki page; long sections are split into parts, never truncated."""
    if (rel := resolve_page(root, page)) is None:
        raise ValueError(f"Wiki page not found: {page}")
    path = root.resolve() / rel
    return rel, *_sections(str(path), rel, path.stat().st_mtime_ns)


@lru_cache(maxsize=2)
def index(root, manifest):
    chunks, lengths = [], []
    postings = defaultdict(list)
    for path, mtime in manifest:
        if path == "index.md" or path.endswith("/index.md"):
            continue
        title, sections = _sections(str(root / path), path, mtime)
        for section in sections:
            words = tokens(f"{title} {section['heading']} {section['text']}")
            i = len(chunks)
            chunks.append(dict(path=path, section=section["section"], heading=section["heading"],
                               text=section["text"]))
            lengths.append(len(words))
            for word, count in Counter(words).items():
                postings[word].append((i, count))
    return chunks, postings, lengths, sum(lengths) / max(1, len(lengths))


def search(root: Path, query: str, limit=6):
    chunks, postings, lengths, avg = index(root, manifest(root))
    scores = defaultdict(float)
    for token in set(tokens(query)):
        matches = postings.get(token, [])
        idf = math.log1p((len(chunks) - len(matches) + .5) / (len(matches) + .5))
        for i, freq in matches:
            scores[i] += idf * freq * 2.2 / (freq + 1.2 * (.25 + .75 * lengths[i] / avg))
    return [dict(chunks[i], text=chunks[i]["text"][:SNIPPET_CHARS], score=round(scores[i], 3))
            for i in sorted(scores, key=lambda i: (-scores[i], i))[:limit]]
