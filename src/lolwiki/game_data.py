"""Game data from CommunityDragon: ability values and client art, per game patch.

CommunityDragon (raw.communitydragon.org) publishes files extracted from the game client for each
patch (`<major>.<minor>`, the prefix of the Data Dragon version, e.g. 16.23 for 16.23.1). It is a
community project, not an official Riot API; files are stored as immutable snapshots like Data Dragon.

Used files per patch:
- `game/data/characters/<id>/<id>.bin.json` — spell DataValues and SpellCalculations, which fill the
  tooltip placeholders Data Dragon leaves empty (see `game_formulas`).
- `plugins/rcp-be-lol-game-data/global/default/v1/champions/<key>.json` — client art: icon, every skin's
  splash/loading art (League Classic variants included).
- `plugins/rcp-be-lol-game-data/global/default/v1/items.json` — client item icons (fallback when Data
  Dragon has none).
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
from pathlib import Path

import duckdb

from lolwiki.catalog import (current_version, ensure_schema, fetch, history_path, is_absent, live_version,
                             realm_info, version_key, versions_in_db)
from lolwiki.config import Settings
from lolwiki.game_formulas import Spell, resolve_tooltip
from lolwiki.ingestion.integrity import verify_snapshot

PLUGIN = "plugins/rcp-be-lol-game-data/global/default/"
ASSET_PREFIX = "/lol-game-data/assets/"
SLOTS = "QWER"


def patch_of(version: str) -> str:
    """Game patch folder of a Data Dragon version: 16.23.1 → 16.23."""
    return ".".join(version.split(".")[:2])


def asset_url(base: str, patch: str, path: str | None) -> str | None:
    """Client asset path (`/lol-game-data/assets/...`) → CommunityDragon URL (paths are lowercase)."""
    if not path or ASSET_PREFIX not in path:
        return None
    return f"{base}/{patch}/{PLUGIN}{path.split(ASSET_PREFIX, 1)[1].lower()}"


# --- schema -------------------------------------------------------------------------------------

def ensure_game_schema(db) -> None:
    ensure_schema(db)
    db.execute("""CREATE TABLE IF NOT EXISTS game_imports(patch VARCHAR PRIMARY KEY, content_version VARCHAR,
                ddragon_version VARCHAR, imported_at TIMESTAMPTZ DEFAULT current_timestamp)""")
    db.execute("""CREATE TABLE IF NOT EXISTS game_spells(patch VARCHAR, champion VARCHAR, payload JSON,
                url VARCHAR, sha256 VARCHAR, PRIMARY KEY(patch, champion))""")
    db.execute("""CREATE TABLE IF NOT EXISTS game_art(patch VARCHAR, kind VARCHAR, id VARCHAR, payload JSON,
                url VARCHAR, sha256 VARCHAR, PRIMARY KEY(patch, kind, id))""")


def game_tables(db) -> bool:
    return bool(db.execute("SELECT 1 FROM information_schema.tables WHERE table_name='game_spells'").fetchone())


def game_status(db) -> dict:
    if not game_tables(db):
        return {"patches": []}
    rows = db.execute("""SELECT g.patch, g.content_version, count(s.champion) FROM game_imports g
                         LEFT JOIN game_spells s USING (patch) GROUP BY ALL ORDER BY g.patch""").fetchall()
    return {"patches": [dict(patch=p, content_version=c, champions=n) for p, c, n in
                        sorted(rows, key=lambda r: version_key(r[0]), reverse=True)]}


# --- extraction ---------------------------------------------------------------------------------

def extract_spells(document: dict) -> dict:
    """{lowercase script name: spell values} for every spell object carrying values or calculations."""
    spells = {}
    for entry in document.values():
        if not isinstance(entry, dict) or entry.get("__type") != "SpellObject":
            continue
        spell = entry.get("mSpell") or {}
        values = {item.get("name", ""): item.get("values") for item in spell.get("DataValues") or []
                  if isinstance(item, dict) and isinstance(item.get("values"), list)}
        # Spell fields that tooltips also name directly.
        for field, name in (("mAmmoRechargeTime", "AmmoRechargeTime"), ("mMaxAmmo", "MaxAmmo")):
            if isinstance(spell.get(field), list) and name not in values:
                values[name] = spell[field]
        calculations = spell.get("mSpellCalculations") or {}
        if not values and not calculations:
            continue
        effects = [item.get("value") for item in spell.get("mEffectAmount") or [] if isinstance(item, dict)]
        spells[str(entry.get("mScriptName", "")).lower()] = dict(
            script=entry.get("mScriptName"), data_values=values, calculations=calculations,
            effects=[None, *effects] if effects else [])
    return spells


def champion_art(document: dict) -> dict:
    """Client art of one champion file (`v1/champions/<key>.json`): asset paths, not URLs."""
    key = int(document["id"])
    skins = {}
    for skin in document.get("skins") or []:
        skins[str(int(skin["id"]) - key * 1000)] = dict(
            name=skin.get("name"), base=bool(skin.get("isBase")), splash=skin.get("uncenteredSplashPath"),
            centered=skin.get("splashPath"), loading=skin.get("loadScreenPath"), tile=skin.get("tilePath"))
    abilities = {spell.get("spellKey", "").upper(): spell.get("abilityIconPath")
                 for spell in document.get("spells") or [] if spell.get("spellKey")}
    if (document.get("passive") or {}).get("abilityIconPath"):
        abilities["P"] = document["passive"]["abilityIconPath"]
    return dict(key=key, alias=document.get("alias"), name=document.get("name"),
                icon=document.get("squarePortraitPath"), skins=skins, abilities=abilities)


# --- ingestion ----------------------------------------------------------------------------------

def _snapshot(s: Settings, db, patch: str, relative: str, download) -> tuple[bytes, str, str] | None:
    """(bytes, url, sha256) of a CommunityDragon file, reusing the stored snapshot when known."""
    base = s.cdragon_base_url.rstrip("/")
    url = f"{base}/{patch}/{relative}"
    path = s.raw_dir / "cdragon" / patch / Path(*relative.split("/"))
    known = db.execute("SELECT sha256 FROM sources WHERE url=?", [url]).fetchone()
    if known and path.exists():
        verify_snapshot(path, known[0])
        return path.read_bytes(), url, known[0]
    if db.execute("SELECT 1 FROM absent_sources WHERE url=?", [url]).fetchone():
        return None
    try:
        data = download(url)
    except Exception as error:
        if is_absent(error):
            db.execute("INSERT INTO absent_sources VALUES (?) ON CONFLICT DO NOTHING", [url])
            return None
        raise
    sha = hashlib.sha256(data).hexdigest()
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as file:
            file.write(data)
    else:
        verify_snapshot(path, sha)
    db.execute("INSERT INTO sources(url,version,sha256,path) VALUES (?,?,?,?) ON CONFLICT DO NOTHING",
               [url, patch, sha, str(path)])
    return data, url, sha


def _prefetch(s: Settings, patch: str, relatives: list[str], download, workers: int) -> dict:
    """Download missing files in parallel; DuckDB writes stay on the calling thread."""
    base = s.cdragon_base_url.rstrip("/")
    pending = [r for r in relatives if not (s.raw_dir / "cdragon" / patch / Path(*r.split("/"))).exists()]

    def get(relative):
        try:
            return relative, download(f"{base}/{patch}/{relative}")
        except Exception as error:  # absent files are recorded by _snapshot
            return relative, error
    with concurrent.futures.ThreadPoolExecutor(max(1, workers)) as pool:
        return dict(pool.map(get, pending))


def sync_game_data(s: Settings, limit: int = 1, download=fetch, workers: int = 8) -> list[str]:
    """Import CommunityDragon data for the patches of the newest `limit` live-or-older catalog versions."""
    if not 1 <= limit <= 10:
        raise ValueError("Game data limit must be between 1 and 10.")
    if not s.database_path.exists():
        raise ValueError("Run lolwiki sync-catalog first.")
    with duckdb.connect(str(s.database_path)) as db:
        ensure_game_schema(db)
        versions = versions_in_db(db, s.ddragon_locale)
        if not versions:
            raise ValueError("Run lolwiki sync-catalog first.")
        live = live_version(realm_info(db, s.ddragon_realm), "champions", versions)
        candidates = [v for v in versions if version_key(v) <= version_key(live)]
        by_patch: dict[str, str] = {}
        for version in candidates:
            by_patch.setdefault(patch_of(version), version)
        imported = []
        for patch, version in list(by_patch.items())[:limit]:
            champions = db.execute("""SELECT id, json_extract_string(facts, '$.Key') FROM catalog
                                      WHERE version=? AND locale=? AND kind='champions' ORDER BY id""",
                                   [version, s.ddragon_locale]).fetchall()
            files = {cid: (f"game/data/characters/{cid.lower()}/{cid.lower()}.bin.json",
                           f"{PLUGIN}v1/champions/{key}.json" if key else None) for cid, key in champions}
            wanted = ["content-metadata.json", f"{PLUGIN}v1/items.json",
                      *(path for pair in files.values() for path in pair if path)]
            fetched = _prefetch(s, patch, wanted, download, workers)

            def cached(url):
                result = fetched.get(url.split(f"/{patch}/", 1)[1])
                if isinstance(result, Exception):
                    raise result
                return result if result is not None else download(url)

            db.execute("BEGIN")
            meta = _snapshot(s, db, patch, "content-metadata.json", cached)
            content = json.loads(meta[0]).get("version") if meta else None
            for cid, (bin_path, art_path) in files.items():
                got = _snapshot(s, db, patch, bin_path, cached)
                if got:
                    data, url, sha = got
                    payload = dict(spells=extract_spells(json.loads(data)))
                    db.execute("INSERT OR REPLACE INTO game_spells VALUES (?,?,?,?,?)",
                               [patch, cid, json.dumps(payload), url, sha])
                if art_path and (got := _snapshot(s, db, patch, art_path, cached)):
                    data, url, sha = got
                    db.execute("INSERT OR REPLACE INTO game_art VALUES (?,?,?,?,?,?)",
                               [patch, "champions", cid, json.dumps(champion_art(json.loads(data))), url, sha])
            if got := _snapshot(s, db, patch, f"{PLUGIN}v1/items.json", cached):
                data, url, sha = got
                rows = [(patch, "items", str(item["id"]), json.dumps(dict(icon=item.get("iconPath"))), url, sha)
                        for item in json.loads(data) if item.get("iconPath")]
                db.executemany("INSERT OR REPLACE INTO game_art VALUES (?,?,?,?,?,?)", rows)
            db.execute("INSERT OR REPLACE INTO game_imports(patch, content_version, ddragon_version) VALUES (?,?,?)",
                       [patch, content, version])
            db.execute("COMMIT")
            imported.append(patch)
    return imported


# --- reading ------------------------------------------------------------------------------------

def game_patches(db) -> list[str]:
    if not game_tables(db):
        return []
    return sorted((r[0] for r in db.execute("SELECT patch FROM game_imports").fetchall()),
                  key=version_key, reverse=True)


def spells_for(db, champion: str, version: str) -> tuple[str | None, dict | None]:
    """(patch, spell payload) of a champion for the game patch of a Data Dragon version."""
    patch = patch_of(version)
    row = db.execute("SELECT payload FROM game_spells WHERE patch=? AND champion=?", [patch, champion]).fetchone()
    return (patch, json.loads(row[0])) if row else (None, None)


def build_spells(payload: dict) -> dict[str, Spell]:
    spells: dict[str, Spell] = {}
    for script, data in (payload or {}).get("spells", {}).items():
        spells[script] = Spell(data["data_values"], data["calculations"], data.get("effects"), siblings=spells)
    return spells


def enrich_facts(facts: dict, payload: dict | None, patch: str | None = None) -> dict:
    """Facts with tooltip placeholders filled from game data; `Values` lists what was filled.

    Placeholders without game data stay as `{{ name }}` and are listed under `Unresolved`.
    """
    if not payload:
        return facts
    spells = build_spells(payload)
    resource = facts.get("Resource") if facts.get("Resource") not in (None, "None") else ""
    enriched = dict(facts)
    for slot in SLOTS:
        ability = facts.get(slot)
        if not isinstance(ability, dict) or not ability.get("Tooltip"):
            continue
        spell = spells.get(str(ability.get("Spell ID", "")).lower())
        if spell is None:
            continue
        text, values, missing = resolve_tooltip(ability["Tooltip"], spell, int(ability.get("Max rank") or 5),
                                                resource or "")
        updated = dict(ability, Tooltip=text, Values=values)
        if missing:
            updated["Unresolved"] = missing
        enriched[slot] = updated
    if patch:
        enriched["Ability values"] = f"CommunityDragon {patch}"
    return enriched


def media_for(db, s: Settings, mode: str, kind: str, entity_id: str, facts: dict, version: str) -> dict:
    """Image URLs of an entity: client art (CommunityDragon) when imported, Data Dragon otherwise."""
    dd = s.ddragon_base_url.rstrip("/")
    img = f"{dd}/cdn/{version}/img" + (f"/mode/{mode}" if mode else "")
    image = facts.get("Image")
    media: dict = {"source": "ddragon"}
    if kind == "champions":
        media.update(icon=f"{img}/champion/{image}" if image else None,
                     splash=f"{dd}/cdn/img/champion/splash/{entity_id}_0.jpg",
                     abilities={slot: f"{img}/spell/{facts[slot]['Image']}" for slot in SLOTS
                                if isinstance(facts.get(slot), dict) and facts[slot].get("Image")})
        if (facts.get("Passive") or {}).get("Image"):
            media["abilities"]["P"] = f"{img}/passive/{facts['Passive']['Image']}"
    elif kind == "items":
        media["icon"] = f"{img}/item/{image}" if image else None
    elif kind == "summoner-spells":
        media["icon"] = f"{img}/spell/{image}" if image else None
    elif kind == "runes" and facts.get("Icon"):
        media["icon"] = f"{dd}/cdn/img/{facts['Icon']}"
    if not game_tables(db):
        return media
    patch = patch_of(version)
    base = s.cdragon_base_url.rstrip("/")
    row = db.execute("SELECT payload FROM game_art WHERE patch=? AND kind=? AND id=?",
                     [patch, kind, entity_id]).fetchone()
    if kind == "items" and row and not mode:
        media["fallback_icon"] = asset_url(base, patch, json.loads(row[0]).get("icon"))
    if kind != "champions" or not row:
        return media
    art = json.loads(row[0])
    skins = {num: {k: asset_url(base, patch, skin.get(k)) for k in ("splash", "loading", "tile")}
             | {"name": skin.get("name")} for num, skin in art.get("skins", {}).items()}
    # League Classic variants of reworked champions carry their original look as the
    # "Classic <name>" skin; the base skin of those variants shows the current art.
    hero = next((num for num, skin in art.get("skins", {}).items()
                 if mode and skin.get("name") == f"Classic {art.get('name')}"), None)
    hero = hero or next((num for num, skin in art.get("skins", {}).items() if skin.get("base")), "0")
    media.update(source="communitydragon", patch=patch, icon=asset_url(base, patch, art.get("icon")) or media["icon"],
                 splash=(skins.get(hero) or {}).get("splash") or media["splash"], splash_skin=hero, skins=skins)
    return media


def game_snapshots(db, champion: str, versions: list[str], present: dict) -> list[tuple[str, dict]]:
    """[(patch, {"Q / placeholder": value})] oldest first, for patches with game data and catalog facts."""
    snapshots = []
    for patch in sorted(game_patches(db), key=version_key):
        version = next((v for v in versions if patch_of(v) == patch and v in present), None)
        if version is None:
            continue
        _, payload = spells_for(db, champion, version)
        if payload is None:
            continue
        enriched = enrich_facts(present[version], payload)
        snapshots.append((patch, {f"{slot} / {name}": value for slot in SLOTS
                                  for name, value in (enriched.get(slot) or {}).get("Values", {}).items()}))
    return snapshots


def snapshots_track(snapshots: list[tuple[str, dict]], path: str) -> dict:
    from lolwiki.entities import _entry, diff
    entries, previous = [], None
    for patch, values in snapshots:
        if previous is not None and (changes := diff(previous, values)):
            entries.append(_entry(patch, "changed", path, changes=changes))
        previous = values
    return dict(source="game_data", coverage=[p for p, _ in snapshots], entries=entries[::-1])


def game_track(s: Settings, ctx: dict) -> dict:
    """History of ability values between imported game patches (champions only)."""
    if ctx["kind"] != "champions" or not s.database_path.exists():
        return dict(source="game_data", coverage=[], entries=[])
    with duckdb.connect(str(s.database_path), read_only=True) as db:
        snapshots = game_snapshots(db, ctx["id"], ctx["versions"], ctx["present"]) if game_tables(db) else []
    return snapshots_track(snapshots, ctx.get("history") or history_path(ctx["kind"], ctx["id"], ctx.get("mode", "")))


def current_entities(db, s: Settings) -> list[dict]:
    """Every catalog entity at its current version (live, or newest older version containing it)."""
    versions = versions_in_db(db, s.ddragon_locale)
    if not versions:
        return []
    realm = realm_info(db, s.ddragon_realm)
    rows = db.execute("SELECT mode, kind, id, version, name, facts FROM catalog WHERE locale=?",
                      [s.ddragon_locale]).fetchall()
    grouped: dict[tuple, dict] = {}
    for mode, kind, key, version, name, facts in rows:
        grouped.setdefault((mode, kind, key), {})[version] = (name, facts)
    result = []
    for (mode, kind, key), present in grouped.items():
        live = live_version(realm, kind, versions)
        version = current_version(versions, present, live)
        name, facts = present[version]
        result.append(dict(mode=mode, kind=kind, id=key, name=name, version=version, live=live,
                           facts=json.loads(facts)))
    return result
