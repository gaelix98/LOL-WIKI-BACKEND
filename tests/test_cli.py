from typer.testing import CliRunner

from lolwiki import __version__
from lolwiki.cli import app
from lolwiki.config import get_settings

runner = CliRunner()


def test_version():
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert __version__ in result.output


# --- `lolwiki info` ----------------------------------------------------------


def test_info_shows_paths_and_model(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "gemini-test-model")
    result = runner.invoke(app, ["info"])
    assert result.exit_code == 0, result.output
    settings = get_settings()
    assert "gemini-test-model" in result.output
    assert str(settings.raw_dir) in result.output
    assert str(settings.database_path) in result.output
    assert str(settings.wiki_dir) in result.output
    assert settings.ddragon_locale in result.output


def test_info_never_leaks_the_api_key(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "super-secret-value-123")
    result = runner.invoke(app, ["info"])
    assert result.exit_code == 0, result.output
    assert "super-secret-value-123" not in result.output
    assert "set" in result.output.lower()
