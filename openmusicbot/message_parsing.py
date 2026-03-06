from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

from .models import LinkType, ParsedLink

URL_PATTERN = re.compile(r"https?://[^\s<>()]+", re.IGNORECASE)
SPOTIFY_PATH_PATTERN = re.compile(
    r"^/(track|album|playlist)/([A-Za-z0-9]+)$", re.IGNORECASE
)
SPOTIFY_URI_PATTERN = re.compile(
    r"^spotify:(track|album|playlist):([A-Za-z0-9]+)$", re.IGNORECASE
)
YOUTUBE_SHORT_PATTERN = re.compile(r"^/([A-Za-z0-9_-]{11})$")
YOUTUBE_SHORTS_PATTERN = re.compile(r"^/shorts/([A-Za-z0-9_-]{11})$")

_TRAILING_PUNCTUATION = ".,!?:;)]}>\"'"


def _clean_token(token: str) -> str:
    return token.rstrip(_TRAILING_PUNCTUATION)


def parse_spotify_url(url: str) -> ParsedLink | None:
    """Parse Spotify track/album/playlist URLs and URIs."""

    raw = _clean_token(url.strip())
    uri_match = SPOTIFY_URI_PATTERN.match(raw)
    if uri_match:
        kind, item_id = uri_match.groups()
        return ParsedLink(raw_url=raw, link_type=_spotify_kind(kind), item_id=item_id)

    parsed = urlparse(raw)
    if parsed.netloc.lower() not in {"open.spotify.com"}:
        return None

    match = SPOTIFY_PATH_PATTERN.match(parsed.path)
    if not match:
        return None

    kind, item_id = match.groups()
    return ParsedLink(raw_url=raw, link_type=_spotify_kind(kind), item_id=item_id)


def parse_spotify_playlist_id(url: str) -> str | None:
    parsed = parse_spotify_url(url)
    if not parsed or parsed.link_type is not LinkType.SPOTIFY_PLAYLIST:
        return None
    return parsed.item_id


def parse_youtube_url(url: str) -> ParsedLink | None:
    """Parse standard YouTube, Shorts, and youtu.be links."""

    raw = _clean_token(url.strip())
    parsed = urlparse(raw)
    host = parsed.netloc.lower()

    if host in {"youtu.be", "www.youtu.be"}:
        match = YOUTUBE_SHORT_PATTERN.match(parsed.path)
        if match:
            return ParsedLink(
                raw_url=raw,
                link_type=LinkType.YOUTUBE_VIDEO,
                item_id=match.group(1),
            )
        return None

    if host not in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
        return None

    if parsed.path == "/watch":
        query = parse_qs(parsed.query)
        video_ids = query.get("v")
        if not video_ids:
            return None
        video_id = video_ids[0]
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            return ParsedLink(
                raw_url=raw, link_type=LinkType.YOUTUBE_VIDEO, item_id=video_id
            )
        return None

    shorts_match = YOUTUBE_SHORTS_PATTERN.match(parsed.path)
    if shorts_match:
        return ParsedLink(
            raw_url=raw,
            link_type=LinkType.YOUTUBE_VIDEO,
            item_id=shorts_match.group(1),
        )

    return None


def extract_links(content: str) -> list[ParsedLink]:
    """Extract all supported links from message content."""

    extracted: list[ParsedLink] = []
    seen: set[tuple[LinkType, str]] = set()

    for token in URL_PATTERN.findall(content):
        parsed = parse_spotify_url(token) or parse_youtube_url(token)
        if not parsed:
            continue
        key = (parsed.link_type, parsed.item_id)
        if key in seen:
            continue
        seen.add(key)
        extracted.append(parsed)

    return extracted


def _spotify_kind(kind: str) -> LinkType:
    if kind.lower() == "track":
        return LinkType.SPOTIFY_TRACK
    if kind.lower() == "album":
        return LinkType.SPOTIFY_ALBUM
    return LinkType.SPOTIFY_PLAYLIST

