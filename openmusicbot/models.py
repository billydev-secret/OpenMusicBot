from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum


class LinkType(str, Enum):
    SPOTIFY_TRACK = "spotify_track"
    SPOTIFY_ALBUM = "spotify_album"
    SPOTIFY_PLAYLIST = "spotify_playlist"
    YOUTUBE_VIDEO = "youtube_video"


@dataclass(frozen=True, slots=True)
class ParsedLink:
    raw_url: str
    link_type: LinkType
    item_id: str


@dataclass(frozen=True, slots=True)
class SpotifyTrack:
    track_id: str
    name: str
    artists: list[str]
    url: str | None = None


@dataclass(frozen=True, slots=True)
class YouTubeMetadata:
    video_id: str
    title: str
    channel_name: str | None
    source_url: str


@dataclass(frozen=True, slots=True)
class MatchCandidate:
    track: SpotifyTrack
    confidence: float
    reason: str


@dataclass(frozen=True, slots=True)
class MatchDecision:
    cleaned_title: str
    artist_hint: str | None
    threshold: float
    best_candidate: MatchCandidate | None = None

    @property
    def is_confident(self) -> bool:
        return bool(
            self.best_candidate and self.best_candidate.confidence >= self.threshold
        )


@dataclass(frozen=True, slots=True)
class WatchedChannel:
    guild_id: int
    channel_id: int
    target_playlist_id: str | None


@dataclass(frozen=True, slots=True)
class GuildSettings:
    guild_id: int
    target_playlist_id: str | None
    paused: bool
    post_summaries: bool
    playlist_synced_at: datetime | None
    track_ttl_hours: int | None


@dataclass(frozen=True, slots=True)
class SpotifyToken:
    guild_id: int
    access_token: str
    refresh_token: str
    token_type: str
    scope: str | None
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class UnmatchedItem:
    unmatched_id: int
    guild_id: int
    channel_id: int | None
    message_id: int | None
    source_url: str
    youtube_video_id: str | None
    youtube_title: str | None
    youtube_channel: str | None
    candidate_track_id: str | None
    candidate_name: str | None
    candidate_artist: str | None
    confidence: float | None
    reason: str
    status: str
    created_at: datetime
    reviewed_at: datetime | None
    reviewed_by: int | None


@dataclass(slots=True)
class ProcessingSummary:
    links_found: int = 0
    added_count: int = 0
    duplicate_count: int = 0
    unmatched_count: int = 0
    skipped_count: int = 0
    error_count: int = 0
    added_track_ids: list[str] = field(default_factory=list)
    unmatched_ids: list[int] = field(default_factory=list)
    error_details: list[str] = field(default_factory=list)

    def merge(self, other: "ProcessingSummary") -> None:
        self.links_found += other.links_found
        self.added_count += other.added_count
        self.duplicate_count += other.duplicate_count
        self.unmatched_count += other.unmatched_count
        self.skipped_count += other.skipped_count
        self.error_count += other.error_count
        self.added_track_ids.extend(other.added_track_ids)
        self.unmatched_ids.extend(other.unmatched_ids)
        self.error_details.extend(other.error_details)

    def has_activity(self) -> bool:
        return any(
            (
                self.added_count,
                self.duplicate_count,
                self.unmatched_count,
                self.error_count,
            )
        )

    def to_channel_message(self) -> str:
        parts: list[str] = []
        parts.append(f"Added {self.added_count} track(s)")
        if self.duplicate_count:
            parts.append(f"skipped {self.duplicate_count} duplicate(s)")
        if self.unmatched_count:
            parts.append(f"{self.unmatched_count} need review")
        if self.error_count:
            parts.append(f"{self.error_count} failed")
        msg = ", ".join(parts) + "."
        if self.error_details:
            msg += "\n" + "\n".join(f"⚠ {d}" for d in self.error_details)
        return msg

