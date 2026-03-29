from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from .models import GuildSettings, SpotifyToken, UnmatchedItem, WatchedChannel


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _to_iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).isoformat()


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    if " " in text and "T" not in text:
        text = text.replace(" ", "T")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class Database:
    """SQLite persistence layer for guild settings and processing state."""

    def __init__(self, database_path: Path, schema_path: Path) -> None:
        self._database_path = database_path
        self._schema_path = schema_path
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        self._database_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self._database_path.as_posix())
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA foreign_keys = ON")
        await self._conn.execute("PRAGMA journal_mode = WAL")
        await self._conn.commit()
        await self._initialize_schema()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def _initialize_schema(self) -> None:
        conn = self._require_conn()
        schema_sql = self._schema_path.read_text(encoding="utf-8")
        async with self._lock:
            await conn.executescript(schema_sql)
            await conn.commit()
            await self._apply_migrations(conn)

    async def _apply_migrations(self, conn: aiosqlite.Connection) -> None:
        cursor = await conn.execute("SELECT MAX(version) FROM schema_migrations")
        row = await cursor.fetchone()
        current_version = row[0] if row and row[0] else 1

        if current_version < 2:
            await conn.execute(
                "ALTER TABLE guild_settings ADD COLUMN track_ttl_hours INTEGER"
            )
            await conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) "
                "VALUES (2, CURRENT_TIMESTAMP)"
            )
            await conn.commit()
            current_version = 2

        if current_version < 3:
            # Per-channel target playlist
            await conn.execute(
                "ALTER TABLE watched_channels ADD COLUMN target_playlist_id TEXT"
            )
            # Rebuild added_tracks with playlist_id in PK for per-playlist dedup
            await conn.execute(
                """
                CREATE TABLE added_tracks_v2 (
                    guild_id INTEGER NOT NULL,
                    playlist_id TEXT NOT NULL,
                    track_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    message_id INTEGER,
                    added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (guild_id, playlist_id, track_id),
                    FOREIGN KEY (guild_id) REFERENCES guild_settings (guild_id) ON DELETE CASCADE
                )
                """
            )
            await conn.execute(
                """
                INSERT INTO added_tracks_v2 (guild_id, playlist_id, track_id, source, message_id, added_at)
                SELECT at.guild_id, COALESCE(gs.target_playlist_id, ''), at.track_id, at.source, at.message_id, at.added_at
                FROM added_tracks at
                LEFT JOIN guild_settings gs ON at.guild_id = gs.guild_id
                """
            )
            await conn.execute("DROP TABLE added_tracks")
            await conn.execute("ALTER TABLE added_tracks_v2 RENAME TO added_tracks")
            await conn.execute(
                "CREATE INDEX idx_added_tracks_guild ON added_tracks (guild_id, playlist_id, added_at DESC)"
            )
            await conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) "
                "VALUES (3, CURRENT_TIMESTAMP)"
            )
            await conn.commit()

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database not connected")
        return self._conn

    async def ensure_guild(self, guild_id: int, default_post_summaries: bool) -> None:
        conn = self._require_conn()
        async with self._lock:
            await conn.execute(
                """
                INSERT OR IGNORE INTO guild_settings (guild_id, post_summaries)
                VALUES (?, ?)
                """,
                (guild_id, int(default_post_summaries)),
            )
            await conn.commit()

    async def get_guild_settings(self, guild_id: int) -> GuildSettings | None:
        conn = self._require_conn()
        async with self._lock:
            cursor = await conn.execute(
                """
                SELECT guild_id, target_playlist_id, paused, post_summaries,
                       playlist_synced_at, track_ttl_hours
                FROM guild_settings
                WHERE guild_id = ?
                """,
                (guild_id,),
            )
            row = await cursor.fetchone()

        if row is None:
            return None

        raw_ttl = row["track_ttl_hours"]
        return GuildSettings(
            guild_id=row["guild_id"],
            target_playlist_id=row["target_playlist_id"],
            paused=bool(row["paused"]),
            post_summaries=bool(row["post_summaries"]),
            playlist_synced_at=_parse_dt(row["playlist_synced_at"]),
            track_ttl_hours=int(raw_ttl) if raw_ttl is not None else None,
        )

    async def set_playlist(self, guild_id: int, playlist_id: str) -> None:
        conn = self._require_conn()
        now = _to_iso(_utcnow())
        async with self._lock:
            await conn.execute(
                """
                UPDATE guild_settings
                SET target_playlist_id = ?, updated_at = ?, playlist_synced_at = NULL
                WHERE guild_id = ?
                """,
                (playlist_id, now, guild_id),
            )
            await conn.commit()

    async def set_paused(self, guild_id: int, paused: bool) -> None:
        conn = self._require_conn()
        now = _to_iso(_utcnow())
        async with self._lock:
            await conn.execute(
                """
                UPDATE guild_settings
                SET paused = ?, updated_at = ?
                WHERE guild_id = ?
                """,
                (int(paused), now, guild_id),
            )
            await conn.commit()

    async def set_post_summaries(self, guild_id: int, enabled: bool) -> None:
        conn = self._require_conn()
        now = _to_iso(_utcnow())
        async with self._lock:
            await conn.execute(
                """
                UPDATE guild_settings
                SET post_summaries = ?, updated_at = ?
                WHERE guild_id = ?
                """,
                (int(enabled), now, guild_id),
            )
            await conn.commit()

    async def update_playlist_sync_time(self, guild_id: int, synced_at: datetime) -> None:
        conn = self._require_conn()
        now = _to_iso(_utcnow())
        sync_iso = _to_iso(synced_at)
        async with self._lock:
            await conn.execute(
                """
                UPDATE guild_settings
                SET playlist_synced_at = ?, updated_at = ?
                WHERE guild_id = ?
                """,
                (sync_iso, now, guild_id),
            )
            await conn.commit()

    async def add_watched_channel(
        self, guild_id: int, channel_id: int, target_playlist_id: str | None = None
    ) -> None:
        conn = self._require_conn()
        async with self._lock:
            await conn.execute(
                """
                INSERT INTO watched_channels (guild_id, channel_id, target_playlist_id)
                VALUES (?, ?, ?)
                ON CONFLICT(guild_id, channel_id) DO UPDATE SET
                    target_playlist_id = excluded.target_playlist_id
                """,
                (guild_id, channel_id, target_playlist_id),
            )
            await conn.commit()

    async def remove_watched_channel(self, guild_id: int, channel_id: int) -> bool:
        conn = self._require_conn()
        async with self._lock:
            cursor = await conn.execute(
                """
                DELETE FROM watched_channels
                WHERE guild_id = ? AND channel_id = ?
                """,
                (guild_id, channel_id),
            )
            await conn.commit()
            return cursor.rowcount > 0

    async def list_watched_channels(self, guild_id: int) -> list[WatchedChannel]:
        conn = self._require_conn()
        async with self._lock:
            cursor = await conn.execute(
                """
                SELECT guild_id, channel_id, target_playlist_id
                FROM watched_channels
                WHERE guild_id = ?
                ORDER BY channel_id ASC
                """,
                (guild_id,),
            )
            rows = await cursor.fetchall()
        return [
            WatchedChannel(
                guild_id=int(row["guild_id"]),
                channel_id=int(row["channel_id"]),
                target_playlist_id=row["target_playlist_id"],
            )
            for row in rows
        ]

    async def get_watched_channel_playlist(
        self, guild_id: int, channel_id: int
    ) -> str | None:
        conn = self._require_conn()
        async with self._lock:
            cursor = await conn.execute(
                """
                SELECT target_playlist_id
                FROM watched_channels
                WHERE guild_id = ? AND channel_id = ?
                LIMIT 1
                """,
                (guild_id, channel_id),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        return row["target_playlist_id"]

    async def resolve_target_playlist(
        self, guild_id: int, channel_id: int
    ) -> str | None:
        """Resolve playlist for a channel: per-channel override > guild default."""
        channel_playlist = await self.get_watched_channel_playlist(guild_id, channel_id)
        if channel_playlist:
            return channel_playlist
        settings = await self.get_guild_settings(guild_id)
        if settings:
            return settings.target_playlist_id
        return None

    async def is_watched_channel(self, guild_id: int, channel_id: int) -> bool:
        conn = self._require_conn()
        async with self._lock:
            cursor = await conn.execute(
                """
                SELECT 1
                FROM watched_channels
                WHERE guild_id = ? AND channel_id = ?
                LIMIT 1
                """,
                (guild_id, channel_id),
            )
            row = await cursor.fetchone()
        return row is not None

    async def is_message_processed(self, guild_id: int, message_id: int) -> bool:
        conn = self._require_conn()
        async with self._lock:
            cursor = await conn.execute(
                """
                SELECT 1
                FROM processed_messages
                WHERE guild_id = ? AND message_id = ?
                LIMIT 1
                """,
                (guild_id, message_id),
            )
            row = await cursor.fetchone()
        return row is not None

    async def mark_message_processed(
        self, guild_id: int, message_id: int, channel_id: int, status: str
    ) -> None:
        conn = self._require_conn()
        async with self._lock:
            await conn.execute(
                """
                INSERT OR IGNORE INTO processed_messages (guild_id, message_id, channel_id, status)
                VALUES (?, ?, ?, ?)
                """,
                (guild_id, message_id, channel_id, status),
            )
            await conn.commit()

    async def partition_tracks(
        self, guild_id: int, playlist_id: str, track_ids: list[str]
    ) -> tuple[list[str], list[str]]:
        if not track_ids:
            return [], []

        conn = self._require_conn()
        existing: set[str] = set()
        chunk_size = 900

        async with self._lock:
            for start in range(0, len(track_ids), chunk_size):
                chunk = track_ids[start : start + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                query = (
                    "SELECT track_id FROM added_tracks "
                    f"WHERE guild_id = ? AND playlist_id = ? AND track_id IN ({placeholders})"
                )
                params: list[Any] = [guild_id, playlist_id, *chunk]
                cursor = await conn.execute(query, params)
                rows = await cursor.fetchall()
                for row in rows:
                    existing.add(str(row["track_id"]))

        new_tracks = [track_id for track_id in track_ids if track_id not in existing]
        existing_tracks = [track_id for track_id in track_ids if track_id in existing]
        return new_tracks, existing_tracks

    async def insert_added_tracks(
        self, guild_id: int, playlist_id: str, track_ids: list[str], source: str, message_id: int | None
    ) -> int:
        if not track_ids:
            return 0

        conn = self._require_conn()
        inserted = 0
        async with self._lock:
            for track_id in track_ids:
                cursor = await conn.execute(
                    """
                    INSERT OR IGNORE INTO added_tracks (guild_id, playlist_id, track_id, source, message_id)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (guild_id, playlist_id, track_id, source, message_id),
                )
                if cursor.rowcount > 0:
                    inserted += 1
            await conn.commit()
        return inserted

    async def get_spotify_token(self, guild_id: int) -> SpotifyToken | None:
        conn = self._require_conn()
        async with self._lock:
            cursor = await conn.execute(
                """
                SELECT guild_id, access_token, refresh_token, token_type, scope, expires_at
                FROM spotify_tokens
                WHERE guild_id = ?
                """,
                (guild_id,),
            )
            row = await cursor.fetchone()

        if row is None:
            return None

        return SpotifyToken(
            guild_id=row["guild_id"],
            access_token=row["access_token"],
            refresh_token=row["refresh_token"],
            token_type=row["token_type"],
            scope=row["scope"],
            expires_at=_parse_dt(row["expires_at"]) or _utcnow(),
        )

    async def create_spotify_auth_state(
        self, state: str, guild_id: int, user_id: int, expires_at: datetime
    ) -> None:
        conn = self._require_conn()
        async with self._lock:
            await conn.execute(
                """
                INSERT OR REPLACE INTO spotify_auth_states (state, guild_id, user_id, expires_at)
                VALUES (?, ?, ?, ?)
                """,
                (state, guild_id, user_id, _to_iso(expires_at)),
            )
            await conn.commit()

    async def consume_spotify_auth_state(
        self, state: str, guild_id: int, user_id: int
    ) -> tuple[bool, str]:
        conn = self._require_conn()
        async with self._lock:
            cursor = await conn.execute(
                """
                SELECT guild_id, user_id, expires_at
                FROM spotify_auth_states
                WHERE state = ?
                LIMIT 1
                """,
                (state,),
            )
            row = await cursor.fetchone()
            if row is None:
                return False, "state_not_found"
            if int(row["guild_id"]) != guild_id:
                return False, "state_guild_mismatch"
            if int(row["user_id"]) != user_id:
                return False, "state_user_mismatch"
            expires_at = _parse_dt(row["expires_at"])
            if expires_at is None or expires_at < _utcnow():
                await conn.execute(
                    "DELETE FROM spotify_auth_states WHERE state = ?",
                    (state,),
                )
                await conn.commit()
                return False, "state_expired"

            await conn.execute(
                "DELETE FROM spotify_auth_states WHERE state = ?",
                (state,),
            )
            await conn.commit()
            return True, "ok"

    async def save_spotify_token(
        self,
        guild_id: int,
        access_token: str,
        refresh_token: str,
        token_type: str,
        expires_at: datetime,
        scope: str | None,
    ) -> None:
        conn = self._require_conn()
        now = _to_iso(_utcnow())
        expires_iso = _to_iso(expires_at)
        async with self._lock:
            await conn.execute(
                """
                INSERT INTO spotify_tokens (
                    guild_id, access_token, refresh_token, token_type, scope, expires_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    access_token = excluded.access_token,
                    refresh_token = excluded.refresh_token,
                    token_type = excluded.token_type,
                    scope = excluded.scope,
                    expires_at = excluded.expires_at,
                    updated_at = excluded.updated_at
                """,
                (
                    guild_id,
                    access_token,
                    refresh_token,
                    token_type,
                    scope,
                    expires_iso,
                    now,
                ),
            )
            await conn.commit()

    async def create_unmatched_item(
        self,
        guild_id: int,
        channel_id: int | None,
        message_id: int | None,
        source_url: str,
        youtube_video_id: str | None,
        youtube_title: str | None,
        youtube_channel: str | None,
        candidate_track_id: str | None,
        candidate_name: str | None,
        candidate_artist: str | None,
        confidence: float | None,
        reason: str,
    ) -> int:
        conn = self._require_conn()
        async with self._lock:
            cursor = await conn.execute(
                """
                INSERT INTO unmatched_items (
                    guild_id,
                    channel_id,
                    message_id,
                    source_url,
                    youtube_video_id,
                    youtube_title,
                    youtube_channel,
                    candidate_track_id,
                    candidate_name,
                    candidate_artist,
                    confidence,
                    reason
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    guild_id,
                    channel_id,
                    message_id,
                    source_url,
                    youtube_video_id,
                    youtube_title,
                    youtube_channel,
                    candidate_track_id,
                    candidate_name,
                    candidate_artist,
                    confidence,
                    reason,
                ),
            )
            await conn.commit()
            return int(cursor.lastrowid)

    async def list_unmatched_items(
        self, guild_id: int, status: str = "pending", limit: int = 10
    ) -> list[UnmatchedItem]:
        conn = self._require_conn()
        async with self._lock:
            cursor = await conn.execute(
                """
                SELECT *
                FROM unmatched_items
                WHERE guild_id = ? AND status = ?
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (guild_id, status, limit),
            )
            rows = await cursor.fetchall()

        return [self._unmatched_from_row(row) for row in rows]

    async def get_unmatched_item(
        self, guild_id: int, unmatched_id: int
    ) -> UnmatchedItem | None:
        conn = self._require_conn()
        async with self._lock:
            cursor = await conn.execute(
                """
                SELECT *
                FROM unmatched_items
                WHERE guild_id = ? AND id = ?
                LIMIT 1
                """,
                (guild_id, unmatched_id),
            )
            row = await cursor.fetchone()

        if row is None:
            return None
        return self._unmatched_from_row(row)

    async def set_unmatched_status(
        self,
        guild_id: int,
        unmatched_id: int,
        status: str,
        reviewed_by: int | None,
    ) -> bool:
        conn = self._require_conn()
        reviewed_at = _to_iso(_utcnow())
        async with self._lock:
            cursor = await conn.execute(
                """
                UPDATE unmatched_items
                SET status = ?, reviewed_at = ?, reviewed_by = ?
                WHERE guild_id = ? AND id = ?
                """,
                (status, reviewed_at, reviewed_by, guild_id, unmatched_id),
            )
            await conn.commit()
            return cursor.rowcount > 0

    async def add_audit_log(
        self,
        guild_id: int,
        actor_user_id: int | None,
        action: str,
        details: dict[str, Any] | str | None = None,
    ) -> None:
        payload: str | None = None
        if isinstance(details, dict):
            payload = json.dumps(details, ensure_ascii=True, separators=(",", ":"))
        elif isinstance(details, str):
            payload = details

        conn = self._require_conn()
        async with self._lock:
            await conn.execute(
                """
                INSERT INTO audit_logs (guild_id, actor_user_id, action, details)
                VALUES (?, ?, ?, ?)
                """,
                (guild_id, actor_user_id, action, payload),
            )
            await conn.commit()

    async def get_status_counters(self, guild_id: int) -> dict[str, int]:
        conn = self._require_conn()
        async with self._lock:
            cursor = await conn.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM watched_channels WHERE guild_id = ?) AS watched_channels,
                    (SELECT COUNT(*) FROM processed_messages WHERE guild_id = ?) AS processed_messages,
                    (SELECT COUNT(*) FROM added_tracks WHERE guild_id = ?) AS added_tracks,
                    (SELECT COUNT(*) FROM unmatched_items WHERE guild_id = ? AND status = 'pending') AS pending_unmatched
                """,
                (guild_id, guild_id, guild_id, guild_id),
            )
            row = await cursor.fetchone()

        return {
            "watched_channels": int(row["watched_channels"]),
            "processed_messages": int(row["processed_messages"]),
            "added_tracks": int(row["added_tracks"]),
            "pending_unmatched": int(row["pending_unmatched"]),
        }

    async def set_track_ttl(self, guild_id: int, hours: int | None) -> None:
        conn = self._require_conn()
        now = _to_iso(_utcnow())
        async with self._lock:
            await conn.execute(
                """
                UPDATE guild_settings
                SET track_ttl_hours = ?, updated_at = ?
                WHERE guild_id = ?
                """,
                (hours, now, guild_id),
            )
            await conn.commit()

    async def get_expired_track_ids(
        self, guild_id: int, ttl_hours: int
    ) -> list[tuple[str, str]]:
        """Return (playlist_id, track_id) pairs for expired tracks."""
        conn = self._require_conn()
        cutoff = _to_iso(_utcnow() - timedelta(hours=ttl_hours))
        async with self._lock:
            cursor = await conn.execute(
                """
                SELECT playlist_id, track_id
                FROM added_tracks
                WHERE guild_id = ? AND added_at < ?
                ORDER BY added_at ASC
                """,
                (guild_id, cutoff),
            )
            rows = await cursor.fetchall()
        return [(str(row["playlist_id"]), str(row["track_id"])) for row in rows]

    async def delete_tracks(
        self, guild_id: int, playlist_id: str, track_ids: list[str]
    ) -> int:
        if not track_ids:
            return 0
        conn = self._require_conn()
        deleted = 0
        chunk_size = 900
        async with self._lock:
            for start in range(0, len(track_ids), chunk_size):
                chunk = track_ids[start : start + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                cursor = await conn.execute(
                    f"DELETE FROM added_tracks WHERE guild_id = ? AND playlist_id = ? AND track_id IN ({placeholders})",
                    [guild_id, playlist_id, *chunk],
                )
                deleted += cursor.rowcount
            await conn.commit()
        return deleted

    async def get_all_guild_ids(self) -> list[int]:
        conn = self._require_conn()
        async with self._lock:
            cursor = await conn.execute("SELECT guild_id FROM guild_settings")
            rows = await cursor.fetchall()
        return [int(row["guild_id"]) for row in rows]

    def _unmatched_from_row(self, row: aiosqlite.Row) -> UnmatchedItem:
        return UnmatchedItem(
            unmatched_id=row["id"],
            guild_id=row["guild_id"],
            channel_id=row["channel_id"],
            message_id=row["message_id"],
            source_url=row["source_url"],
            youtube_video_id=row["youtube_video_id"],
            youtube_title=row["youtube_title"],
            youtube_channel=row["youtube_channel"],
            candidate_track_id=row["candidate_track_id"],
            candidate_name=row["candidate_name"],
            candidate_artist=row["candidate_artist"],
            confidence=row["confidence"],
            reason=row["reason"],
            status=row["status"],
            created_at=_parse_dt(row["created_at"]) or _utcnow(),
            reviewed_at=_parse_dt(row["reviewed_at"]),
            reviewed_by=row["reviewed_by"],
        )
