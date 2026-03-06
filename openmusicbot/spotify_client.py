from __future__ import annotations

import asyncio
import base64
import logging
import random
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode

import aiohttp

from .config import Settings
from .database import Database
from .models import SpotifyToken, SpotifyTrack

SPOTIFY_API_BASE = "https://api.spotify.com/v1"
SPOTIFY_ACCOUNTS_BASE = "https://accounts.spotify.com"
SPOTIFY_AUTH_SCOPES = (
    "playlist-read-private",
    "playlist-read-collaborative",
    "playlist-modify-private",
    "playlist-modify-public",
)


class SpotifyClientError(RuntimeError):
    """Base Spotify API error."""


class SpotifyAuthError(SpotifyClientError):
    """Spotify OAuth refresh/token errors."""


class SpotifyClient:
    """Async Spotify Web API client using OAuth refresh tokens."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        database: Database,
        settings: Settings,
    ) -> None:
        self._session = session
        self._db = database
        self._settings = settings
        self._logger = logging.getLogger("openmusicbot.spotify")
        self._timeout = aiohttp.ClientTimeout(total=settings.http_timeout_seconds)

    async def get_playlist_metadata(self, guild_id: int, playlist_id: str) -> dict[str, Any]:
        fields = "id,name,public,owner(display_name,id),tracks(total),external_urls(spotify)"
        payload = await self._api_request(
            guild_id,
            "GET",
            f"/playlists/{playlist_id}",
            params={"fields": fields},
        )
        self._logger.info(
            "Fetched playlist metadata",
            extra={"guild_id": guild_id, "playlist_id": playlist_id},
        )
        return payload

    def build_authorize_url(self, state: str, show_dialog: bool = True) -> str:
        params = {
            "client_id": self._settings.spotify_client_id,
            "response_type": "code",
            "redirect_uri": self._settings.spotify_redirect_uri,
            "scope": " ".join(SPOTIFY_AUTH_SCOPES),
            "state": state,
            "show_dialog": "true" if show_dialog else "false",
        }
        self._logger.info("Built Spotify authorize URL")
        return f"{SPOTIFY_ACCOUNTS_BASE}/authorize?{urlencode(params)}"

    async def exchange_authorization_code(
        self, code: str
    ) -> tuple[str, str, str, datetime, str | None]:
        self._logger.info("Exchanging Spotify authorization code")
        auth_value = base64.b64encode(
            f"{self._settings.spotify_client_id}:{self._settings.spotify_client_secret}".encode(
                "utf-8"
            )
        ).decode("ascii")
        headers = {
            "Authorization": f"Basic {auth_value}",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self._settings.spotify_redirect_uri,
        }

        for attempt in range(self._settings.http_retry_attempts):
            try:
                async with self._session.post(
                    f"{SPOTIFY_ACCOUNTS_BASE}/api/token",
                    data=data,
                    headers=headers,
                    timeout=self._timeout,
                ) as response:
                    if response.status == 429:
                        wait = float(response.headers.get("Retry-After", "1"))
                        await asyncio.sleep(wait + random.uniform(0.0, 0.25))
                        continue
                    if response.status >= 500 and attempt < self._settings.http_retry_attempts - 1:
                        backoff = (2**attempt) + random.uniform(0.0, 0.3)
                        await asyncio.sleep(backoff)
                        continue
                    if response.status >= 400:
                        body = (await response.text())[:500]
                        raise SpotifyAuthError(
                            f"Spotify code exchange failed ({response.status}): {body}"
                        )

                    payload = await response.json()
                    access_token = payload.get("access_token")
                    refresh_token = payload.get("refresh_token")
                    token_type = str(payload.get("token_type", "Bearer"))
                    expires_in = int(payload.get("expires_in", 3600))
                    scope = payload.get("scope")

                    if not isinstance(access_token, str) or not access_token:
                        raise SpotifyAuthError(
                            "Spotify code exchange response missing access_token"
                        )
                    if not isinstance(refresh_token, str) or not refresh_token:
                        raise SpotifyAuthError(
                            "Spotify code exchange response missing refresh_token"
                        )
                    expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
                    self._logger.info(
                        "Spotify authorization code exchange successful",
                        extra={
                            "token_type": token_type,
                            "scope": scope if isinstance(scope, str) else None,
                        },
                    )
                    return access_token, refresh_token, token_type, expires_at, (
                        scope if isinstance(scope, str) else None
                    )
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if attempt >= self._settings.http_retry_attempts - 1:
                    raise SpotifyAuthError("Spotify code exchange failed after retries") from exc
                backoff = (2**attempt) + random.uniform(0.0, 0.3)
                await asyncio.sleep(backoff)

        raise SpotifyAuthError("Spotify code exchange retries exhausted")

    async def get_track(self, guild_id: int, track_id: str) -> SpotifyTrack:
        payload = await self._api_request(guild_id, "GET", f"/tracks/{track_id}")
        parsed = self._parse_track(payload)
        if parsed is None:
            raise SpotifyClientError(f"Unable to parse Spotify track: {track_id}")
        return parsed

    async def search_tracks(
        self, guild_id: int, query: str, limit: int = 5
    ) -> list[SpotifyTrack]:
        payload = await self._api_request(
            guild_id,
            "GET",
            "/search",
            params={"q": query, "type": "track", "limit": str(limit)},
        )
        tracks = payload.get("tracks", {}).get("items", [])
        parsed: list[SpotifyTrack] = []
        for track_payload in tracks:
            track = self._parse_track(track_payload)
            if track:
                parsed.append(track)
        self._logger.info(
            "Spotify track search complete",
            extra={
                "guild_id": guild_id,
                "query": query,
                "limit": limit,
                "result_count": len(parsed),
            },
        )
        return parsed

    async def get_album_track_ids(self, guild_id: int, album_id: str) -> list[str]:
        endpoint: str | None = f"/albums/{album_id}/tracks"
        params: dict[str, str] | None = {"limit": "50"}
        track_ids: list[str] = []

        while endpoint:
            payload = await self._api_request(
                guild_id, "GET", endpoint, params=params
            )
            for item in payload.get("items", []):
                track_id = item.get("id")
                if isinstance(track_id, str):
                    track_ids.append(track_id)

            endpoint = payload.get("next")
            params = None

        self._logger.info(
            "Fetched album track IDs",
            extra={"guild_id": guild_id, "album_id": album_id, "track_count": len(track_ids)},
        )
        return track_ids

    async def get_playlist_track_ids(self, guild_id: int, playlist_id: str) -> list[str]:
        """Read playlist items using the `/playlists/{id}/items` endpoint."""

        endpoint: str | None = f"/playlists/{playlist_id}/items"
        params: dict[str, str] | None = {
            "limit": "100",
            "fields": "next,items(track(id,type,is_local))",
        }
        track_ids: list[str] = []

        while endpoint:
            payload = await self._api_request(
                guild_id, "GET", endpoint, params=params
            )
            for item in payload.get("items", []):
                track = item.get("track")
                if not isinstance(track, dict):
                    continue
                if track.get("type") != "track":
                    continue
                if track.get("is_local") is True:
                    continue
                track_id = track.get("id")
                if isinstance(track_id, str):
                    track_ids.append(track_id)

            endpoint = payload.get("next")
            params = None

        self._logger.info(
            "Fetched playlist track IDs",
            extra={
                "guild_id": guild_id,
                "playlist_id": playlist_id,
                "track_count": len(track_ids),
            },
        )
        return track_ids

    async def add_tracks_to_playlist(
        self, guild_id: int, playlist_id: str, track_ids: list[str]
    ) -> int:
        """Add tracks via `/playlists/{id}/items` in chunks of 100 URIs."""

        if not track_ids:
            return 0

        self._logger.info(
            "Adding tracks to playlist",
            extra={
                "guild_id": guild_id,
                "playlist_id": playlist_id,
                "track_count": len(track_ids),
            },
        )
        total_added = 0
        for index in range(0, len(track_ids), 100):
            chunk = track_ids[index : index + 100]
            uris = [f"spotify:track:{track_id}" for track_id in chunk]
            await self._api_request(
                guild_id,
                "POST",
                f"/playlists/{playlist_id}/items",
                json_body={"uris": uris},
            )
            total_added += len(chunk)
        self._logger.info(
            "Added tracks to playlist",
            extra={
                "guild_id": guild_id,
                "playlist_id": playlist_id,
                "added_count": total_added,
            },
        )
        return total_added

    async def _api_request(
        self,
        guild_id: int,
        method: str,
        path_or_url: str,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        refreshed_after_unauthorized = False
        token = await self._get_valid_access_token(guild_id, force_refresh=False)

        for attempt in range(self._settings.http_retry_attempts):
            url = (
                path_or_url
                if path_or_url.startswith("https://")
                else f"{SPOTIFY_API_BASE}{path_or_url}"
            )
            headers = {"Authorization": f"Bearer {token}"}

            try:
                async with self._session.request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                    json=json_body,
                    timeout=self._timeout,
                ) as response:
                    if response.status == 401 and not refreshed_after_unauthorized:
                        self._logger.info(
                            "Spotify API request unauthorized, forcing token refresh",
                            extra={"guild_id": guild_id, "method": method},
                        )
                        token = await self._get_valid_access_token(
                            guild_id, force_refresh=True
                        )
                        refreshed_after_unauthorized = True
                        continue

                    if response.status == 429:
                        wait = float(response.headers.get("Retry-After", "1"))
                        self._logger.info(
                            "Spotify API rate limited",
                            extra={
                                "guild_id": guild_id,
                                "method": method,
                                "retry_after_seconds": wait,
                            },
                        )
                        await asyncio.sleep(wait + random.uniform(0.0, 0.25))
                        continue

                    if response.status >= 500 and attempt < self._settings.http_retry_attempts - 1:
                        backoff = (2**attempt) + random.uniform(0.0, 0.3)
                        await asyncio.sleep(backoff)
                        continue

                    if response.status >= 400:
                        body = (await response.text())[:500]
                        raise SpotifyClientError(
                            f"Spotify API error {response.status} for {method} {url}: {body}"
                        )

                    if response.status == 204:
                        return {}

                    return await response.json()
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if attempt >= self._settings.http_retry_attempts - 1:
                    raise SpotifyClientError(
                        f"Spotify request failed after retries: {method} {path_or_url}"
                    ) from exc
                backoff = (2**attempt) + random.uniform(0.0, 0.3)
                await asyncio.sleep(backoff)

        raise SpotifyClientError(f"Spotify request retries exhausted: {method} {path_or_url}")

    async def _get_valid_access_token(self, guild_id: int, force_refresh: bool) -> str:
        token = await self._db.get_spotify_token(guild_id)
        if token is None:
            default_refresh = self._settings.spotify_default_refresh_token
            if not default_refresh:
                raise SpotifyAuthError(
                    "Spotify OAuth token missing for this guild. "
                    "Set SPOTIFY_DEFAULT_REFRESH_TOKEN, run /spotify auth_url and /spotify auth_finish, "
                    "or insert a token record."
                )
            self._logger.info(
                "No guild Spotify token found, initializing from default refresh token",
                extra={"guild_id": guild_id},
            )
            await self._db.save_spotify_token(
                guild_id=guild_id,
                access_token="",
                refresh_token=default_refresh,
                token_type="Bearer",
                expires_at=datetime.now(timezone.utc) - timedelta(seconds=60),
                scope=None,
            )
            token = await self._db.get_spotify_token(guild_id)
            if token is None:
                raise SpotifyAuthError("Failed to initialize Spotify token record")

        should_refresh = force_refresh or self._is_expiring(token.expires_at) or not token.access_token
        if should_refresh:
            self._logger.info(
                "Refreshing Spotify access token",
                extra={"guild_id": guild_id, "forced": force_refresh},
            )
            token = await self._refresh_access_token(guild_id, token)
        return token.access_token

    @staticmethod
    def _is_expiring(expires_at: datetime, margin_seconds: int = 60) -> bool:
        return expires_at <= datetime.now(timezone.utc) + timedelta(seconds=margin_seconds)

    async def _refresh_access_token(
        self, guild_id: int, token: SpotifyToken
    ) -> SpotifyToken:
        auth_value = base64.b64encode(
            f"{self._settings.spotify_client_id}:{self._settings.spotify_client_secret}".encode(
                "utf-8"
            )
        ).decode("ascii")
        headers = {
            "Authorization": f"Basic {auth_value}",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        data = {
            "grant_type": "refresh_token",
            "refresh_token": token.refresh_token,
        }

        for attempt in range(self._settings.http_retry_attempts):
            try:
                async with self._session.post(
                    f"{SPOTIFY_ACCOUNTS_BASE}/api/token",
                    data=data,
                    headers=headers,
                    timeout=self._timeout,
                ) as response:
                    if response.status == 429:
                        wait = float(response.headers.get("Retry-After", "1"))
                        await asyncio.sleep(wait + random.uniform(0.0, 0.25))
                        continue
                    if response.status >= 500 and attempt < self._settings.http_retry_attempts - 1:
                        backoff = (2**attempt) + random.uniform(0.0, 0.3)
                        await asyncio.sleep(backoff)
                        continue
                    if response.status >= 400:
                        body = (await response.text())[:500]
                        raise SpotifyAuthError(
                            f"Spotify token refresh failed ({response.status}): {body}"
                        )

                    payload = await response.json()
                    access_token = payload.get("access_token")
                    expires_in = int(payload.get("expires_in", 3600))
                    token_type = str(payload.get("token_type", "Bearer"))
                    scope = payload.get("scope") or token.scope
                    refresh_token = payload.get("refresh_token", token.refresh_token)

                    if not isinstance(access_token, str) or not access_token:
                        raise SpotifyAuthError("Spotify refresh response missing access_token")

                    expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
                    await self._db.save_spotify_token(
                        guild_id=guild_id,
                        access_token=access_token,
                        refresh_token=str(refresh_token),
                        token_type=token_type,
                        expires_at=expires_at,
                        scope=scope if isinstance(scope, str) else None,
                    )
                    updated = await self._db.get_spotify_token(guild_id)
                    if updated is None:
                        raise SpotifyAuthError("Unable to reload Spotify token after refresh")
                    self._logger.info(
                        "Spotify access token refreshed",
                        extra={"guild_id": guild_id, "token_type": token_type},
                    )
                    return updated
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if attempt >= self._settings.http_retry_attempts - 1:
                    raise SpotifyAuthError("Spotify token refresh failed after retries") from exc
                backoff = (2**attempt) + random.uniform(0.0, 0.3)
                await asyncio.sleep(backoff)

        raise SpotifyAuthError("Spotify token refresh retries exhausted")

    @staticmethod
    def _parse_track(payload: dict[str, Any]) -> SpotifyTrack | None:
        track_id = payload.get("id")
        name = payload.get("name")
        artists_payload = payload.get("artists", [])
        if not isinstance(track_id, str) or not isinstance(name, str):
            return None

        artists: list[str] = []
        if isinstance(artists_payload, list):
            for artist in artists_payload:
                artist_name = artist.get("name") if isinstance(artist, dict) else None
                if isinstance(artist_name, str) and artist_name:
                    artists.append(artist_name)

        url: str | None = None
        external_urls = payload.get("external_urls")
        if isinstance(external_urls, dict):
            spotify_url = external_urls.get("spotify")
            if isinstance(spotify_url, str):
                url = spotify_url

        return SpotifyTrack(track_id=track_id, name=name, artists=artists, url=url)
