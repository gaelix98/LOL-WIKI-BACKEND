"""Command line entry point: `uv run lolwiki --help`."""

import typer
import json
import re
from urllib.request import urlopen
from typing import Literal

from lolwiki import __version__
from lolwiki.config import get_settings

app = typer.Typer(
    help="LoL LLM Wiki - ingestion, wiki generation and assistant.",
    no_args_is_help=True,
)


@app.callback()
def main() -> None:
    """Keeps Typer in multi-command mode even while only a few commands exist."""


@app.command()
def version() -> None:
    """Print the package version."""
    typer.echo(__version__)


# ---------------------------------------------------------------------------
# TODO(you) - Fase 0
# Aggiungi un comando `info` che stampi, una riga ciascuno:
#   - project root, raw_dir, database_path, wiki_dir
#   - ddragon_locale e ddragon_realm
#   - llm_model
#   - "Gemini API key: set" oppure "Gemini API key: missing"
# Regola di sicurezza: il valore della chiave NON deve MAI essere stampato.
# Suggerimenti:
#   - usa `get_settings()` (già importato) e `PROJECT_ROOT` da lolwiki.config
#   - `settings.gemini_api_key` è un SecretStr oppure None
# Criterio di accettazione: `uv run pytest tests/test_cli.py` tutto verde.
# ---------------------------------------------------------------------------
@app.command()
def info() -> None:
    """Print project and configuration info."""
    from lolwiki.config import PROJECT_ROOT
    settings = get_settings()
    typer.echo(f"Project root: {PROJECT_ROOT}")
    typer.echo(f"Raw dir: {settings.raw_dir}")
    typer.echo(f"Database path: {settings.database_path}")
    typer.echo(f"Wiki dir: {settings.wiki_dir}")
    typer.echo(f"DDragon locale: {settings.ddragon_locale}")
    typer.echo(f"DDragon realm: {settings.ddragon_realm}")
    typer.echo(f"LLM model: {settings.llm_model}")
    gemini_status = "set" if settings.gemini_api_key else "missing"
    typer.echo(f"Gemini API key: {gemini_status}")


@app.command()
def refresh(index: Literal["versions", "notes"]) -> None:
    """Replace one rolling index, without downloading snapshots or articles."""
    from lolwiki.config import PROJECT_ROOT
    from lolwiki.ingestion.ddragon import recent_versions
    from lolwiki.ingestion.patch_notes import ARCHIVE, ArchiveCards, recent_notes

    if index == "versions":
        url = get_settings().ddragon_base_url.rstrip("/") + "/api/versions.json"
        with urlopen(url, timeout=20) as response:
            entries = recent_versions(response.read())
    else:
        parser = ArchiveCards()
        with urlopen(ARCHIVE, timeout=20) as response:
            parser.feed(response.read().decode("utf-8"))
        parser.close()
        entries = recent_notes(parser.cards)

    if len(entries) != 10:
        raise typer.BadParameter("Expected ten entries; existing index was not replaced.")
    path = PROJECT_ROOT / "indexes" / f"{index}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")
    typer.echo(path)


@app.command()
def sync_patches(limit: int = typer.Option(1, min=1, max=10),
                 since: str | None = typer.Option(None, help="Compile every patch article published on/after "
                                                  "this date (YYYY-MM-DD), e.g. 2026-01-01.")) -> None:
    """Refresh both Riot indexes and compile the newest N notes (or all since a date) using Gemini."""
    from lolwiki.config import PROJECT_ROOT
    from lolwiki.ingestion.patch_notes import ARCHIVE, ArchiveCards, season_notes
    from lolwiki.patch_compiler import compile_note

    refresh("versions")
    refresh("notes")
    notes = json.loads((PROJECT_ROOT / "indexes" / "notes.json").read_text(encoding="utf-8"))
    if since:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", since):
            raise typer.BadParameter("Use YYYY-MM-DD.")
        parser = ArchiveCards()
        with urlopen(ARCHIVE, timeout=20) as response:
            parser.feed(response.read().decode("utf-8"))
        parser.close()
        notes = season_notes(parser.cards, since, _article_html)
        path = PROJECT_ROOT / "indexes" / "season-notes.json"
        path.write_text(json.dumps(notes, indent=2) + "\n", encoding="utf-8")
        typer.echo(f"{len(notes)} patch articles since {since}: {', '.join(n['patch'] for n in notes)}")
    else:
        notes = notes[:limit]
    failed = []
    for note in notes:
        with urlopen(note["url"], timeout=30) as response:
            html = response.read()
        try:
            path, cached = compile_note(get_settings(), note, html)
        except ValueError as exc:
            typer.echo(f"Patch {note['patch']}: {exc}", err=True)
            failed.append(note["patch"])
            continue
        typer.echo(f"{'Cached' if cached else 'Compiled'}: {path}")
    if failed:
        typer.echo(f"Incomplete patches: {', '.join(failed)}", err=True)
        raise typer.Exit(1)


def _article_html(url: str) -> str | None:
    """Article HTML, or None when Riot has no article at that address."""
    from urllib.error import HTTPError
    from urllib.request import Request
    try:
        with urlopen(Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=30) as response:
            return response.read().decode("utf-8")
    except HTTPError as exc:
        if exc.code in (403, 404):
            return None
        raise


