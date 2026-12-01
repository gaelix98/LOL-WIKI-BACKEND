"""Versioned Data Dragon facts shared by the CLI, wiki builder and assistant."""
import hashlib
import json
import re
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import duckdb
from bs4 import BeautifulSoup

from lolwiki import __version__, spell_text
from lolwiki.config import Settings
from lolwiki.ingestion.ddragon import recent_versions, season_versions
from lolwiki.ingestion.integrity import verify_snapshot

FILES = {"champions": "championFull", "items": "item", "runes": "runesReforged",
         "summoner-spells": "summoner"}
# Mode-specific Data Dragon files live under data/<locale>/mode/<mode>/ with the base schema
# (Riot docs, "Mode-Specific Content"). They are optional: a missing file means no data.
MODE_FILES = {"classic": {"champions": "championFull", "items": "item", "summoner-spells": "summoner"}}
DATA_MODES = {"": "Standard", "classic": "League Classic"}
# Riot: champions with mode-specific variants use a distinct key, e.g. Jade_Ahri for League Classic.
MODE_KEY_PREFIXES = {"Jade_": "classic"}
# Kind → key of the realm file's "n" map (runesReforged follows the realm "v" version;
# "n.rune" refers to the legacy rune pages).
REALM_KEYS = {"champions": "champion", "items": "item", "summoner-spells": "summoner"}
# CommunityDragon rejects requests without a User-Agent.
USER_AGENT = f"lolwiki/{__version__} (local knowledge base)"


class SnapshotMissing(LookupError):
    """An optional source is not stored locally and cannot be downloaded (offline rebuild)."""


def data_files(locale: str):
    """(mode, kind, stem, relative data path, optional) for every catalog file of a version."""
    for kind, stem in FILES.items():
        yield "", kind, stem, f"data/{locale}/{stem}.json", False
    for mode, files in MODE_FILES.items():
        for kind, stem in files.items():
            yield mode, kind, stem, f"data/{locale}/mode/{mode}/{stem}.json", True


def entity_mode(file_mode: str, key: str) -> str:
    if file_mode:
        return file_mode
    return next((mode for prefix, mode in MODE_KEY_PREFIXES.items() if key.startswith(prefix)), "")


def clean_name(name: str) -> str:
    """Display name without markup; Data Dragon sometimes appends subtitles after <br>."""
    return spell_text.clean_lines(name).split("\n", 1)[0].strip()


def _optional(facts: dict, entry: dict, fields: dict) -> None:
    """Copy optional Data Dragon fields (source name → fact name) when present."""
    for source, target in fields.items():
        if source in entry and entry[source] not in (None, "", [], {}):
            facts[target] = entry[source]


def _image(entry: dict) -> str | None:
    return (entry.get("image") or {}).get("full")


def _spell(spell: dict, resource_name: str) -> dict:
    facts = {"Name": spell["name"], "Effect": clean(spell["description"]),
             "Cooldown": spell["cooldown"], "Cost": spell["cost"]}
    _optional(facts, spell, {"id": "Spell ID", "range": "Range", "maxrank": "Max rank"})
    if spell.get("tooltip"):
        facts["Tooltip"] = spell_text.tooltip(spell, resource_name)
    if spell.get("resource"):
        facts["Resource"] = spell_text.clean_lines(spell_text.resolve(spell["resource"], spell, resource_name))
    if labels := (spell.get("leveltip") or {}).get("label"):
        facts["Level up"] = [spell_text.clean_lines(label) for label in labels]
    effect = {f"e{i}": value for i, value in enumerate(spell.get("effectBurn") or [])
              if i and value not in (None, "", "0")}
    if effect:
        facts["Effect values"] = effect
    ratios = {var["key"]: {"Link": var.get("link"), "Coeff": var.get("coeff")}
              for var in spell.get("vars") or [] if isinstance(var, dict) and var.get("key")}
    if ratios:
        facts["Ratios"] = ratios
    if image := _image(spell):
        facts["Image"] = image
    return facts


def _skins(skins: list[dict]) -> dict:
    result = {}
    for skin in skins:
        facts = {"Name": skin["name"], "Chromas": bool(skin.get("chromas"))}
        if "parentSkin" in skin:
            facts["Parent skin"] = skin["parentSkin"]
        result[str(skin["num"])] = facts
    return result


