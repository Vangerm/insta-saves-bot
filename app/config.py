"""Application settings (env driven)."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

PACKAGE_DIR = Path(__file__).resolve().parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)

    bot_token: str = ""
    database_url: str = "postgresql+asyncpg://insta_saves:insta_saves@localhost:5432/insta_saves"
    public_base_url: str = "https://saves.cbsboost.com"

    # Comma-separated Telegram user ids. Empty = open for everyone.
    allowed_telegram_ids: str = ""

    # Uploads
    max_zip_bytes: int = 150 * 1024 * 1024
    max_unpacked_bytes: int = 600 * 1024 * 1024
    max_zip_entries: int = 5000

    # Google Drive
    google_service_account_json: str = ""  # path to service account key file
    google_api_key: str = ""  # fallback for public files/folders
    drive_sync_hour: int = 4  # local hour in drive_sync_tz
    drive_sync_tz: str = "Europe/Moscow"
    drive_enabled: bool = True
    drive_max_download_bytes: int = 150 * 1024 * 1024

    # Optional LLM enrichment (OpenAI-compatible chat completions)
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_model: str = ""

    # Web
    web_host: str = "0.0.0.0"
    web_port: int = 8000

    @property
    def allowed_ids(self) -> set[int] | None:
        raw = self.allowed_telegram_ids.strip()
        if not raw:
            return None
        ids: set[int] = set()
        for chunk in raw.replace(";", ",").split(","):
            chunk = chunk.strip()
            if chunk:
                ids.add(int(chunk))
        return ids

    def is_allowed(self, telegram_id: int) -> bool:
        allowed = self.allowed_ids
        return allowed is None or telegram_id in allowed

    @property
    def template_path(self) -> Path:
        return PACKAGE_DIR / "templates" / "page_template.html"

    @property
    def upload_template_path(self) -> Path:
        return PACKAGE_DIR / "templates" / "upload.html"


@lru_cache
def get_settings() -> Settings:
    return Settings()
