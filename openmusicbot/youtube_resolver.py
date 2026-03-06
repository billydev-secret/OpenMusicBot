from __future__ import annotations

import asyncio
import logging
import random

import aiohttp

from .models import YouTubeMetadata


class YouTubeResolver:
    """Fetches basic YouTube metadata for matching."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        timeout_seconds: int,
        retry_attempts: int,
    ) -> None:
        self._session = session
        self._timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self._retry_attempts = retry_attempts
        self._logger = logging.getLogger("openmusicbot.youtube")

    async def fetch_metadata(self, video_id: str) -> YouTubeMetadata | None:
        source_url = f"https://www.youtube.com/watch?v={video_id}"
        endpoint = "https://www.youtube.com/oembed"
        params = {"url": source_url, "format": "json"}
        self._logger.info(
            "Fetching YouTube metadata",
            extra={"video_id": video_id},
        )

        for attempt in range(self._retry_attempts):
            try:
                async with self._session.get(
                    endpoint, params=params, timeout=self._timeout
                ) as response:
                    if response.status == 404:
                        self._logger.info(
                            "YouTube metadata not found",
                            extra={"video_id": video_id},
                        )
                        return None
                    if response.status == 429:
                        wait = float(response.headers.get("Retry-After", "1"))
                        await asyncio.sleep(wait + random.uniform(0.0, 0.25))
                        continue
                    if response.status >= 500 and attempt < self._retry_attempts - 1:
                        backoff = (2**attempt) + random.uniform(0.0, 0.25)
                        await asyncio.sleep(backoff)
                        continue
                    if response.status >= 400:
                        body = (await response.text())[:300]
                        self._logger.warning(
                            "YouTube metadata request failed",
                            extra={
                                "video_id": video_id,
                                "status": response.status,
                                "response_body": body,
                            },
                        )
                        return None

                    payload = await response.json()
                    title = str(payload.get("title", "")).strip()
                    channel_name = str(payload.get("author_name", "")).strip() or None
                    if not title:
                        self._logger.info(
                            "YouTube metadata missing title",
                            extra={"video_id": video_id},
                        )
                        return None
                    self._logger.info(
                        "YouTube metadata resolved",
                        extra={
                            "video_id": video_id,
                            "channel_name": channel_name,
                            "title_length": len(title),
                        },
                    )
                    return YouTubeMetadata(
                        video_id=video_id,
                        title=title,
                        channel_name=channel_name,
                        source_url=source_url,
                    )
            except (aiohttp.ClientError, asyncio.TimeoutError):
                if attempt >= self._retry_attempts - 1:
                    self._logger.warning(
                        "YouTube metadata lookup exhausted retries",
                        extra={"video_id": video_id},
                    )
                    return None
                backoff = (2**attempt) + random.uniform(0.0, 0.25)
                await asyncio.sleep(backoff)

        return None