@app.command()
def sync_catalog(limit: int = typer.Option(1, min=1, max=10),
                 season: bool = typer.Option(False, help="Import every Data Dragon version of the current season "
                                             "(e.g. all 16.x for 2026) instead of the newest N.")) -> None:
    """Import the newest N Data Dragon versions, the realm file and live game data, then build pages."""
    from lolwiki.catalog import sync_versions, build_facts
    from lolwiki.game_data import sync_game_data
    s = get_settings()
    versions = sync_versions(s, limit, season=season)
    try:
        patches = sync_game_data(s)
        typer.echo(f"CommunityDragon game data: {', '.join(patches)}.")
    except OSError as exc:
        typer.echo(f"CommunityDragon unavailable ({exc}); ability values keep Data Dragon placeholders.", err=True)
    typer.echo(f"Data Dragon {', '.join(versions)}: {build_facts(s)} pages.")


@app.command()
def sync_game_data(limit: int = typer.Option(1, min=1, max=10)) -> None:
    """Import CommunityDragon game data (ability values, client art) for the newest N live-or-older patches."""
    from lolwiki.catalog import build_facts
    from lolwiki.game_data import sync_game_data as sync
    s = get_settings()
    typer.echo(f"CommunityDragon game data: {', '.join(sync(s, limit))}; {build_facts(s)} pages.")


@app.command()
def sync_realm() -> None:
    """Refresh which Data Dragon version is live on the configured realm and rebuild the pages."""
    from lolwiki.catalog import build_facts, sync_realm as refresh_realm
    s = get_settings()
    realm = refresh_realm(s)
    typer.echo(f"Realm {realm['realm']}: Data Dragon {realm['v']}; {build_facts(s)} pages.")


@app.command()
def rebuild_catalog() -> None:
    """Re-derive facts of all imported versions from raw/ snapshots (offline), then rebuild pages."""
    from lolwiki.catalog import build_facts, reimport
    s = get_settings()
    typer.echo(f"Data Dragon {', '.join(reimport(s))}: {build_facts(s)} pages.")


@app.command()
def build_facts() -> None:
    """Regenerate factual pages offline."""
    from lolwiki.catalog import build_facts as build
    typer.echo(f"{build(get_settings())} pages.")


@app.command()
def sync_lore(source: Literal["all", "universe", "cdragon", "wiki"] = typer.Option(
        "all", help="universe = Riot Universe API; cdragon = skin universes/skinlines; wiki = official + Fandom wiki.")
        ) -> None:
    """Download lore snapshots (network), then build lore_documents and wiki/facts/lore (offline)."""
    from lolwiki.ingestion.lore import sync_lore as sync
    from lolwiki.lore import build
    s = get_settings()
    failed = 0
    for name, report in sync(s, source).items():
        typer.echo(f"{name}: {report.fetched} fetched, {report.new} new snapshots.")
        for problem in report.failed:
            typer.echo(f"  failed: {problem}", err=True)
        failed += len(report.failed)
    documents, pages = build(s)
    typer.echo(f"{documents} lore documents, {pages} pages.")
    if failed:
        typer.echo(f"{failed} downloads failed; run the command again to retry them.", err=True)
        raise typer.Exit(1)


@app.command()
def build_lore() -> None:
    """Rebuild lore documents, canon status and wiki/facts/lore from the stored snapshots (offline)."""
    from lolwiki.lore import build
    documents, pages = build(get_settings())
    typer.echo(f"{documents} lore documents, {pages} pages.")


@app.command()
def compile_lore(limit: int = typer.Option(10, min=1, help="Documents to summarise in this run."),
                 kind: str | None = typer.Option(None, help="champion, region, race, story, universe or article.")
                 ) -> None:
    """Summarise lore documents with Gemini into wiki/knowledge/lore (evidence-checked, canon status inherited)."""
    from lolwiki.lore_compiler import compile_lore as compile_documents
    try:
        pages, failed = compile_documents(get_settings(), limit, kind)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None
    for path, cached in pages:
        typer.echo(f"{'Cached' if cached else 'Compiled'}: {path}")
    if not pages and not failed:
        typer.echo("Nothing to compile.")
    for problem in failed:
        typer.echo(f"Failed: {problem}", err=True)
    if failed:
        raise typer.Exit(1)


@app.command()
def stats() -> None:
    """Display the current local catalog coverage."""
    from lolwiki.catalog import status
    typer.echo(json.dumps(status(get_settings()), indent=2))


@app.command()
def search(query: str) -> None:
    """Search the local wiki by BM25 relevance."""
    from lolwiki.retrieval import search as find
    typer.echo(json.dumps(find(get_settings().wiki_dir, query), indent=2, ensure_ascii=False))


@app.command()
def ask(question: str) -> None:
    """Ask the read-only Gemini assistant."""
    from lolwiki.agent import ask as answer
    try:
        typer.echo(json.dumps(answer(get_settings(), question), indent=2, ensure_ascii=False))
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None


@app.command()
def serve(port: int = typer.Option(8000, min=1, max=65535)) -> None:
    """Start the English web interface on loopback only."""
    import uvicorn
    uvicorn.run("lolwiki.api:app", host="127.0.0.1", port=port)