def champion_facts(entry: dict) -> dict:
    resource = entry.get("partype", "")
    passive = entry["passive"]
    facts = {"Title": entry["title"], "Tags": entry["tags"], "Stats": entry["stats"],
             "Passive": {"Name": passive["name"], "Effect": clean(passive["description"])}}
    if image := _image(passive):
        facts["Passive"]["Image"] = image
    for slot, spell in zip("QWER", entry["spells"], strict=True):
        facts[slot] = _spell(spell, resource)
    _optional(facts, entry, {"key": "Key", "partype": "Resource", "info": "Ratings"})
    if image := _image(entry):
        facts["Image"] = image
    if entry.get("skins"):
        facts["Skins"] = _skins(entry["skins"])
    _optional(facts, entry, {"allytips": "Ally tips", "enemytips": "Enemy tips"})
    if entry.get("lore"):
        facts["Lore"] = clean(entry["lore"])
    return facts


def item_facts(entry: dict) -> dict:
    facts = {"Cost": entry["gold"], "Stats": entry["stats"],
             "Effect": spell_text.clean_lines(entry["description"]), "Components": entry.get("from", []),
             "Maps": entry.get("maps", {})}
    _optional(facts, entry, {"plaintext": "Plaintext", "into": "Builds into", "tags": "Tags",
                             "depth": "Depth", "group": "Group", "consumed": "Consumed",
                             "consumeOnFull": "Consume on full", "stacks": "Stacks",
                             "inStore": "In store", "hideFromAll": "Hidden",
                             "requiredChampion": "Required champion", "requiredAlly": "Required ally",
                             "specialRecipe": "Special recipe"})
    if image := _image(entry):
        facts["Image"] = image
    return facts


def summoner_facts(entry: dict) -> dict:
    facts = {"Effect": clean(entry["description"]), "Cooldown": entry["cooldown"],
             "Modes": entry["modes"], "Summoner level": entry["summonerLevel"]}
    if entry.get("tooltip"):
        facts["Tooltip"] = spell_text.tooltip(entry)
    _optional(facts, entry, {"range": "Range", "key": "Key"})
    if image := _image(entry):
        facts["Image"] = image
    return facts


def rows(kind, document):
    if kind == "runes":
        for style in document:
            for index, slot in enumerate(style["slots"]):
                for rune in slot["runes"]:
                    facts = {"Style": style["name"], "Effect": spell_text.clean_lines(rune["longDesc"]),
                             "Slot": index}
                    if rune.get("shortDesc"):
                        facts["Summary"] = spell_text.clean_lines(rune["shortDesc"])
                    _optional(facts, rune, {"key": "Key", "icon": "Icon"})
                    yield str(rune["id"]), clean_name(rune["name"]), facts
        return
    build = {"champions": champion_facts, "items": item_facts}.get(kind, summoner_facts)
    for key, entry in document["data"].items():
        yield key, clean_name(entry.get("name") or ""), build(entry)


def clean(text: str) -> str:
    return BeautifulSoup(text, "html.parser").get_text(" ", strip=True)


def fetch(url: str) -> bytes:
    request = Request(url, headers={"User-Agent": USER_AGENT})
    with urlopen(request, timeout=60) as response:
        return response.read()


def is_absent(error: Exception) -> bool:
    """A CDN answer meaning "this file does not exist" (Data Dragon answers 403 for missing files)."""
    return isinstance(error, SnapshotMissing) or (isinstance(error, HTTPError) and error.code in (403, 404))


def sync_catalog(s: Settings, download=fetch) -> str:
    return sync_versions(s, 1, download)[0]


def sync_versions(s: Settings, limit: int, download=fetch, season: bool = False) -> list[str]:
    """Import the newest `limit` versions, or with `season` every version of the current season."""
    if not 1 <= limit <= 10:
        raise ValueError("Catalog limit must be between 1 and 10.")
    base = s.ddragon_base_url.rstrip("/")
    feed = download(base + "/api/versions.json")
    versions = season_versions(feed) if season else recent_versions(feed)[:limit]
    for version in versions:
        import_version(s, version, base, download)
    sync_realm(s, download)
    return versions


def reimport(s: Settings) -> list[str]:
    """Re-derive catalog facts of every imported version from the stored snapshots (offline)."""
    if not s.database_path.exists():
        raise ValueError("Run lolwiki sync-catalog first.")
    with duckdb.connect(str(s.database_path), read_only=True) as db:
        versions = versions_in_db(db, s.ddragon_locale)

    def offline(url):
        raise SnapshotMissing(f"Snapshot missing for {url}; run lolwiki sync-catalog.")
    for version in versions:
        import_version(s, version, s.ddragon_base_url.rstrip("/"), offline)
    return versions


