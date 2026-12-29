"""Deterministic wiki pages: one canonical page per catalog entity plus a patch-history sub-page.

Layout (only the section structure follows the League of Legends Wiki; every value comes
from Riot Data Dragon, CommunityDragon game data or local pages):

    wiki/index.md                                   entry point
    wiki/facts/index.md                             catalog: game modes and every entity by kind
    wiki/facts/modes/<mode>/index.md                one game mode: champions, items, runes, spells
    wiki/facts/<kind>/<id>.md                       live data (Overview), base data files
    wiki/facts/classic/<kind>/<id>.md               League Classic data files (same IDs may exist in base)
    wiki/facts/.../<id>/patch-history.md            Data Dragon diffs, game data diffs, patch-note mentions

Data Dragon versions stay in DuckDB and inside the pages, never in the path, so an entity
has a single page that is rewritten when a new version goes live. Everything under
``wiki/facts`` is owned by this module: files it no longer generates are deleted.
"""

import json
import posixpath
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import duckdb

from lolwiki.catalog import (DATA_MODES, current_version, ensure_readable, live_version, page_path,
                             realm_info, realm_version, versions_in_db, write_if_changed)
from lolwiki.config import Settings
from lolwiki.entities import _published, ddragon_track, patch_notes_track
from lolwiki.game_data import (enrich_facts, game_snapshots, game_tables, media_for, snapshots_track,
                               spells_for)
from lolwiki.lore import LORE_HOME_LINE, LORE_ROOT, champion_lore_paths
from lolwiki.modes import GAME_MODES, KIND_ORDER, UNASSIGNED, modes_of, tree
from lolwiki.spell_text import unresolved
from lolwiki.wiki_paths import assign_paths, history_of, store

MODE_NAMES = {mode.id: mode.name for mode in GAME_MODES}

RIOT_DOCS = "https://developer.riotgames.com/docs/lol"
CDRAGON_HOME = "https://www.communitydragon.org/"
KIND_TITLES = {"champions": "Champions", "items": "Items", "runes": "Runes",
               "summoner-spells": "Summoner spells"}
KIND_SINGULAR = {"champions": "champion", "items": "item", "runes": "rune",
                 "summoner-spells": "summoner spell"}
BASE_STATS = [("Health", "hp", "hpperlevel"), ("Resource", "mp", "mpperlevel"),
              ("Health regeneration", "hpregen", "hpregenperlevel"),
              ("Resource regeneration", "mpregen", "mpregenperlevel"),
              ("Armor", "armor", "armorperlevel"), ("Magic resistance", "spellblock", "spellblockperlevel"),
              ("Attack damage", "attackdamage", "attackdamageperlevel"),
              ("Attack speed", "attackspeed", "attackspeedperlevel"),
              ("Critical strike", "crit", "critperlevel"), ("Movement speed", "movespeed", None),
              ("Attack range", "attackrange", None)]
SUMMARISED_FIELDS = {"Lore", "Ally tips", "Enemy tips"}


@dataclass
class Entity:
    mode: str
    kind: str
    id: str
    name: str
    facts: dict
    version: str
    live: str
    url: str
    sha256: str
    present: dict  # Data Dragon version → facts, for every version containing the entity
    sources: dict  # Data Dragon version → source URL
    versions: list
    realm: dict | None
    locale: str
    base: str
    patches_checked: list
    patch_entries: list  # newest first
    title: str = ""  # display name ("#<id>" when Data Dragon has none)
    media: dict = field(default_factory=dict)
    game: dict = field(default_factory=dict)  # patch, url, sha256, art_url of CommunityDragon data
    game_track: dict = field(default_factory=dict)
    page: str = ""  # readable wiki path (see wiki_paths)
    game_modes: list = field(default_factory=list)  # ids of the game modes listing this entry
    lore_pages: list = field(default_factory=list)  # (label, wiki path) of the champion's lore pages
    variants: list = field(default_factory=list)  # other entities of the same kind and name (mode variants)

    @property
    def cdn(self) -> str:
        return f"{self.base}/cdn/{self.version}"

    @property
    def path(self) -> str:
        return self.page or page_path(self.kind, self.id, self.mode)

    @property
    def history(self) -> str:
        return history_of(self.path)

    def rel(self, target: str, history: bool = False) -> str:
        """Link from this entity's page (or its history sub-page) to a wiki-relative path."""
        start = posixpath.dirname(self.history if history else self.path)
        return posixpath.relpath(target, start)


