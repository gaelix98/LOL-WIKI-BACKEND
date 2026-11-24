from pathlib import Path

from lolwiki.config import PROJECT_ROOT, Settings


def test_defaults_live_under_project_root():
    settings = Settings(_env_file=None)
    assert settings.raw_dir == PROJECT_ROOT / "raw"
    assert settings.database_path == PROJECT_ROOT / "database" / "lolwiki.duckdb"
    assert settings.wiki_dir == PROJECT_ROOT / "wiki"
    assert settings.ddragon_locale == "en_US"


def test_api_key_is_optional():
    settings = Settings(_env_file=None, gemini_api_key=None)
    assert settings.gemini_api_key is None


def test_relative_paths_are_resolved_from_project_root(monkeypatch):
    monkeypatch.setenv("RAW_DIR", "data/raw")
    settings = Settings(_env_file=None)
    assert settings.raw_dir == PROJECT_ROOT / "data" / "raw"


def test_absolute_paths_are_kept(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "x.duckdb"))
    settings = Settings(_env_file=None)
    assert settings.database_path == tmp_path / "x.duckdb"
