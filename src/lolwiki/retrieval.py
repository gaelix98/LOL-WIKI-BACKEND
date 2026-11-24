import math
import re
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path


def pages(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*.md")
                  if p.is_file() and p.resolve().is_relative_to(root.resolve()))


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


def patch_fragments(root: Path, entity: str) -> tuple[list[str], list[tuple[str, str, str, list[tuple[str, str]]]]]:
    """Structured form of `patch_history`: (game_patch, path, mode, [(heading_context, line)])."""
    covered: list[str] = []
    evidence: list[tuple[str, str, str, list[tuple[str, str]]]] = []
    if not entity.strip():
        return covered, evidence
    mention = re.compile(r"(?<!\w)" + re.escape(entity.strip()) + r"(?!\w)", re.I)
    patches = (p for p in (root / "knowledge" / "patches").glob("*.md")
               if re.fullmatch(r"\d+\.\d+", p.stem))
    for path in sorted(patches, key=lambda p: tuple(map(int, p.stem.split(".")))):
        covered.append(path.stem)
        stack: dict[int, str] = {}
        by_mode: dict[str, list[tuple[str, str]]] = defaultdict(list)
        in_flat_block = False
        for line in path.read_text(encoding="utf-8").splitlines():
            if heading := re.match(r"^(#{1,6}) (.+)$", line):
                depth = len(heading[1])
                stack = {k: v for k, v in stack.items() if k < depth}
                stack[depth] = heading[2]
                in_flat_block = False
                continue
            if not line.startswith("- "):
                continue
            headings = [v for k, v in stack.items() if k > 1]
            in_entity_heading = any(mention.fullmatch(v) for v in headings)
            in_flat_champions = (
                not in_entity_heading
                and any(h.casefold() == "champions" for h in headings)
            )
            line_mentions_entity = bool(mention.search(line))
            if in_entity_heading:
                matched = True
            elif in_flat_champions:
                if line_mentions_entity:
                    in_flat_block = True
                    matched = True
                elif in_flat_block:
                    if _FLAT_SUBJECT_RE.search(line):
                        in_flat_block = False
                        matched = False
                    else:
                        matched = True
                else:
                    matched = False
            else:
                matched = line_mentions_entity
            if matched:
                mode = _classify_mode(headings)
                prefix = " / ".join(headings)
                by_mode[mode].append((prefix, line[2:]))
        rel_path = path.relative_to(root).as_posix()
        for mode, fragments in by_mode.items():
            evidence.append((path.stem, rel_path, mode, fragments))
    return covered, evidence


@lru_cache(maxsize=2)
def index(root, manifest):
    chunks, lengths = [], []
    postings = defaultdict(list)
    for path, _ in manifest:
        if path == "index.md" or path.endswith("/index.md"):
            continue
        text = (root / path).read_text(encoding="utf-8")
        title = text.split("\n", 1)[0].strip("# ")
        stack = {}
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
            words = tokens(f"{title} {heading} {body}")
            i = len(chunks)
            chunks.append(dict(path=path, heading=heading, text=body.strip()[:1800]))
            lengths.append(len(words))
            for word, count in Counter(words).items():
                postings[word].append((i, count))
    return chunks, postings, lengths, sum(lengths) / max(1, len(lengths))


def search(root: Path, query: str, limit=6):
    manifest = tuple((p, (root / p).stat().st_mtime_ns) for p in pages(root))
    chunks, postings, lengths, avg = index(root, manifest)
    scores = defaultdict(float)
    for token in set(tokens(query)):
        matches = postings.get(token, [])
        idf = math.log1p((len(chunks) - len(matches) + .5) / (len(matches) + .5))
        for i, freq in matches:
            scores[i] += idf * freq * 2.2 / (freq + 1.2 * (.25 + .75 * lengths[i] / avg))
    return [dict(**chunks[i], score=round(scores[i], 3))
            for i in sorted(scores, key=lambda i: (-scores[i], i))[:limit]]
