from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Telegram
    bot_token: str = ""
    public_base_url: str = "http://localhost:8080"
    bot_mode: str = "polling"  # "polling" | "webhook"
    webhook_secret: str = "webhook-secret"

    # Infrastructure
    database_url: str = "postgresql+asyncpg://purposematch:purposematch@localhost:5432/purposematch"
    redis_url: str = "redis://localhost:6379/0"

    # Security
    jwt_secret: str = "dev-secret"
    jwt_ttl_hours: int = 24
    admin_username: str = "admin"
    admin_password: str = "admin"
    admin_tg_ids: str = ""  # comma separated

    # AI (OpenRouter) — comma-separated key pool; requests rotate on errors
    openrouter_api_keys: str = ""
    # Comma-separated fallback chain; the client tries each in order.
    ai_model: str = (
        "google/gemma-4-31b-it:free,"
        "openai/gpt-oss-20b:free,"
        "nvidia/nemotron-3-nano-30b-a3b:free,"
        "inclusionai/ling-3.0-flash:free,"
        "nvidia/nemotron-3-super-120b-a12b:free"
    )

    # App
    env: str = "development"
    log_level: str = "INFO"
    api_host: str = "0.0.0.0"
    api_port: int = 8080

    @property
    def admin_tg_id_list(self) -> list[int]:
        return [int(x) for x in self.admin_tg_ids.split(",") if x.strip().isdigit()]

    @property
    def webhook_path(self) -> str:
        return "/tg/webhook"

    @property
    def webhook_url(self) -> str:
        return f"{self.public_base_url.rstrip('/')}{self.webhook_path}"

    @property
    def miniapp_url(self) -> str:
        return f"{self.public_base_url.rstrip('/')}/webapp/"


@lru_cache
def get_settings() -> Settings:
    return Settings()
