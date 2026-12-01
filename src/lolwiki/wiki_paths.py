"""Readable wiki paths for catalog entities.

Champions keep their Data Dragon ID (already a name, e.g. ``Udyr``). Items, runes and summoner
spells, whose IDs are numbers or codes, use the slug of their name:
``facts/items/cloak-of-agility.md``. When several entries of the same folder share a name, the
broadest one (listed in most game modes) keeps the plain slug, a variant listed in a single game
mode gets that mode as suffix (``cloak-of-agility-aram``) and any remaining clash gets its ID.

The build stores the result in DuckDB (``wiki_entities``) so the API, the assistant and the
frontend resolve the same paths; without it, ID-based paths are used.
"""

import json
import re
import unicodedata

from lolwiki.catalog import page_path

SLUGGED_KINDS = ("items", "runes", "summoner-spells")


def slugify(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", ascii_text.lower().replace("'", "")).strip("-")


def _id_sort(entity_id: str) -> tuple:
    return (0, int(entity_id), "") if entity_id.isdigit() else (1, 0, entity_id)


def assign_paths(entities: list[dict], game_modes: dict[tuple[str, str, str], list[str]]) -> dict:
    """(data mode, kind, id) → wiki path. `entities` need mode, kind, id and name."""
    paths: dict[tuple[str, str, str], str] = {}
    folders: dict[tuple[str, str, str], list[dict]] = {}
    for e in entities:
        key = (e["mode"], e["kind"], e["id"])
        if e["kind"] not in SLUGGED_KINDS:
            paths[key] = page_path(e["kind"], e["id"], e["mode"])
            continue
        slug = slugify(e.get("name") or "") or slugify(e["id"]) or e["id"]
        folders.setdefault((e["mode"], e["kind"], slug), []).append(e)

    for (mode, kind, slug), group in folders.items():
        group.sort(key=lambda e: (-len(game_modes.get((e["mode"], e["kind"], e["id"]), [])), _id_sort(e["id"])))
        used: set[str] = set()
        for index, e in enumerate(group):
            listed = game_modes.get((e["mode"], e["kind"], e["id"]), [])
            if index == 0:
                name = slug
            elif len(listed) == 1 and f"{slug}-{listed[0]}" not in used:
                name = f"{slug}-{listed[0]}"
            else:
                name = f"{slug}-{slugify(e['id']) or e['id']}"
            used.add(name)
            paths[(e["mode"], e["kind"], e["id"])] = page_path(kind, name, mode)
    return paths


def store(db, entities: list[dict], paths: dict, game_modes: dict, tree: list[dict]) -> None:
    """Persist paths, game modes and the navigation tree of the last build."""
    db.execute("""CREATE OR REPLACE TABLE wiki_entities(mode VARCHAR, kind VARCHAR, id VARCHAR, name VARCHAR,
                  path VARCHAR, game_modes JSON, PRIMARY KEY(mode, kind, id))""")
    db.executemany("INSERT INTO wiki_entities VALUES (?,?,?,?,?,?)",
                   [(e["mode"], e["kind"], e["id"], e.get("name") or "", paths[(e["mode"], e["kind"], e["id"])],
                     json.dumps(game_modes.get((e["mode"], e["kind"], e["id"]), []))) for e in entities])
    db.execute("CREATE OR REPLACE TABLE wiki_index(key VARCHAR PRIMARY KEY, payload JSON)")
    db.execute("INSERT INTO wiki_index VALUES ('modes', ?)", [json.dumps(tree)])


def _table(db) -> bool:
    return bool(db.execute("SELECT 1 FROM information_schema.tables WHERE table_name='wiki_entities'").fetchone())


def entity_path(db, kind: str, entity_id: str, mode: str = "") -> str:
    if _table(db):
        row = db.execute("SELECT path FROM wiki_entities WHERE mode=? AND kind=? AND id=?",
                         [mode, kind, entity_id]).fetchone()
        if row:
            return row[0]
    return page_path(kind, entity_id, mode)


def entity_game_modes(db, kind: str, entity_id: str, mode: str = "") -> list[str]:
    if _table(db):
        row = db.execute("SELECT game_modes FROM wiki_entities WHERE mode=? AND kind=? AND id=?",
                         [mode, kind, entity_id]).fetchone()
        if row:
            return json.loads(row[0])
    return []


def history_of(path: str) -> str:
    return path[:-3] + "/patch-history.md"
