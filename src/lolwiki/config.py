"""Central configuration.

Values come from (highest priority first): environment variables, the `.env` file
in the project root, then the defaults below. Every module should call
`get_settings()` instead of reading `os.environ` directly.
"""

from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# src/lolwiki/config.py -> project root is two levels above the package dir.
PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Storage layout (the 4 layers of the architecture) ---
    raw_dir: Path = PROJECT_ROOT / "raw"
    database_path: Path = PROJECT_ROOT / "database" / "lolwiki.duckdb"
    wiki_dir: Path = PROJECT_ROOT / "wiki"
    # Chat history (assistant layer) lives in its own DuckDB file, separate from the catalog.
    conversations_db_path: Path = PROJECT_ROOT / "database" / "conversations.duckdb"
    # Previous messages sent to the LLM to resolve follow-up questions.
    chat_history_messages: int = 6

    # --- Riot Data Dragon ---
    ddragon_base_url: str = "https://ddragon.leagueoflegends.com"
    ddragon_locale: str = "en_US"
    ddragon_realm: str = "euw"

    # --- CommunityDragon (client data extracted per patch; community project) ---
    cdragon_base_url: str = "https://raw.communitydragon.org"

    # --- Lore (Riot Universe API; wiki sites are listed in lolwiki.ingestion.lore) ---
    universe_base_url: str = "https://universe-meeps.leagueoflegends.com/v1"
    lore_locale: str = "en_us"

    # --- LLM (Google Gemini) ---
    gemini_api_key: SecretStr | None = None
    llm_model: str = "gemini-3.1-flash-lite"

    @field_validator("raw_dir", "database_path", "wiki_dir", "conversations_db_path")
    @classmethod
    def _resolve_relative_to_root(cls, value: Path) -> Path:
        # Relative paths in .env are interpreted from the project root, not the CWD.
        return value if value.is_absolute() else PROJECT_ROOT / value


@lru_cache
def get_settings() -> Settings:
    return Settings()
