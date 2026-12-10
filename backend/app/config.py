from pathlib import Path

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parent.parent.parent
DEFAULT_SECRET_KEY = "development-secret-key-change-me"


class Settings(BaseSettings):
    app_name: str = "Military & Defense Daily News API"
    app_env: str = "development"
    app_url: str = "http://localhost:8001"

    database_url: str = "sqlite:///./app.db"
    secret_key: str = DEFAULT_SECRET_KEY

    admin_email: str = "admin@defensebrief.com"
    admin_password: str | None = None

    news_timezone: str = "Asia/Kolkata"

    # How long a sign-in lasts before the reader has to log in again.
    access_token_expire_minutes: int = 60

    # How often the background jobs look for due sources and new watchlist matches. Each
    # tick queries the database, which keeps a scale-to-zero database (Neon) awake: Neon's
    # free plan suspends after 5 idle minutes, so a 5-minute tick keeps it on around the clock.
    scheduler_interval_minutes: int = 5

    # Render's free plan stops a service after 15 minutes without inbound requests, and the
    # next visitor waits ~50 s for it to start. When this is set, the app requests its own
    # public /health on a timer so it never looks idle. Render sets RENDER_EXTERNAL_URL
    # itself, so on Render this needs no configuration; KEEP_ALIVE_URL overrides it.
    keep_alive_url: str | None = None
    render_external_url: str | None = None
    keep_alive_interval_minutes: int = 10

    # Nightly news cleanup (the retention period itself is set by an admin in the app).
    # Runs at this local time in NEWS_TIMEZONE, deleting expired stories in small batches.
    retention_cleanup_hour: int = 2
    retention_cleanup_minute: int = 30
    retention_batch_size: int = 500
    retention_batch_pause_seconds: float = 0.2
    retention_max_attempts: int = 3
    retention_retry_delay_seconds: int = 120

    # Minimum defense-relevance score (0-100) a story needs to be shown. Stories below
    # this are still collected and stored, so lowering it brings them back immediately.
    relevance_threshold: int = 30

    # The address readers open the app at; watchlist emails link back to it when set.
    frontend_url: str | None = None

    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_use_tls: bool = True
    alert_email_from: str | None = None
    alert_email_to: str | None = None

    # Health alerting configuration
    alert_check_interval_minutes: int = 60
    alert_critical_threshold: int = 3

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @model_validator(mode="after")
    def _require_real_secret_outside_development(self) -> "Settings":
        # The default key is public in this repo, so anyone could forge admin tokens with it.
        if self.app_env != "development" and self.secret_key in ("", DEFAULT_SECRET_KEY):
            raise ValueError("SECRET_KEY must be set when APP_ENV is not 'development'")
        return self


settings = Settings()