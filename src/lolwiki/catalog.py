"""Versioned Data Dragon facts shared by the CLI, wiki builder and assistant."""
import hashlib
import json
import re
from pathlib import Path
from urllib.request import urlopen

import duckdb
from bs4 import BeautifulSoup

from lolwiki.config import Settings
from lolwiki.ingestion.ddragon import recent_versions
from lolwiki.ingestion.integrity import verify_snapshot

FILES = {"champions": "championFull", "items": "item", "runes": "runesReforged",
         "summoner-spells": "summoner"}


def rows(kind, document):
    if kind == "runes":
        for style in document:
            for slot in style["slots"]:
                for rune in slot["runes"]:
                    yield str(rune["id"]), rune["name"], {
                        "Style": style["name"], "Effect": clean(rune["longDesc"])}
        return
    for key, entry in document["data"].items():
        if kind == "champions":
            facts = {"Title": entry["title"], "Tags": entry["tags"], "Stats": entry["stats"],
                     "Passive": {"Name": entry["passive"]["name"],
                                 "Effect": clean(entry["passive"]["description"])}}
            for slot, spell in zip("QWER", entry["spells"], strict=True):
                facts[slot] = {"Name": spell["name"], "Effect": clean(spell["description"]),
                               "Cooldown": spell["cooldown"], "Cost": spell["cost"]}
        elif kind == "items":
            facts = {"Cost": entry["gold"], "Stats": entry["stats"],
                     "Effect": clean(entry["description"]), "Components": entry.get("from", []),
                     "Maps": entry.get("maps", {})}
        else:
            facts = {"Effect": clean(entry["description"]), "Cooldown": entry["cooldown"],
                     "Modes": entry["modes"], "Summoner level": entry["summonerLevel"]}
        yield key, entry["name"], facts


def clean(text: str) -> str:
    return BeautifulSoup(text, "html.parser").get_text(" ", strip=True)


def fetch(url: str) -> bytes:
    with urlopen(url, timeout=40) as response:
        return response.read()


def sync_catalog(s: Settings, download=fetch) -> str:
    return sync_versions(s, 1, download)[0]


def sync_versions(s: Settings, limit: int, download=fetch) -> list[str]:
    if not 1 <= limit <= 10:
        raise ValueError("Catalog limit must be between 1 and 10.")
    base = s.ddragon_base_url.rstrip("/")
    versions = recent_versions(download(base + "/api/versions.json"))[:limit]
    for version in versions:
        import_version(s, version, base, download)
    return versions


