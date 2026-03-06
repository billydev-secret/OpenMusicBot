from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Iterable

from .models import MatchCandidate, MatchDecision, SpotifyTrack, YouTubeMetadata

NOISE_PATTERNS = (
    r"\bofficial\s+video\b",
    r"\bofficial\s+music\s+video\b",
    r"\bofficial\s+audio\b",
    r"\blyrics?\b",
    r"\baudio\b",
    r"\bvisualizer\b",
    r"\b4k\b",
    r"\b8k\b",
    r"\bhd\b",
    r"\blive\b",
    r"\bremaster(?:ed)?\b",
    r"\bsped\s*up\b",
    r"\bslowed(?:\s+and\s+reverb)?\b",
    r"\bexplicit\b",
    r"\bclean\b",
    r"\bvideo\s+clip\b",
)

NOISE_REGEX = re.compile("|".join(NOISE_PATTERNS), re.IGNORECASE)
BRACKETED_REGEX = re.compile(r"\[[^\]]+\]|\([^)]+\)")
WHITESPACE_REGEX = re.compile(r"\s+")


def normalize_text(text: str) -> str:
    lowered = text.lower()
    collapsed = re.sub(r"[^a-z0-9\s]", " ", lowered)
    return WHITESPACE_REGEX.sub(" ", collapsed).strip()


def clean_youtube_title(title: str) -> str:
    cleaned = BRACKETED_REGEX.sub(" ", title)
    cleaned = NOISE_REGEX.sub(" ", cleaned)
    cleaned = cleaned.replace("|", " ").replace("_", " ")
    cleaned = WHITESPACE_REGEX.sub(" ", cleaned).strip(" -")
    return cleaned or title.strip()


def infer_artist_and_title(
    cleaned_title: str, channel_name: str | None
) -> tuple[str | None, str]:
    """Try to infer artist + song title from YouTube metadata."""

    if " - " in cleaned_title:
        artist_part, title_part = cleaned_title.split(" - ", maxsplit=1)
        artist_hint = normalize_text(artist_part)
        if artist_hint:
            return artist_part.strip(), title_part.strip()

    if " by " in cleaned_title.lower():
        title_part, artist_part = re.split(
            r"\s+by\s+", cleaned_title, maxsplit=1, flags=re.IGNORECASE
        )
        if artist_part.strip() and title_part.strip():
            return artist_part.strip(), title_part.strip()

    if channel_name:
        artist_hint = channel_name.replace(" - Topic", "").strip()
        if artist_hint:
            return artist_hint, cleaned_title.strip()

    return None, cleaned_title.strip()


def score_candidate(
    song_title: str, artist_hint: str | None, candidate: SpotifyTrack
) -> tuple[float, str]:
    """Compute confidence score between inferred YouTube metadata and Spotify track."""

    normalized_song = normalize_text(song_title)
    candidate_title = normalize_text(candidate.name)

    title_score = _similarity(normalized_song, candidate_title)
    artist_score = 0.5
    reason = "title-only"

    if artist_hint:
        normalized_artist = normalize_text(artist_hint)
        best_artist_score = 0.0
        for artist_name in candidate.artists:
            best_artist_score = max(
                best_artist_score, _similarity(normalized_artist, normalize_text(artist_name))
            )
        artist_score = best_artist_score
        reason = "title+artist"

    score = (0.72 * title_score) + (0.28 * artist_score)

    if normalized_song and normalized_song in candidate_title:
        score += 0.06
        reason = f"{reason}+substring"

    penalty = _mismatch_penalty(song_title, candidate.name)
    score -= penalty
    score = max(0.0, min(1.0, score))
    return score, reason


def select_best_match(
    metadata: YouTubeMetadata, candidates: Iterable[SpotifyTrack], threshold: float
) -> MatchDecision:
    cleaned_title = clean_youtube_title(metadata.title)
    artist_hint, inferred_song_title = infer_artist_and_title(
        cleaned_title, metadata.channel_name
    )

    best: MatchCandidate | None = None
    for track in candidates:
        confidence, reason = score_candidate(inferred_song_title, artist_hint, track)
        if best is None or confidence > best.confidence:
            best = MatchCandidate(track=track, confidence=confidence, reason=reason)

    return MatchDecision(
        cleaned_title=cleaned_title,
        artist_hint=artist_hint,
        threshold=threshold,
        best_candidate=best,
    )


def _similarity(left: str, right: str) -> float:
    if not left or not right:
        return 0.0
    return SequenceMatcher(None, left, right).ratio()


def _mismatch_penalty(youtube_title: str, spotify_title: str) -> float:
    yt_norm = normalize_text(youtube_title)
    sp_norm = normalize_text(spotify_title)
    penalty = 0.0

    for marker, cost in (("live", 0.08), ("remaster", 0.07), ("acoustic", 0.07)):
        yt_has = marker in yt_norm
        sp_has = marker in sp_norm
        if yt_has != sp_has:
            penalty += cost

    return penalty

