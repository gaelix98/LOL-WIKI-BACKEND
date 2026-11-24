"""Entity profiles: the current state of a catalog entity plus its history.

History is a list of independent *tracks*, one per source. Each track keeps its own
versioning, because Data Dragon versions (e.g. 16.23.1) and game patches (e.g. 26.23)
must never be conflated (see AGENTS.md):

- ``ddragon``: field-level differences between consecutive imported Data Dragon
  versions, computed deterministically from the catalog (facts, not interpretation).
- ``patch_notes``: the entity's mentions in the game patch-note pages under
  ``wiki/knowledge/patches`` (LLM synthesis of official notes), grouped by game mode.

New sources (e.g. ``lore`` with biography revisions) plug in as additional tracks
built by a function registered in ``TRACK_BUILDERS``; entries use the same shape
(``changes`` for field diffs, ``notes`` for text grouped by section).
"""

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import duckdb

from lolwiki.catalog import page_path, versions_in_db
from lolwiki.config import Settings
from lolwiki.retrieval import patch_fragments

KINDS = ("champions", "items", "runes", "summoner-spells")
FIELD_SEPARATOR = " / "
_PUBLISHED_RE = re.compile(r"Published:\s*(\S+)")


class EntityNotFound(LookupError):
    pass


def flatten(facts: dict, prefix: str = "") -> dict[str, Any]:
    """{"Q": {"Cooldown": [..]}} → {"Q / Cooldown": [..]}; lists stay leaf values."""
    flat: dict[str, Any] = {}
    for key, value in facts.items():
        path = f"{prefix}{FIELD_SEPARATOR}{key}" if prefix else key
        if isinstance(value, dict) and value:
            flat.update(flatten(value, path))
        else:
            flat[path] = value
    return flat


def _empty(value: Any) -> bool:
    return value is None or value is False or value == 0 or value in ("", [], {})


def diff(before: dict[str, Any], after: dict[str, Any]) -> list[dict]:
    """Field changes between two flattened fact sets, in the newer document's order.

    A field that appears or disappears with an empty value (e.g. a new map id listed
    as ``false``) carries no information and is skipped.
    """
    changes = []
    for field in [*after, *(key for key in before if key not in after)]:
        old, new = before.get(field), after.get(field)
        if field in before and field in after:
            if old != new:
                changes.append(dict(field=field, change="changed", before=old, after=new))
        elif field in after and not _empty(new):
            changes.append(dict(field=field, change="added", before=None, after=new))
        elif field in before and not _empty(old):
            changes.append(dict(field=field, change="removed", before=old, after=None))
    return changes


def _entry(version: str, event: str, path: str | None = None, published_at: str | None = None,
           changes: list[dict] | None = None, notes: list[dict] | None = None) -> dict:
    return dict(version=version, event=event, path=path, published_at=published_at,
                changes=changes or [], notes=notes or [])


def ddragon_track(versions: list[str], present: dict[str, dict], locale: str, kind: str,
                  entity_id: str) -> dict:
    """`versions` newest first; `present` maps version → facts for versions containing the entity."""
    ordered = list(reversed(versions))
    entries, previous = [], None
    for index, version in enumerate(ordered):
        path = page_path(version, locale, kind, entity_id)
        if version in present:
            current = flatten(present[version])
            if previous is None and index > 0:
                entries.append(_entry(version, "introduced", path))
            elif previous is not None and (changes := diff(previous, current)):
                entries.append(_entry(version, "changed", path, changes=changes))
            previous = current
        elif previous is not None:
            entries.append(_entry(version, "removed"))
            previous = None
    return dict(source="ddragon", coverage=ordered, entries=entries[::-1])


def _published(root: Path, rel_path: str) -> str | None:
    try:
        with (root / rel_path).open(encoding="utf-8") as page:
            head = "".join(next(page, "") for _ in range(5))
    except OSError:
        return None
    match = _PUBLISHED_RE.search(head)
    return match[1] if match else None


def patch_notes_track(wiki_dir: Path, name: str) -> dict:
    covered, fragments = patch_fragments(wiki_dir, name)
    by_patch: dict[str, dict] = {}
    for patch, path, mode, lines in fragments:
        entry = by_patch.setdefault(patch, _entry(patch, "mentioned", path, _published(wiki_dir, path)))
        entry["notes"].append(dict(group=mode, items=[dict(context=context or None, text=text)
                                                      for context, text in lines]))
    return dict(source="patch_notes", coverage=covered, entries=list(by_patch.values())[::-1])


TrackBuilder = Callable[[Settings, dict], dict]

TRACK_BUILDERS: list[TrackBuilder] = [
    lambda s, ctx: ddragon_track(ctx["versions"], ctx["present"], ctx["locale"], ctx["kind"], ctx["id"]),
    lambda s, ctx: patch_notes_track(s.wiki_dir, ctx["name"]),
]


def entity_profile(s: Settings, kind: str, entity_id: str) -> dict:
    if kind not in KINDS:
        raise EntityNotFound(f"{kind}/{entity_id}")
    if not s.database_path.exists():
        raise ValueError("Run lolwiki sync-catalog first.")
    locale = s.ddragon_locale
    with duckdb.connect(str(s.database_path), read_only=True) as db:
        versions = versions_in_db(db, locale)
        rows = db.execute("SELECT version, name, facts FROM catalog WHERE locale=? AND kind=? AND id=?",
                          [locale, kind, entity_id]).fetchall()
    if not rows:
        raise EntityNotFound(f"{kind}/{entity_id}")
    present = {version: json.loads(facts) for version, _, facts in rows}
    names = {version: name for version, name, _ in rows}
    latest = next(v for v in versions if v in present)
    context = dict(versions=versions, present=present, locale=locale, kind=kind, id=entity_id,
                   name=names[latest])
    return dict(
        kind=kind, id=entity_id, name=names[latest], locale=locale,
        current=dict(version=latest, latest_catalog=versions[0], path=page_path(latest, locale, kind, entity_id),
                     facts=present[latest]),
        history=[build(s, context) for build in TRACK_BUILDERS],
    )