def import_version(s: Settings, version: str, base: str, download) -> None:
    locale = s.ddragon_locale
    if not re.fullmatch(r"\d+(?:\.\d+)+", version) or not re.fullmatch(r"[a-z]{2}_[A-Z]{2}", locale):
        raise ValueError("Invalid catalog version or locale.")
    s.database_path.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(s.database_path)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS sources(url VARCHAR, version VARCHAR, sha256 VARCHAR,
                    path VARCHAR, fetched_at TIMESTAMPTZ DEFAULT current_timestamp, PRIMARY KEY(url,sha256))""")
        db.execute("""CREATE TABLE IF NOT EXISTS catalog(version VARCHAR, locale VARCHAR, kind VARCHAR,
                    id VARCHAR, name VARCHAR, facts JSON, url VARCHAR, sha256 VARCHAR,
                    PRIMARY KEY(version,locale,kind,id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS catalog_imports(version VARCHAR, locale VARCHAR,
                    imported_at TIMESTAMPTZ DEFAULT current_timestamp, PRIMARY KEY(version,locale))""")
        db.execute("BEGIN")
        for kind, stem in FILES.items():
            directory = s.raw_dir / "ddragon" / version / locale
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"{stem}.json"
            url = f"{base}/cdn/{version}/data/{locale}/{stem}.json"
            known = db.execute("SELECT sha256 FROM sources WHERE url=?", [url]).fetchone()
            if known and path.exists():
                verify_snapshot(path, known[0])
                data = path.read_bytes()
            else:
                data = download(url)
            sha = hashlib.sha256(data).hexdigest()
            if known and known[0] != sha:
                raise ValueError(f"Changed immutable source: {url}")
            document = json.loads(data)
            entries = [(version, locale, kind, key, name, json.dumps(facts), url, sha)
                       for key, name, facts in rows(kind, document)]
            if not entries or any(not re.fullmatch(r"[a-zA-Z0-9_-]+", e[3]) for e in entries):
                raise ValueError(f"Invalid entity list in {url}")
            if not path.exists():
                with path.open("xb") as file:
                    file.write(data)
            else:
                verify_snapshot(path, sha)
            db.execute("INSERT INTO sources(url,version,sha256,path) VALUES (?,?,?,?) ON CONFLICT DO NOTHING",
                       [url, version, sha, str(path)])
            db.executemany("INSERT OR REPLACE INTO catalog VALUES (?,?,?,?,?,?,?,?)", entries)
        db.execute("INSERT INTO catalog_imports(version,locale) VALUES (?,?) ON CONFLICT DO NOTHING",
                   [version, locale])
        db.execute("COMMIT")


def page_path(version, locale, kind, key):
    return f"facts/{version}/{locale}/{kind}/{key}.md"


def versions_in_db(db, locale):
    rows = db.execute("SELECT version FROM catalog_imports WHERE locale=?", [locale]).fetchall()
    return sorted((r[0] for r in rows), key=lambda v: tuple(map(int, v.split("."))), reverse=True)


def latest(db, locale):
    versions = versions_in_db(db, locale)
    if not versions:
        raise ValueError("Run lolwiki sync-catalog first.")
    return versions[0]


def build_facts(s: Settings) -> int:
    if not s.database_path.exists():
        raise ValueError("Run lolwiki sync-catalog first.")
    with duckdb.connect(str(s.database_path), read_only=True) as db:
        versions = versions_in_db(db, s.ddragon_locale)
        total = sum(build_version(s, db, version) for version in versions)
    lines = ["# Data Dragon catalogs", "", *[f"- [{v} ({s.ddragon_locale})](facts/{v}/{s.ddragon_locale}/index.md)" for v in versions]]
    write_if_changed(s.wiki_dir / "index.md", "\n".join(lines) + "\n")
    return total


def build_version(s, db, version):
    entries = db.execute("SELECT kind,id,name,facts,url,sha256 FROM catalog WHERE version=? AND locale=? ORDER BY kind,name,id",
                         [version, s.ddragon_locale]).fetchall()
    index = [f"# Data Dragon {version} ({s.ddragon_locale})", ""]
    for kind, key, name, payload, url, sha in entries:
        rel = page_path(version, s.ddragon_locale, kind, key)
        lines = [f"# {name}", "", f"Data Dragon {version} ({s.ddragon_locale}) | ID: {key}",
                 f"Source: [Riot Games]({url}) | SHA-256: `{sha}`", ""]
        for title, value in json.loads(payload).items():
            lines.extend([f"## {title}", ""])
            if isinstance(value, dict):
                lines.extend(f"- {k}: {v}" for k, v in value.items())
            elif title == "Components":
                lines.append(", ".join(f"[{item}]({item}.md)" for item in value) or "None")
            else:
                lines.append(", ".join(map(str, value)) if isinstance(value, list) else str(value))
            lines.append("")
        write_if_changed(s.wiki_dir / rel, "\n".join(lines))
        index.append(f"- [{name}]({kind}/{key}.md) ({kind})")
    write_if_changed(s.wiki_dir / "facts" / version / s.ddragon_locale / "index.md", "\n".join(index) + "\n")
    return len(entries)


def write_if_changed(path: Path, text: str):
    data = text.encode()
    if not path.exists() or path.read_bytes() != data:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def lookup(s: Settings, name: str) -> list[dict]:
    if not s.database_path.exists():
        return []
    with duckdb.connect(str(s.database_path), read_only=True) as db:
        if not db.execute("SELECT 1 FROM information_schema.tables WHERE table_name='catalog'").fetchone():
            return []
        version = latest(db, s.ddragon_locale)
        found = db.execute("""SELECT kind,id,name,facts FROM catalog WHERE version=? AND locale=?
            AND (lower(name)=lower(?) OR lower(id)=lower(?)) ORDER BY kind,id LIMIT 8""",
                           [version, s.ddragon_locale, name, name]).fetchall()
    return [dict(source_type="ddragon_catalog", name=n, ddragon_version=version, version=version,
                 facts=json.loads(f), path=page_path(version, s.ddragon_locale, k, i))
            for k, i, n, f in found]


def status(s: Settings) -> dict:
    result = {"version": None, "counts": {}, "patch_pages": len(list(
        (s.wiki_dir / "knowledge" / "patches").glob("*.md")))}
    if s.database_path.exists():
        with duckdb.connect(str(s.database_path), read_only=True) as db:
            if db.execute("SELECT 1 FROM information_schema.tables WHERE table_name='catalog_imports'").fetchone():
                versions = versions_in_db(db, s.ddragon_locale)
                if versions:
                    result.update(versions=versions, version=versions[0], counts=dict(db.execute(
                        "SELECT kind,count(*) FROM catalog WHERE version=? AND locale=? GROUP BY kind",
                        [versions[0], s.ddragon_locale]).fetchall()))
    return result
