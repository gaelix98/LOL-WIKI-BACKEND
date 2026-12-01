"""Game modes and which catalog entities belong to each (navigation tree Mode → kind → entities).

Membership comes from the data: items by the Data Dragon `maps` flags of their map, summoner spells
by their `modes` codes, champions by data mode (League Classic uses its own `Jade_*` variants).
Runes are listed where Data Dragon's rune paths apply (Summoner's Rift and ARAM); Data Dragon
publishes no runes for Arena or League Classic.
"""

from dataclasses import dataclass

KIND_ORDER = ("champions", "items", "runes", "summoner-spells")


@dataclass(frozen=True)
class GameMode:
    id: str
    name: str
    map_id: str  # Data Dragon item `maps` key (map IDs as in CommunityDragon v1/maps.json)
    data_mode: str  # "" = base data files, "classic" = data/<locale>/mode/classic/
    spell_mode: str  # summoner spell `modes` code
    runes: bool


GAME_MODES = (
    GameMode("summoners-rift", "Summoner's Rift", "11", "", "CLASSIC", True),
    GameMode("aram", "ARAM (Howling Abyss)", "12", "", "ARAM", True),
    GameMode("arena", "Arena", "30", "", "CHERRY", False),
    GameMode("league-classic", "League Classic (Classic Rift)", "453", "classic", "JADE", False),
)
UNASSIGNED = "other"


def _map_count(entity: dict) -> int:
    return sum(1 for available in (entity["facts"].get("Maps") or {}).values() if available)


def _specificity(entity: dict, mode: "GameMode") -> tuple[bool, int]:
    """Lower is more specific: the mode's own data files, then the fewest maps (or spell modes)."""
    breadth = _map_count(entity) if entity["kind"] == "items" else len(entity["facts"].get("Modes") or [])
    return entity["mode"] != mode.data_mode, breadth


def members(mode: GameMode, entities: list[dict]) -> dict[str, list[dict]]:
    """Entities of a game mode by kind.

    Riot ships mode-specific variants of the same item (e.g. ARAM `771018` and League Classic `1018`
    next to the generic `1018`). Within a mode, among entries sharing a name only the most specific
    ones are listed: the mode's own data files first, then the variant available on the fewest maps.
    Equally specific entries with the same name are distinct objects and are all kept.
    """
    groups: dict[str, dict[str, dict]] = {kind: {} for kind in KIND_ORDER}
    for entity in sorted(entities, key=lambda e: e["mode"] != mode.data_mode):
        kind, facts = entity["kind"], entity["facts"]
        if kind == "champions":
            ok = entity["mode"] == mode.data_mode
        elif kind == "items":
            ok = bool((facts.get("Maps") or {}).get(mode.map_id)) and entity["mode"] in ("", mode.data_mode)
        elif kind == "runes":
            ok = mode.runes and entity["mode"] == ""
        else:
            ok = mode.spell_mode in (facts.get("Modes") or []) and entity["mode"] in ("", mode.data_mode)
        if ok:
            groups[kind].setdefault(entity["id"], entity)
    result = {}
    for kind, group in groups.items():
        if kind not in ("items", "summoner-spells"):
            result[kind] = list(group.values())
            continue
        by_name: dict[str, list[dict]] = {}
        for entity in group.values():
            by_name.setdefault(entity.get("name") or f"#{entity['id']}", []).append(entity)
        kept = []
        for same in by_name.values():
            best = min(_specificity(e, mode) for e in same)
            kept += [e for e in same if _specificity(e, mode) == best]
        result[kind] = kept
    return result


def unassigned_items(entities: list[dict]) -> list[dict]:
    """Items no mode lists: no map flag set, or superseded everywhere by a more specific variant."""
    covered = {(e["mode"], e["id"]) for mode in GAME_MODES for e in members(mode, entities)["items"]}
    return [e for e in entities if e["kind"] == "items" and (e["mode"], e["id"]) not in covered]


def display_name(entity: dict) -> str:
    return entity.get("name") or f"#{entity['id']}"


def modes_of(entities: list[dict]) -> dict[tuple[str, str, str], list[str]]:
    """(data mode, kind, id) → ids of the game modes listing the entity."""
    result: dict[tuple[str, str, str], list[str]] = {}
    for mode in GAME_MODES:
        for group in members(mode, entities).values():
            for e in group:
                result.setdefault((e["mode"], e["kind"], e["id"]), []).append(mode.id)
    return result


def tree(entities: list[dict]) -> list[dict]:
    """[{id, name, map_id, groups: {kind: [{id, name, mode, path}]}}] plus an "other" item group.

    Entities may carry their wiki `path`; otherwise the ID-based path is used.
    """
    from lolwiki.catalog import page_path

    def ref(entity):
        return dict(id=entity["id"], name=display_name(entity), mode=entity["mode"],
                    path=entity.get("path") or page_path(entity["kind"], entity["id"], entity["mode"]))

    def ordered(group):
        return sorted((ref(e) for e in group), key=lambda r: (r["name"].casefold(), r["id"]))
    result = [dict(id=mode.id, name=mode.name, map_id=mode.map_id,
                   groups={kind: ordered(group) for kind, group in members(mode, entities).items()})
              for mode in GAME_MODES]
    other = unassigned_items(entities)
    if other:
        result.append(dict(id=UNASSIGNED, name="Other items (no game mode)", map_id="",
                           groups={"items": ordered(other)}))
    return result


def mode_tree(s) -> list[dict]:
    """The tree saved by the last wiki build (same paths as the pages), else computed live."""
    import json

    import duckdb

    from lolwiki.catalog import ensure_readable
    from lolwiki.game_data import current_entities
    if not s.database_path.exists():
        raise ValueError("Run lolwiki sync-catalog first.")
    with duckdb.connect(str(s.database_path), read_only=True) as db:
        ensure_readable(db)
        if db.execute("SELECT 1 FROM information_schema.tables WHERE table_name='wiki_index'").fetchone():
            row = db.execute("SELECT payload FROM wiki_index WHERE key='modes'").fetchone()
            if row:
                return json.loads(row[0])
        return tree(current_entities(db, s))