# --- formatting -------------------------------------------------------------------------------

def fmt(value) -> str:
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if value is None or value in ("", [], {}):
        return "—"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, list):
        return " / ".join(fmt(v) for v in value)
    if isinstance(value, dict):
        return "; ".join(f"{k}: {fmt(v)}" for k, v in value.items())
    return str(value)


def cell(value) -> str:
    return " ".join(fmt(value).split("\n")).replace("|", "\\|")


def table(header: list[str], rows: list[list]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines.extend("| " + " | ".join(cell(v) for v in row) + " |" for row in rows)
    return [*lines, ""]


def paragraph(text: str) -> list[str]:
    """Multi-line Data Dragon text: blank lines split paragraphs, single breaks stay hard breaks."""
    out = []
    for block in text.split("\n\n"):
        lines = [line for line in block.split("\n") if line.strip()]
        if lines:
            out += [*(line + "\\" for line in lines[:-1]), lines[-1], ""]
    return out or ["—", ""]


def link(label: str, url: str) -> str:
    return f"[{label}]({url})"


def file_link(url: str | None) -> str | None:
    return link(url.rsplit("/", 1)[-1], url) if url else None


def quote(text: str) -> list[str]:
    return [f"> {line}" if line else ">" for line in paragraph(text)[:-1]] + [""]


def ranks(*rows: tuple[str, list | None]) -> list[str]:
    rows = [(label, values) for label, values in rows if values]
    if not rows:
        return []
    width = max(len(values) for _, values in rows)
    return table(["Rank", *map(str, range(1, width + 1))],
                 [[label, *values, *[""] * (width - len(values))] for label, values in rows])


# --- shared sections --------------------------------------------------------------------------

def nav(entity: Entity, history: bool) -> list[str]:
    stem = posixpath.basename(entity.path)[:-3]
    if history:
        return [f"[Overview](../{stem}.md) | **Patch history**", ""]
    return [f"**Overview** | [Patch history]({stem}/patch-history.md)", ""]


def banner(entity: Entity) -> list[str]:
    data = f"Data Dragon {entity.version} ({entity.locale})"
    realm = entity.realm
    if not realm:
        note = f"{data}, latest imported version (realm file not fetched)."
    else:
        name = realm["realm"].upper()
        declared = realm_version(realm, entity.kind)
        if declared != entity.live:
            note = (f"{data}. Realm {name} declares {declared}, which is not imported: "
                    f"showing the latest imported version.")
        elif entity.version == entity.live:
            note = f"{data}, live on realm {name} according to realms/{realm['realm']}.json."
        else:
            note = (f"{data}. Not present in {entity.live}, the version live on realm {name}: "
                    f"showing the last version containing this {KIND_SINGULAR[entity.kind]}.")
    lines = [f"> **Live data:** {note}"]
    if entity.mode:
        lines += [">", f"> **Game mode data:** {DATA_MODES[entity.mode]} "
                       f"(`data/{entity.locale}/mode/{entity.mode}/`)."]
    if entity.game:
        lines += [">", f"> **Ability values:** CommunityDragon game data for patch {entity.game['patch']}."]
    return [*lines, ""]


def history_summary(entity: Entity) -> list[str]:
    track = ddragon_track(entity.versions, entity.present, entity.locale, entity.kind, entity.id, entity.mode,
                          entity.history)
    span = f"{track['coverage'][0]} – {track['coverage'][-1]}"
    events = [f"{e['version']} ({e['event']})" for e in track["entries"]]
    patches = [f"[{e['version']}]({entity.rel(e['path'])})" for e in entity.patch_entries]
    checked = (f"{entity.patches_checked[0]} – {entity.patches_checked[-1]}"
               if entity.patches_checked else "none imported")
    lines = ["## Patch history", "",
             f"- **Data Dragon** ({span}): {', '.join(events) or 'no field changes'}."]
    if entity.game_track.get("coverage"):
        game = entity.game_track
        changed = [e["version"] for e in game["entries"]]
        lines.append(f"- **Game data** ({game['coverage'][0]} – {game['coverage'][-1]}): "
                     + (f"ability values changed in {', '.join(changed)}." if changed else "no ability value changes."))
    lines += [f"- **Game patches** ({checked}): " + (f"mentioned in {', '.join(patches)}." if patches
                                                     else "no mentions in the local patch notes."),
              "", f"[Full patch history]({posixpath.basename(entity.history[:-len('/patch-history.md')])}"
              "/patch-history.md). Data Dragon versions and game "
              "patches are separate tracks and are never matched by position.", ""]
    return lines


def references(entity: Entity, primary: list[str]) -> list[str]:
    stem = entity.url.rsplit("/", 1)[-1]
    relative = entity.url.split(f"/cdn/{entity.version}/data/{entity.locale}/", 1)[-1]
    items = [*primary, f"Imported snapshot: {link(stem, entity.url)} · SHA-256 `{entity.sha256}` "
                       f"(`raw/ddragon/{entity.version}/{entity.locale}/{relative}`)."]
    if game := entity.game:
        items.append(f"Game data (CommunityDragon {game['patch']}, community-extracted client files): "
                     f"{file_link(game['url'])} · SHA-256 `{game['sha256']}`"
                     + (f"; client art {file_link(game['art_url'])}" if game.get("art_url") else "") + ".")
    if realm := entity.realm:
        items.append(f"Live version: {link(f'realms/{realm['realm']}.json', realm['url'])} · SHA-256 `{realm['sha256']}`.")
    items.append(f"Reading rules: {link('Riot Developer Portal — Data Dragon', RIOT_DOCS)}"
                 + (f"; {link('CommunityDragon', CDRAGON_HOME)}" if entity.game else "") + ".")
    return ["## References", "", *[f"{i}. {item}" for i, item in enumerate(items, 1)], ""]


def header(entity: Entity, lead: str) -> list[str]:
    return [f"# {entity.title}", "", *nav(entity, False), *banner(entity), lead, ""]


def mode_suffix(entity: Entity) -> str:
    return f" ({DATA_MODES[entity.mode]})" if entity.mode else ""


def variants_section(entity: Entity) -> list[str]:
    """Links (and for items a comparison table) to the same-named entries of other game modes."""
    if not entity.variants:
        return []
    group = sorted([entity, *entity.variants], key=lambda e: e.path)

    def label(e: Entity) -> str:
        return f"{e.title} ({DATA_MODES[e.mode]} data, ID {e.id})"

    def modes(e: Entity) -> str:
        return ", ".join(MODE_NAMES[m] for m in e.game_modes) or "None"

    lines = ["## Other versions", "",
             "Entries with the same name exist for other game modes. Their values differ: "
             "state the game mode of every number and never mix versions.", ""]
    if entity.kind == "items":
        rows = []
        for e in group:
            gold, stats = e.facts.get("Cost") or {}, e.facts.get("Stats") or {}
            name = label(e) if e is entity else link(label(e), entity.rel(e.path))
            rows.append([name + (" (this page)" if e is entity else ""), modes(e), gold.get("total"),
                         gold.get("base"), gold.get("sell"), stats or None])
        return [*lines, *table(["Version", "Game modes", "Total cost", "Base cost", "Sell value", "Stats"], rows)]
    for e in group:
        text = label(e) if e is entity else link(label(e), entity.rel(e.path))
        lines.append(f"- {text} — game modes: {modes(e)}" + (" (this page)" if e is entity else ""))
    return [*lines, ""]


def missing_note(tooltip: str, game: bool) -> list[str]:
    if not (missing := unresolved(tooltip)):
        return []
    where = "the imported game data" if game else "Data Dragon"
    return [f"Values not available in {where}: " + ", ".join(f"`{m}`" for m in missing) + ".", ""]


# --- champions --------------------------------------------------------------------------------

def champion_page(entity: Entity) -> str:
    f, media = entity.facts, entity.media
    resource = f.get("Resource") if f.get("Resource") not in (None, "", "None") else None
    lines = header(entity, f"**{entity.name}**, *{f['Title']}*, is a champion in League of Legends{mode_suffix(entity)}.")

    rating = f.get("Ratings") or {}
    skins = f.get("Skins") or {}
    info = [["Title", f["Title"]], ["ID / key", f"{entity.id} / {f.get('Key', '—')}"],
            ["Tags", ", ".join(f["Tags"])], ["Resource", f.get("Resource")],
            ["Attack range", f["Stats"].get("attackrange")]]
    if entity.mode:
        info.append(["Game mode", DATA_MODES[entity.mode]])
    if rating:
        info.append(["Ratings (Data Dragon info)", " · ".join(f"{k.capitalize()} {v}" for k, v in rating.items())])
    if skins:
        info.append(["Skins", f"{sum('Parent skin' not in s for s in skins.values())} skins, "
                              f"{sum('Parent skin' in s for s in skins.values())} chroma entries"])
    if media.get("icon"):
        info.append(["Square icon", file_link(media["icon"])])
    if media.get("splash"):
        skin_name = (media.get("skins") or {}).get(media.get("splash_skin"), {}).get("name")
        info.append(["Splash art", file_link(media["splash"]) + (f" (skin: {skin_name})" if skin_name else "")])
    lines += ["## Infobox", "", *table(["Field", "Value"], info)]

    stats = dict(f["Stats"])
    rows = []
    for label, base, growth in BASE_STATS:
        if base not in stats:
            continue
        if base in ("mp", "mpregen") and resource:
            label = label.replace("Resource", resource)
        fields = f"`{base}`" + (f", `{growth}`" if growth else "")
        rows.append([label, fields, stats.pop(base), stats.pop(growth, None) if growth else None])
    rows += [[key, f"`{key}`", value, None] for key, value in stats.items()]
    lines += ["## Base statistics", "", "Values as published by Data Dragon (no unit conversion).", "",
              *table(["Statistic", "Data Dragon fields", "Base", "Per level"], rows)]

    lines += ["## Abilities", ""]
    if entity.game:
        lines += [f"Tooltip values come from CommunityDragon game data (patch {entity.game['patch']}); "
                  "per-rank values are separated by `/`, scalings follow in brackets.", ""]
    icons = media.get("abilities") or {}
    passive = f["Passive"]
    lines += [f"### Passive — {passive['Name']}", "", *paragraph(passive["Effect"])]
    if icons.get("P"):
        lines += [f"Icon: {file_link(icons['P'])}", ""]
    for slot in "QWER":
        lines += ability(slot, f[slot], icons.get(slot), bool(entity.game))

    if skins:
        art = media.get("skins") or {}
        rows = []
        for num, skin in skins.items():
            if "Parent skin" in skin:
                rows.append([num, skin["Name"], f"Chroma of #{skin['Parent skin']}", "—"])
            else:
                url = (art.get(num) or {}).get("splash") or f"{entity.base}/cdn/img/champion/splash/{entity.id}_{num}.jpg"
                rows.append([num, skin["Name"], skin["Chromas"], file_link(url)])
        extra = [num for num in art if num not in skins]
        rows += [[num, art[num].get("name"), "Client only", file_link(art[num].get("splash"))] for num in extra]
        lines += ["## Skins", "", "Entries with a parent skin are chromas and have no splash art."
                  + (" Art from the game client (CommunityDragon)." if art else ""), "",
                  *table(["#", "Name", "Chromas", "Splash art"], rows)]

    if f.get("Ally tips") or f.get("Enemy tips"):
        lines += ["## Tips", ""]
        for title, key in ((f"Playing as {entity.name}", "Ally tips"), (f"Playing against {entity.name}", "Enemy tips")):
            if f.get(key):
                lines += [f"### {title}", "", *[f"- {tip}" for tip in f[key]], ""]
    if f.get("Lore"):
        lines += ["## Lore", "", f["Lore"], ""]
    if entity.lore_pages:
        lines += ["### Extended lore", "", "Full biography and stories, each with its canon status:", "",
                  *[f"- [{label}]({entity.rel(path)})" for label, path in entity.lore_pages], ""]

    lines += variants_section(entity)
    lines += history_summary(entity)
    folder = f"mode/{entity.mode}/" if entity.mode else ""
    per_champion = f"{entity.cdn}/data/{entity.locale}/{folder}champion/{entity.id}.json"
    lines += references(entity, [f"Riot Games, Data Dragon champion file: "
                                 f"{link(f'{folder}champion/{entity.id}.json', per_champion)} ({entity.version}, {entity.locale})."])
    return "\n".join(lines)


def ability(slot: str, spell: dict, icon: str | None, game: bool) -> list[str]:
    lines = [f"### {slot} — {spell['Name']}", ""]
    meta = [f"Spell ID `{spell['Spell ID']}`" if spell.get("Spell ID") else None,
            f"Max rank {spell['Max rank']}" if spell.get("Max rank") else None,
            f"Cost: {spell['Resource']}" if spell.get("Resource") else None]
    if meta := [m for m in meta if m]:
        lines += [" · ".join(meta), ""]
    lines += paragraph(spell["Effect"])
    lines += ranks(("Cooldown", spell.get("Cooldown")), ("Cost", spell.get("Cost")), ("Range", spell.get("Range")))
    if spell.get("Effect values"):
        lines += ["Effect values (`effectBurn`): " + ", ".join(
            f"`{k}` {v}" for k, v in spell["Effect values"].items()) + ".", ""]
    if spell.get("Ratios"):
        lines += ["Ratios (`vars`): " + ", ".join(
            f"`{k}` {fmt(v.get('Coeff'))} {v.get('Link') or ''}".rstrip() for k, v in spell["Ratios"].items()) + ".", ""]
    if spell.get("Level up"):
        lines += ["Level up: " + " · ".join(spell["Level up"]) + ".", ""]
    if spell.get("Tooltip"):
        lines += [f"#### {slot} tooltip", "", *quote(spell["Tooltip"]), *missing_note(spell["Tooltip"], game)]
    if icon:
        lines += [f"Icon: {file_link(icon)}", ""]
    return lines


# --- items, runes, summoner spells ------------------------------------------------------------

def item_page(entity: Entity, refs: dict) -> str:
    f = entity.facts
    lead = f"**{entity.title}** is an item in League of Legends{mode_suffix(entity)}."
    if f.get("Plaintext"):
        lead += f" *{f['Plaintext']}*"
    lines = header(entity, lead)
    gold = f.get("Cost") or {}
    maps = [m for m, available in (f.get("Maps") or {}).items() if available]
    modes = [MODE_NAMES[m] for m in entity.game_modes]
    info = [["ID", entity.id], ["Tags", ", ".join(f.get("Tags", [])) or None],
            ["Total cost (`gold.total`)", gold.get("total")], ["Base cost (`gold.base`)", gold.get("base")],
            ["Sell value (`gold.sell`)", gold.get("sell")], ["Purchasable", gold.get("purchasable")],
            ["Game modes", ", ".join(modes) or "None (superseded by a mode-specific variant or not on any map)"],
            ["Data Dragon map flags", ", ".join(maps) or None]]
    for key in ("Depth", "Group", "Stacks", "Consumed", "Consume on full", "In store", "Hidden",
                "Required champion", "Required ally", "Special recipe"):
        if key in f:
            info.append([key, f[key]])
    if entity.media.get("icon"):
        info.append(["Icon", file_link(entity.media["icon"])])
    lines += ["## Infobox", "", *table(["Field", "Value"], info)]

    stats = f.get("Stats") or {}
    lines += ["## Statistics", ""]
    if stats:
        lines += ["`Percent*` statistics are displayed multiplied by 100, as documented by Riot.", "",
                  *table(["Data Dragon stat", "Value", "Displayed"],
                         [[f"`{k}`", v, f"{round(v * 100, 4):g}%" if k.startswith("Percent") else v]
                          for k, v in stats.items()])]
    else:
        lines += ["No statistics in Data Dragon.", ""]
    lines += ["## Effect", "", *paragraph(f.get("Effect") or "—")]

    def recipe(ids):
        parts = []
        for item_id, count in Counter(ids).items():
            target = refs.get((entity.mode, item_id)) or refs.get(("", item_id))
            label = target[0] if target else item_id
            parts.append((link(label, entity.rel(target[1])) if target else label) + (f" ×{count}" if count > 1 else ""))
        return ", ".join(parts)
    lines += ["## Recipe", "", f"- Builds from: {recipe(f.get('Components', [])) or 'nothing'}.",
              f"- Builds into: {recipe(f.get('Builds into', [])) or 'nothing'}.", ""]
    lines += variants_section(entity)
    lines += history_summary(entity)
    lines += references(entity, [f"Riot Games, Data Dragon item file: {link('item.json', entity.url)} "
                                 f"({entity.version}, {entity.locale}), entry `{entity.id}`."])
    return "\n".join(lines)


def rune_page(entity: Entity) -> str:
    f = entity.facts
    lines = header(entity, f"**{entity.name}** is a rune of the {f['Style']} path in League of Legends.")
    slot = f.get("Slot")
    info = [["ID", entity.id], ["Key", f.get("Key")], ["Path", f["Style"]],
            ["Slot", None if slot is None else ("Keystone (slot 0)" if slot == 0 else f"Slot {slot}")],
            ["Icon", file_link(entity.media.get("icon"))]]
    lines += ["## Infobox", "", *table(["Field", "Value"], info)]
    if f.get("Summary"):
        lines += ["## Summary", "", *paragraph(f["Summary"])]
    lines += ["## Effect", "", *paragraph(f["Effect"])]
    lines += history_summary(entity)
    lines += references(entity, [f"Riot Games, Data Dragon rune file: {link('runesReforged.json', entity.url)} "
                                 f"({entity.version}, {entity.locale}), rune `{entity.id}`."])
    return "\n".join(lines)


def summoner_page(entity: Entity) -> str:
    f = entity.facts
    lines = header(entity, f"**{entity.name}** is a summoner spell in League of Legends{mode_suffix(entity)}.")
    modes = [MODE_NAMES[m] for m in entity.game_modes]
    info = [["ID / key", f"{entity.id} / {f.get('Key', '—')}"], ["Summoner level", f.get("Summoner level")],
            ["Cooldown", f.get("Cooldown")], ["Range", f.get("Range")], ["Mode codes", ", ".join(f.get("Modes", []))],
            ["Game modes", ", ".join(modes) or None]]
    if entity.media.get("icon"):
        info.append(["Icon", file_link(entity.media["icon"])])
    lines += ["## Infobox", "", *table(["Field", "Value"], info), "## Effect", "", f["Effect"], ""]
    if f.get("Tooltip"):
        lines += ["## Tooltip", "", *quote(f["Tooltip"]), *missing_note(f["Tooltip"], False)]
    lines += variants_section(entity)
    lines += history_summary(entity)
    lines += references(entity, [f"Riot Games, Data Dragon summoner spell file: {link('summoner.json', entity.url)} "
                                 f"({entity.version}, {entity.locale}), entry `{entity.id}`."])
    return "\n".join(lines)


# --- patch history sub-page -------------------------------------------------------------------

def change_value(field: str, value) -> str:
    if value is not None and field.split(" / ")[-1] in SUMMARISED_FIELDS:
        return "*text, see source*"
    return fmt(value)


def history_page(entity: Entity, wiki_dir: Path) -> str:
    track = ddragon_track(entity.versions, entity.present, entity.locale, entity.kind, entity.id, entity.mode,
                          entity.history)
    ordered = track["coverage"]
    lines = [f"# {entity.title} — Patch history", "", *nav(entity, True),
             "Data Dragon versions, game data patches and game patch notes are independent tracks "
             "and are never matched by position.", "",
             "## Data Dragon changes", "", f"Versions checked ({entity.locale}): {', '.join(ordered)}.", ""]
    if not track["entries"]:
        lines += ["No field changes across the imported versions.", ""]
    for entry in track["entries"]:
        version = entry["version"]
        lines += [f"### {version} — {entry['event']}", ""]
        if entry["event"] == "changed":
            before = ordered[ordered.index(version) - 1]
            url = entity.sources[version]
            lines += [f"Compared with {before} · source {link(url.rsplit('/', 1)[-1], url)}.", "",
                      *table(["Field", before, version],
                             [[c["field"], change_value(c["field"], c["before"]), change_value(c["field"], c["after"])]
                              for c in entry["changes"]])]
        elif entry["event"] == "introduced":
            lines += [f"First imported version containing this {KIND_SINGULAR[entity.kind]}.", ""]
        else:
            lines += [f"Not present in Data Dragon {version}.", ""]

    if entity.game_track.get("coverage"):
        game = entity.game_track
        coverage = game["coverage"]
        lines += ["## Ability values (game data)", "",
                  f"CommunityDragon patches checked: {', '.join(coverage)}.", ""]
        if not game["entries"]:
            lines += ["No ability value changes across the imported game data patches.", ""]
        for entry in game["entries"]:
            before = coverage[coverage.index(entry["version"]) - 1]
            lines += [f"### {entry['version']}", "", *table(["Value", before, entry["version"]],
                      [[c["field"], c["before"], c["after"]] for c in entry["changes"]])]

    checked = ", ".join(entity.patches_checked) or "none imported"
    lines += ["## Game patch notes", "", f"Patches checked: {checked}. A missing mention is not proof of no change.", ""]
    if not entity.patch_entries:
        lines += [f"No mentions of {entity.name} in the local patch notes.", ""]
    for entry in entity.patch_entries:
        published = _published(wiki_dir, entry["path"])
        lines += [f"### Patch {entry['version']}", "",
                  f"{link(f'Patch {entry['version']} notes', entity.rel(entry['path'], history=True))}"
                  + (f" · published {published[:10]}" if published else "") + ".", ""]
        for group in entry["notes"]:
            contexts = Counter(item["context"] or "—" for item in group["items"])
            lines += [f"- {group['group']}: " + "; ".join(
                f"{context} ({count} {'entry' if count == 1 else 'entries'})" for context, count in contexts.items())]
        lines.append("")
    return "\n".join(lines)


# --- build ------------------------------------------------------------------------------------

def build(s: Settings) -> int:
    if not s.database_path.exists():
        raise ValueError("Run lolwiki sync-catalog first.")
    locale = s.ddragon_locale
    base = s.ddragon_base_url.rstrip("/")
    with duckdb.connect(str(s.database_path), read_only=True) as db:
        ensure_readable(db)
        versions = versions_in_db(db, locale)
        if not versions:
            raise ValueError("Run lolwiki sync-catalog first.")
        realm = realm_info(db, s.ddragon_realm)
        rows = db.execute("""SELECT mode,kind,id,version,name,facts,url,sha256 FROM catalog WHERE locale=?
                             ORDER BY mode,kind,id""", [locale]).fetchall()
        grouped: dict[tuple[str, str, str], dict[str, tuple]] = {}
        for mode, kind, key, version, name, facts, url, sha in rows:
            grouped.setdefault((mode, kind, key), {})[version] = (name, url, sha, facts)

        has_game = game_tables(db)
        lore_pages = champion_lore_paths(db)
        entities: list[Entity] = []
        for (mode, kind, key), present in grouped.items():
            live = live_version(realm, kind, versions)
            version = current_version(versions, present, live)
            name, url, sha, facts = present[version]
            facts = json.loads(facts)
            notes = patch_notes_track(s.wiki_dir, name) if name else dict(coverage=[], entries=[])
            entity = Entity(mode, kind, key, name, facts, version, live, url, sha,
                            {v: json.loads(p[3]) for v, p in present.items()},
                            {v: p[1] for v, p in present.items()}, versions, realm, locale, base,
                            notes["coverage"], notes["entries"])
            entity.media = media_for(db, s, mode, kind, key, facts, version)
            if kind == "champions" and not mode:
                entity.lore_pages = lore_pages.get(key, [])
            if kind == "champions" and has_game:
                patch, payload = spells_for(db, key, version)
                if payload:
                    entity.facts = enrich_facts(facts, payload, patch)
                    game = db.execute("SELECT url, sha256 FROM game_spells WHERE patch=? AND champion=?",
                                      [patch, key]).fetchone()
                    art = db.execute("SELECT url FROM game_art WHERE patch=? AND kind='champions' AND id=?",
                                     [patch, key]).fetchone()
                    entity.game = dict(patch=patch, url=game[0], sha256=game[1], art_url=art[0] if art else None)
                entity.game_track = {"snapshots": game_snapshots(db, key, versions, entity.present)}
            entities.append(entity)

    for e in entities:
        e.title = e.name or f"#{e.id}"
    plain = [dict(mode=e.mode, kind=e.kind, id=e.id, name=e.name, facts=e.facts) for e in entities]
    listed = modes_of(plain)
    paths = assign_paths(plain, listed)
    for e in entities:
        key = (e.mode, e.kind, e.id)
        e.page, e.game_modes = paths[key], listed.get(key, [])
        if "snapshots" in e.game_track:
            e.game_track = snapshots_track(e.game_track["snapshots"], e.history)
    same_name: dict[tuple[str, str], list[Entity]] = {}
    for e in entities:
        if e.name:
            same_name.setdefault((e.kind, e.name), []).append(e)
    for group in same_name.values():
        for e in group:
            e.variants = [other for other in group if other is not e]
    refs = {(e.mode, e.id): (e.title, e.path) for e in entities if e.kind == "items"}

    written = {"facts/index.md"}
    renderers = {"champions": champion_page, "runes": rune_page, "summoner-spells": summoner_page,
                 "items": lambda entity: item_page(entity, refs)}
    for entity in entities:
        for rel, content in ((entity.path, renderers[entity.kind](entity)),
                             (entity.history, history_page(entity, s.wiki_dir))):
            write_if_changed(s.wiki_dir / rel, content.rstrip("\n") + "\n")
            written.add(rel)

    modes = tree([dict(item, path=paths[(item["mode"], item["kind"], item["id"])]) for item in plain])
    for mode in modes:
        rel = f"facts/modes/{mode['id']}/index.md"
        write_if_changed(s.wiki_dir / rel, mode_page(mode))
        written.add(rel)
    write_if_changed(s.wiki_dir / "facts" / "index.md", catalog_index(entities, modes, versions, realm, locale))
    write_if_changed(s.wiki_dir / "index.md", home(entities, modes, versions, realm, locale,
                                                   (s.wiki_dir / LORE_ROOT / "index.md").exists()))
    prune(s.wiki_dir / "facts", {s.wiki_dir / rel for rel in written})
    with duckdb.connect(str(s.database_path)) as db:
        store(db, plain, paths, listed, modes)
    return len(entities)


def live_line(realm: dict | None, versions: list[str], locale: str) -> str:
    imported = f"Imported Data Dragon versions ({locale}): {', '.join(versions)}."
    if not realm:
        return f"Realm file not fetched; pages show the latest imported version. {imported}"
    data = realm.get("n") or {}
    declared = ", ".join(f"{kind} {data[key]}" for kind, key in
                         (("champions", "champion"), ("items", "item"), ("summoner spells", "summoner"))
                         if key in data)
    return (f"Live on realm {realm['realm'].upper()} (realms/{realm['realm']}.json): Data Dragon {realm['v']}"
            + (f" — {declared}" if declared else "") + f". {imported}")


def mode_page(mode: dict) -> str:
    lines = [f"# {mode['name']}", ""]
    if mode["id"] == UNASSIGNED:
        lines += ["Items whose Data Dragon `maps` flags name none of the game modes "
                  "(hidden, removed from the store or for other maps).", ""]
    else:
        lines += [f"Map ID {mode['map_id']}. Items are listed by their Data Dragon `maps` flag, summoner spells "
                  "by their `modes` codes; League Classic uses its own data files.", ""]
    for kind in KIND_ORDER:
        group = mode["groups"].get(kind)
        if group is None:
            continue
        lines += [f"## {KIND_TITLES[kind]} ({len(group)})", ""]
        lines += [f"- [{ref['name']}](../../{ref['path'][len('facts/'):]})" for ref in group] or ["None in Data Dragon."]
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def catalog_index(entities: list[Entity], modes: list[dict], versions: list[str], realm: dict | None,
                  locale: str) -> str:
    lines = ["# Data Dragon catalog", "", live_line(realm, versions, locale), "",
             "Each entry has one page with the live data and a patch-history sub-page.", "",
             "## Game modes", ""]
    for mode in modes:
        counts = ", ".join(f"{len(group)} {KIND_TITLES[kind].lower()}" for kind, group in mode["groups"].items())
        lines.append(f"- [{mode['name']}](modes/{mode['id']}/index.md): {counts}.")
    lines.append("")
    for data_mode, label in DATA_MODES.items():
        for kind, title in KIND_TITLES.items():
            members = sorted((e for e in entities if e.kind == kind and e.mode == data_mode),
                             key=lambda e: (e.title.casefold(), e.id))
            if not members:
                continue
            heading = title if not data_mode else f"{title} — {label} data"
            lines += [f"## {heading} ({len(members)})", ""]
            lines += [f"- [{e.title}]({e.path[len('facts/'):]})" + ("" if e.version == e.live else f" (data from {e.version})")
                      for e in members]
            lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def home(entities: list[Entity], modes: list[dict], versions: list[str], realm: dict | None, locale: str,
         lore: bool = False) -> str:
    counts = Counter(e.kind for e in entities if not e.mode)
    summary = ", ".join(f"{counts[kind]} {title.lower()}" for kind, title in KIND_TITLES.items() if counts[kind])
    lines = ["# LoL Knowledge Wiki", "", live_line(realm, versions, locale), "",
             f"- [Data Dragon catalog](facts/index.md): {summary}.",
             *[f"- [{mode['name']}](facts/modes/{mode['id']}/index.md)" for mode in modes],
             *([LORE_HOME_LINE] if lore else []),
             "- Game patch notes: `knowledge/patches/<patch>.md`.", ""]
    return "\n".join(lines)


def prune(root: Path, keep: set[Path]) -> None:
    """Delete generated files that are no longer produced (e.g. the old per-version folders).

    ``facts/lore`` belongs to ``lolwiki.lore`` and is never touched here."""
    if not root.exists():
        return
    lore = root / "lore"
    for path in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if path == lore or lore in path.parents:
            continue
        if path.is_file() and path not in keep:
            path.unlink()
        elif path.is_dir() and not any(path.iterdir()):
            path.rmdir()
