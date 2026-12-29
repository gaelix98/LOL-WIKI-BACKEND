"""Entity profiles: the current state of a catalog entity plus its history.

History is a list of independent *tracks*, one per source. Each track keeps its own
versioning, because Data Dragon versions (e.g. 16.23.1) and game patches (e.g. 26.23)
must never be conflated (see AGENTS.md):

- ``ddragon``: field-level differences between consecutive imported Data Dragon
  versions, computed deterministically from the catalog (facts, not interpretation).
- ``patch_notes``: the entity's mentions in the game patch-note pages under
  ``wiki/knowledge/patches`` (LLM synthesis of official notes), grouped by game mode.
- ``game_data``: ability values (CommunityDragon) that changed between imported client
  patches (e.g. 16.22 → 16.23), champions only.
- ``lore``: the champion's lore documents (biography, stories, skinlines) with their canon
  status and earlier revisions, from ``lolwiki.lore`` (champions only, after ``build-lore``).

New sources plug in as additional tracks
built by a function registered in ``TRACK_BUILDERS``; entries use the same shape
(``changes`` for field diffs, ``notes`` for text grouped by section).
"""

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import duckdb

from lolwiki.catalog import (DATA_MODES, current_version, ensure_readable, history_path, live_version,
                             realm_info, versions_in_db)
from lolwiki.config import Settings
from lolwiki.game_data import enrich_facts, game_tables, game_track, media_for, spells_for
from lolwiki.lore import lore_track
from lolwiki.retrieval import patch_fragments
from lolwiki.wiki_paths import entity_game_modes, entity_path, history_of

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
                  entity_id: str, mode: str = "", history: str | None = None) -> dict:
    """`versions` newest first; `present` maps version → facts for versions containing the entity."""
    ordered = list(reversed(versions))
    path = history or history_path(kind, entity_id, mode)
    entries, previous = [], None
    for index, version in enumerate(ordered):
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


TrackBuilder = Callable[[Settings, dict], dict | None]  # None: track does not apply to this kind

TRACK_BUILDERS: list[TrackBuilder] = [
    lambda s, ctx: ddragon_track(ctx["versions"], ctx["present"], ctx["locale"], ctx["kind"], ctx["id"],
                                 ctx.get("mode", ""), ctx.get("history")),
    lambda s, ctx: patch_notes_track(s.wiki_dir, ctx["name"]),
    lambda s, ctx: game_track(s, ctx) if ctx["kind"] == "champions" else None,
    lore_track,
]


def entity_profile(s: Settings, kind: str, entity_id: str, mode: str = "") -> dict:
    if kind not in KINDS or mode not in DATA_MODES:
        raise EntityNotFound(f"{kind}/{entity_id}")
    if not s.database_path.exists():
        raise ValueError("Run lolwiki sync-catalog first.")
    locale = s.ddragon_locale
    with duckdb.connect(str(s.database_path), read_only=True) as db:
        ensure_readable(db)
        versions = versions_in_db(db, locale)
        realm = realm_info(db, s.ddragon_realm)
        rows = db.execute("SELECT version, name, facts FROM catalog WHERE locale=? AND mode=? AND kind=? AND id=?",
                          [locale, mode, kind, entity_id]).fetchall()
        if not rows:
            raise EntityNotFound(f"{kind}/{entity_id}")
        present = {version: json.loads(facts) for version, _, facts in rows}
        names = {version: name for version, name, _ in rows}
        live = live_version(realm, kind, versions)
        current = current_version(versions, present, live)
        facts = present[current]
        game_patch = None
        if kind == "champions" and game_tables(db):
            game_patch, payload = spells_for(db, entity_id, current)
            facts = enrich_facts(facts, payload, game_patch)
        media = media_for(db, s, mode, kind, entity_id, present[current], current)
        path = entity_path(db, kind, entity_id, mode)
        game_modes = entity_game_modes(db, kind, entity_id, mode)
    context = dict(versions=versions, present=present, locale=locale, kind=kind, id=entity_id, mode=mode,
                   name=names[current], history=history_of(path))
    return dict(
        kind=kind, id=entity_id, name=names[current] or entity_id, locale=locale, mode=mode,
        game_mode=DATA_MODES[mode], game_modes=game_modes,
        current=dict(version=current, latest_catalog=versions[0], live_version=live,
                     realm=s.ddragon_realm if realm else None, path=path,
                     game_patch=game_patch, media=media, facts=facts),
        history=[track for build in TRACK_BUILDERS if (track := build(s, context)) is not None],
    )
