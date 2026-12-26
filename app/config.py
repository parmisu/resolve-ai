from functools import lru_cache
from pathlib import Path
from re import fullmatch
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL

PROJECT_ROOT = Path(__file__).resolve().parent.parent
HTTP_AUTHORITY = r"(?:[a-zA-Z0-9.-]+|\[[0-9a-fA-F:]+\])(?::[0-9]+)?"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = "development"
    log_level: str = "INFO"
    inbox_api_base_url: str = ""
    inbox_allowed_origins: list[str] = Field(default_factory=list)
    dev_api_tokens: dict[str, SecretStr] = Field(default_factory=dict)

    postgres_host: str = "127.0.0.1"
    postgres_port: int = Field(default=5433, ge=1, le=65535)
    postgres_db: str = Field(min_length=1)
    postgres_user: str = Field(min_length=1)
    postgres_password: SecretStr = Field(min_length=1)

    @field_validator("inbox_api_base_url")
    @classmethod
    def validate_inbox_api_base_url(cls, value: str) -> str:
        if not value:
            return ""
        if (
            any(character.isspace() or ord(character) < 32 for character in value)
            or "\\" in value
        ):
            raise ValueError("Inbox API URL cannot contain whitespace or backslashes.")

        url = urlsplit(value)
        if (
            not fullmatch(r"[a-zA-Z0-9/_.~-]*", url.path)
            or any(part in (".", "..") for part in url.path.split("/"))
            or "?" in value
            or "#" in value
        ):
            raise ValueError(
                "Inbox API URL must have a plain path without a query or fragment."
            )
        if url.scheme or url.netloc:
            if (
                not url.hostname
                or not fullmatch(HTTP_AUTHORITY, url.netloc)
                or not (
                    url.scheme == "https"
                    or (
                        url.scheme == "http"
                        and url.hostname in {"localhost", "127.0.0.1", "::1"}
                    )
                )
            ):
                raise ValueError("Use HTTPS for the inbox API, or HTTP on localhost.")
            if url.port == 0:
                raise ValueError("Inbox API port must be positive.")
        elif not value.startswith("/") or value.startswith("//"):
            raise ValueError("Use an absolute HTTPS URL or a same-origin path.")
        return value.rstrip("/")

    @field_validator("inbox_allowed_origins")
    @classmethod
    def validate_inbox_origins(cls, origins: list[str]) -> list[str]:
        for origin in origins:
            if not fullmatch(rf"https?://{HTTP_AUTHORITY}", origin):
                raise ValueError("Inbox CORS origins must be explicit HTTP(S) origins.")
            if urlsplit(origin).port == 0:
                raise ValueError("Inbox CORS origin port must be positive.")
        return origins

    @property
    def database_url(self) -> URL:
        return URL.create(
            drivername="postgresql+psycopg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
