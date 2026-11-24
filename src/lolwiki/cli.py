"""Command line entry point: `uv run lolwiki --help`."""

import typer
import json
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
def sync_patches(limit: int = typer.Option(1, min=1, max=10)) -> None:
    """Refresh both Riot indexes and compile the newest N notes using Gemini."""
    from lolwiki.config import PROJECT_ROOT
    from lolwiki.patch_compiler import compile_note

    refresh("versions")
    refresh("notes")
    notes = json.loads((PROJECT_ROOT / "indexes" / "notes.json").read_text(encoding="utf-8"))
    failed = []
    for note in notes[:limit]:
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


@app.command()
def sync_catalog(limit: int = typer.Option(1, min=1, max=10)) -> None:
    """Import the newest N Data Dragon versions and generate historical pages."""
    from lolwiki.catalog import sync_versions, build_facts
    s = get_settings()
    typer.echo(f"Data Dragon {', '.join(sync_versions(s, limit))}: {build_facts(s)} pages.")


@app.command()
def build_facts() -> None:
    """Regenerate factual pages offline."""
    from lolwiki.catalog import build_facts as build
    typer.echo(f"{build(get_settings())} pages.")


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