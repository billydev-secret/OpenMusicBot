from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


def _as_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _as_int(value: str | None, default: int) -> int:
    if value is None:
        return default
    return int(value)


def _as_float(value: str | None, default: float) -> float:
    if value is None:
        return default
    return float(value)


@dataclass(frozen=True, slots=True)
class Settings:
    """Environment-backed runtime settings."""

    discord_token: str
    discord_application_id: int | None
    database_path: Path
    schema_path: Path
    log_level: str
    log_format: str
    spotify_client_id: str
    spotify_client_secret: str
    spotify_redirect_uri: str
    spotify_default_refresh_token: str | None
    youtube_match_threshold: float
    http_timeout_seconds: int
    http_retry_attempts: int
    default_post_summaries: bool
    sync_history_max: int

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()

        root = Path(__file__).resolve().parents[2]
        database_path = Path(
            os.getenv("DATABASE_PATH", str(root / "data" / "openmusicbot.db"))
        )
        schema_path = Path(os.getenv("SCHEMA_PATH", str(root / "sql" / "schema.sql")))

        missing: list[str] = []
        discord_token = os.getenv("DISCORD_BOT_TOKEN")
        spotify_client_id = os.getenv("SPOTIFY_CLIENT_ID")
        spotify_client_secret = os.getenv("SPOTIFY_CLIENT_SECRET")
        spotify_redirect_uri = os.getenv("SPOTIFY_REDIRECT_URI")

        for env_name, value in (
            ("DISCORD_BOT_TOKEN", discord_token),
            ("SPOTIFY_CLIENT_ID", spotify_client_id),
            ("SPOTIFY_CLIENT_SECRET", spotify_client_secret),
            ("SPOTIFY_REDIRECT_URI", spotify_redirect_uri),
        ):
            if not value:
                missing.append(env_name)

        if missing:
            joined = ", ".join(sorted(missing))
            raise ValueError(f"Missing required environment variables: {joined}")

        application_id_raw = os.getenv("DISCORD_APPLICATION_ID")
        application_id = int(application_id_raw) if application_id_raw else None

        return cls(
            discord_token=discord_token or "",
            discord_application_id=application_id,
            database_path=database_path,
            schema_path=schema_path,
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
            log_format=os.getenv("LOG_FORMAT", "pretty").lower(),
            spotify_client_id=spotify_client_id or "",
            spotify_client_secret=spotify_client_secret or "",
            spotify_redirect_uri=spotify_redirect_uri or "",
            spotify_default_refresh_token=os.getenv("SPOTIFY_DEFAULT_REFRESH_TOKEN"),
            youtube_match_threshold=max(
                0.0, min(1.0, _as_float(os.getenv("YOUTUBE_MATCH_THRESHOLD"), 0.74))
            ),
            http_timeout_seconds=max(
                5, _as_int(os.getenv("HTTP_TIMEOUT_SECONDS"), 20)
            ),
            http_retry_attempts=max(1, _as_int(os.getenv("HTTP_RETRY_ATTEMPTS"), 4)),
            default_post_summaries=_as_bool(
                os.getenv("DEFAULT_POST_SUMMARIES"), default=True
            ),
            sync_history_max=max(10, _as_int(os.getenv("SYNC_HISTORY_MAX"), 1000)),
        )