def _realm_table(db) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS realms(realm VARCHAR, url VARCHAR, sha256 VARCHAR,
                payload JSON, fetched_at TIMESTAMPTZ DEFAULT current_timestamp, PRIMARY KEY(realm,sha256))""")


def sync_realm(s: Settings, download=fetch) -> dict:
    """Store the realm file naming the Data Dragon versions live on the configured region.

    Riot: Data Dragon versions are not always equivalent to the client version of a region.
    The realm file is mutable, so every distinct content is kept as its own snapshot.
    """
    realm = s.ddragon_realm
    if not re.fullmatch(r"[a-z0-9]+", realm):
        raise ValueError("Invalid Data Dragon realm.")
    url = f"{s.ddragon_base_url.rstrip('/')}/realms/{realm}.json"
    data = download(url)
    payload = json.loads(data)
    if not isinstance(payload, dict) or not isinstance(payload.get("v"), str):
        raise ValueError(f"Unexpected realm file: {url}")
    sha = hashlib.sha256(data).hexdigest()
    path = s.raw_dir / "realms" / realm / f"{sha}.json"
    if path.exists():
        verify_snapshot(path, sha)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as file:
            file.write(data)
    s.database_path.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(s.database_path)) as db:
        _realm_table(db)
        db.execute("""CREATE TABLE IF NOT EXISTS sources(url VARCHAR, version VARCHAR, sha256 VARCHAR,
                    path VARCHAR, fetched_at TIMESTAMPTZ DEFAULT current_timestamp, PRIMARY KEY(url,sha256))""")
        db.execute("INSERT INTO sources(url,version,sha256,path) VALUES (?,?,?,?) ON CONFLICT DO NOTHING",
                   [url, payload["v"], sha, str(path)])
        db.execute("""INSERT INTO realms(realm,url,sha256,payload) VALUES (?,?,?,?)
                    ON CONFLICT (realm, sha256) DO UPDATE SET fetched_at=now()""",
                   [realm, url, sha, json.dumps(payload)])
    return dict(realm=realm, url=url, sha256=sha, **payload)


def realm_info(db, realm: str) -> dict | None:
    """Latest stored realm file, or None when it was never fetched."""
    if not db.execute("SELECT 1 FROM information_schema.tables WHERE table_name='realms'").fetchone():
        return None
    row = db.execute("SELECT url, sha256, payload FROM realms WHERE realm=? ORDER BY fetched_at DESC LIMIT 1",
                     [realm]).fetchone()
    return dict(realm=realm, url=row[0], sha256=row[1], **json.loads(row[2])) if row else None


def version_key(version: str) -> tuple[int, ...]:
    return tuple(map(int, version.split(".")))


def realm_version(realm: dict | None, kind: str) -> str | None:
    """Data Dragon version the realm declares for a catalog kind."""
    if not realm:
        return None
    return (realm.get("n") or {}).get(REALM_KEYS.get(kind, ""), realm.get("v")) or realm.get("v")


def live_version(realm: dict | None, kind: str, versions: list[str]) -> str:
    """Realm version when imported, otherwise the newest imported version (`versions` newest first)."""
    wanted = realm_version(realm, kind)
    return wanted if wanted in versions else versions[0]


def current_version(versions: list[str], present, live: str) -> str:
    """Newest version not newer than `live` containing the entity, else its newest version."""
    for version in versions:
        if version in present and version_key(version) <= version_key(live):
            return version
    return next(v for v in versions if v in present)


CATALOG_DDL = """CREATE TABLE IF NOT EXISTS catalog(version VARCHAR, locale VARCHAR, mode VARCHAR, kind VARCHAR,
    id VARCHAR, name VARCHAR, facts JSON, url VARCHAR, sha256 VARCHAR,
    PRIMARY KEY(version,locale,mode,kind,id))"""


def ensure_schema(db) -> None:
    """Create the catalog tables; adds the `mode` key to catalogs created before it existed."""
    db.execute("""CREATE TABLE IF NOT EXISTS sources(url VARCHAR, version VARCHAR, sha256 VARCHAR,
                path VARCHAR, fetched_at TIMESTAMPTZ DEFAULT current_timestamp, PRIMARY KEY(url,sha256))""")
    columns = [r[0] for r in db.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name='catalog'").fetchall()]
    if columns and "mode" not in columns:
        db.execute("ALTER TABLE catalog RENAME TO catalog_without_mode")
        db.execute(CATALOG_DDL)
        db.execute("""INSERT INTO catalog SELECT version, locale, '', kind, id, name, facts, url, sha256
                    FROM catalog_without_mode""")
        db.execute("DROP TABLE catalog_without_mode")
    db.execute(CATALOG_DDL)
    db.execute("""CREATE TABLE IF NOT EXISTS catalog_imports(version VARCHAR, locale VARCHAR,
                imported_at TIMESTAMPTZ DEFAULT current_timestamp, PRIMARY KEY(version,locale))""")
    # Optional files the CDN does not have, so later syncs do not ask again.
    db.execute("CREATE TABLE IF NOT EXISTS absent_sources(url VARCHAR PRIMARY KEY)")


def import_version(s: Settings, version: str, base: str, download) -> None:
    locale = s.ddragon_locale
    if not re.fullmatch(r"\d+(?:\.\d+)+", version) or not re.fullmatch(r"[a-z]{2}_[A-Z]{2}", locale):
        raise ValueError("Invalid catalog version or locale.")
    s.database_path.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(s.database_path)) as db:
        ensure_schema(db)
        db.execute("BEGIN")
        for file_mode, kind, stem, relative, optional in data_files(locale):
            path = s.raw_dir / "ddragon" / version / Path(*relative.split("/")[1:])
            url = f"{base}/cdn/{version}/{relative}"
            known = db.execute("SELECT sha256 FROM sources WHERE url=?", [url]).fetchone()
            if known and path.exists():
                verify_snapshot(path, known[0])
                data = path.read_bytes()
            elif optional and db.execute("SELECT 1 FROM absent_sources WHERE url=?", [url]).fetchone():
                continue
            else:
                try:
                    data = download(url)
                except Exception as error:
                    if not (optional and is_absent(error)):
                        raise
                    if not isinstance(error, SnapshotMissing):
                        db.execute("INSERT INTO absent_sources VALUES (?) ON CONFLICT DO NOTHING", [url])
                    continue
            sha = hashlib.sha256(data).hexdigest()
            if known and known[0] != sha:
                raise ValueError(f"Changed immutable source: {url}")
            document = json.loads(data)
            entries = [(version, locale, entity_mode(file_mode, key), kind, key, name, json.dumps(facts), url, sha)
                       for key, name, facts in rows(kind, document)]
            if not entries or any(not re.fullmatch(r"[a-zA-Z0-9_-]+", e[4]) for e in entries):
                raise ValueError(f"Invalid entity list in {url}")
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as file:
                    file.write(data)
            else:
                verify_snapshot(path, sha)
            db.execute("INSERT INTO sources(url,version,sha256,path) VALUES (?,?,?,?) ON CONFLICT DO NOTHING",
                       [url, version, sha, str(path)])
            # A file fully defines its rows: re-derivation may move an entity to another mode.
            db.execute("DELETE FROM catalog WHERE version=? AND locale=? AND url=?", [version, locale, url])
            db.executemany("INSERT OR REPLACE INTO catalog VALUES (?,?,?,?,?,?,?,?,?)", entries)
        db.execute("INSERT INTO catalog_imports(version,locale) VALUES (?,?) ON CONFLICT DO NOTHING",
                   [version, locale])
        db.execute("COMMIT")


def page_path(kind, key, mode=""):
    """Canonical entity page (current live data); history lives in a sub-page.

    Mode-specific data (e.g. League Classic items reusing base IDs) gets its own folder.
    """
    return f"facts/{mode + '/' if mode else ''}{kind}/{key}.md"


def history_path(kind, key, mode=""):
    return page_path(kind, key, mode)[:-3] + "/patch-history.md"


def versions_in_db(db, locale):
    rows = db.execute("SELECT version FROM catalog_imports WHERE locale=?", [locale]).fetchall()
    return sorted((r[0] for r in rows), key=version_key, reverse=True)


def build_facts(s: Settings) -> int:
    from lolwiki.wiki_pages import build
    return build(s)


def write_if_changed(path: Path, text: str):
    data = text.encode()
    if not path.exists() or path.read_bytes() != data:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def lookup(s: Settings, name: str) -> list[dict]:
    if not s.database_path.exists():
        return []
    from lolwiki.game_data import enrich_facts, game_tables, spells_for
    from lolwiki.modes import GAME_MODES
    from lolwiki.wiki_paths import entity_game_modes, entity_path
    MODE_NAMES = {mode.id: mode.name for mode in GAME_MODES}
    with duckdb.connect(str(s.database_path), read_only=True) as db:
        if not db.execute("SELECT 1 FROM information_schema.tables WHERE table_name='catalog'").fetchone():
            return []
        ensure_readable(db)
        versions = versions_in_db(db, s.ddragon_locale)
        realm = realm_info(db, s.ddragon_realm)
        found = db.execute("""SELECT mode,kind,id,version,name,facts FROM catalog WHERE locale=?
            AND (mode,kind,id) IN (SELECT mode,kind,id FROM catalog WHERE locale=?
                                   AND (lower(name)=lower(?) OR lower(id)=lower(?)))""",
                           [s.ddragon_locale, s.ddragon_locale, name, name]).fetchall()
        entities: dict[tuple, dict] = {}
        for mode, kind, key, version, entity_name, facts in found:
            entities.setdefault((mode, kind, key), {})[version] = (entity_name, facts)
        records = []
        for (mode, kind, key), present in sorted(entities.items())[:8]:
            live = live_version(realm, kind, versions)
            version = current_version(versions, present, live)
            entity_name, facts = present[version]
            facts = json.loads(facts)
            game = None
            if kind == "champions" and game_tables(db):
                game, spells = spells_for(db, key, version)
                facts = enrich_facts(facts, spells)
            records.append(dict(source_type="ddragon_catalog", name=entity_name, ddragon_version=version,
                                version=version, game_mode=DATA_MODES[mode],
                                listed_in=[MODE_NAMES.get(m, m) for m in entity_game_modes(db, kind, key, mode)],
                                live_on=f"{s.ddragon_realm}:{live}" if realm else None,
                                ability_values=f"CommunityDragon {game}" if game else None,
                                facts=facts, path=entity_path(db, kind, key, mode)))
    return records


def ensure_readable(db) -> None:
    """Fail clearly when a read-only connection meets a catalog created before the `mode` column."""
    if not db.execute("""SELECT 1 FROM information_schema.columns
                         WHERE table_name='catalog' AND column_name='mode'""").fetchone():
        raise ValueError("The catalog predates game modes: run lolwiki rebuild-catalog.")


def live_ids(s: Settings, kind: str, mode: str = "") -> list[str]:
    """IDs of a kind in its live Data Dragon version (see `live_version`)."""
    if not s.database_path.exists():
        return []
    with duckdb.connect(str(s.database_path), read_only=True) as db:
        if not db.execute("SELECT 1 FROM information_schema.tables WHERE table_name='catalog_imports'").fetchone():
            return []
        ensure_readable(db)
        versions = versions_in_db(db, s.ddragon_locale)
        if not versions:
            return []
        live = live_version(realm_info(db, s.ddragon_realm), kind, versions)
        return [row[0] for row in db.execute(
            "SELECT id FROM catalog WHERE version=? AND locale=? AND kind=? AND mode=? ORDER BY id",
            [live, s.ddragon_locale, kind, mode]).fetchall()]


def status(s: Settings) -> dict:
    result = {"version": None, "counts": {}, "patch_pages": len(list(
        (s.wiki_dir / "knowledge" / "patches").glob("*.md")))}
    if s.database_path.exists():
        with duckdb.connect(str(s.database_path), read_only=True) as db:
            if db.execute("SELECT 1 FROM information_schema.tables WHERE table_name='catalog_imports'").fetchone():
                ensure_readable(db)
                versions = versions_in_db(db, s.ddragon_locale)
                if versions:
                    realm = realm_info(db, s.ddragon_realm)
                    live = live_version(realm, "champions", versions)
                    counts = db.execute("""SELECT mode,kind,count(*) FROM catalog WHERE version=? AND locale=?
                                        GROUP BY mode,kind ORDER BY mode,kind""", [live, s.ddragon_locale]).fetchall()
                    result.update(versions=versions, version=live, latest=versions[0],
                                  counts={kind: n for mode, kind, n in counts if not mode},
                                  mode_counts={mode: {kind: n for m, kind, n in counts if m == mode}
                                               for mode in DATA_MODES if mode})
                    if realm:
                        result["realm"] = dict(name=realm["realm"], version=realm["v"], data=realm.get("n", {}),
                                               imported=realm["v"] in versions)
                    from lolwiki.game_data import game_status
                    result["game_data"] = game_status(db)
    return result
