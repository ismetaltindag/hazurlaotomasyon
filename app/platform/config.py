from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import model_validator
from urllib.parse import urlsplit


class PlatformSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ISLETIYO_", env_file="deploy/platform.env", extra="ignore"
    )
    database_url: str = "sqlite+aiosqlite:///./data/platform/control.db"
    base_url: str = "http://127.0.0.1:8010"
    session_hours: int = 8

    @model_validator(mode="after")
    def validate_settings(self):
        parsed = urlsplit(self.base_url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in {"", "/"}):
            raise ValueError("ISLETIYO_BASE_URL must be an HTTP(S) origin")
        if parsed.scheme != "https" and parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("Public platform access requires HTTPS")
        if not 1 <= self.session_hours <= 24:
            raise ValueError("Session duration must be 1–24 hours")
        self.base_url = self.base_url.rstrip("/")
        return self
