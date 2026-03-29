from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from .config import Settings
from .database import Database
from .matching import clean_youtube_title, infer_artist_and_title, select_best_match
from .message_parsing import extract_links
from .models import LinkType, ProcessingSummary, SpotifyTrack, UnmatchedItem, YouTubeMetadata
from .spotify_client import SpotifyClient, SpotifyClientError
from .youtube_resolver import YouTubeResolver


class ProcessorError(RuntimeError):
    """Message processing failure."""


class MessageProcessor:
    """Coordinates parsing, matching, dedupe, and playlist updates."""

    PLAYLIST_SYNC_INTERVAL = timedelta(minutes=30)

    def __init__(
        self,
        database: Database,
        spotify: SpotifyClient,
        youtube: YouTubeResolver,
        settings: Settings,
    ) -> None:
        self._db = database
        self._spotify = spotify
        self._youtube = youtube
        self._settings = settings
        self._logger = logging.getLogger("openmusicbot.processor")
        self._playlist_synced_at: dict[tuple[int, str], datetime] = {}

    async def process_message(
        self,
        guild_id: int,
        channel_id: int,
        message_id: int,
        content: str,
        source: str,
        actor_user_id: int | None,
        target_playlist_id: str | None = None,
    ) -> ProcessingSummary:
        summary = ProcessingSummary()
        self._logger.info(
            "Processing message",
            extra={
                "guild_id": guild_id,
                "channel_id": channel_id,
                "message_id": message_id,
                "source": source,
            },
        )
        await self._db.ensure_guild(guild_id, self._settings.default_post_summaries)

        if await self._db.is_message_processed(guild_id, message_id):
            summary.skipped_count += 1
            self._logger.info(
                "Skipping already-processed message",
                extra={"guild_id": guild_id, "message_id": message_id},
            )
            return summary

        guild_settings = await self._db.get_guild_settings(guild_id)
        if guild_settings is None:
            summary.error_count += 1
            self._logger.info(
                "No guild settings found during message processing",
                extra={"guild_id": guild_id, "message_id": message_id},
            )
            return summary

        if guild_settings.paused:
            summary.skipped_count += 1
            self._logger.info(
                "Skipping message because processing is paused",
                extra={"guild_id": guild_id, "message_id": message_id},
            )
            return summary

        # Resolve playlist: explicit parameter > per-channel > guild default
        if not target_playlist_id:
            target_playlist_id = await self._db.resolve_target_playlist(guild_id, channel_id)
        if not target_playlist_id:
            summary.skipped_count += 1
            self._logger.info(
                "Skipping message because target playlist is not configured",
                extra={"guild_id": guild_id, "message_id": message_id},
            )
            return summary

        links = extract_links(content)
        summary.links_found = len(links)
        self._logger.info(
            "Extracted links from message",
            extra={"guild_id": guild_id, "message_id": message_id, "links_found": len(links)},
        )
        if not links:
            await self._db.mark_message_processed(
                guild_id, message_id, channel_id, status="no_links"
            )
            self._logger.info(
                "Marked message as processed with no supported links",
                extra={"guild_id": guild_id, "message_id": message_id},
            )
            return summary

        try:
            await self.sync_playlist_cache(
                guild_id, target_playlist_id, force=False
            )
        except Exception as exc:  # noqa: BLE001
            self._logger.warning(
                "Playlist dedupe sync failed",
                extra={"guild_id": guild_id, "error": str(exc)},
            )

        candidate_track_ids: list[str] = []
        seen_in_message: set[str] = set()

        for link in links:
            self._logger.info(
                "Processing extracted link",
                extra={
                    "guild_id": guild_id,
                    "message_id": message_id,
                    "link_type": link.link_type.value,
                    "item_id": link.item_id,
                },
            )
            try:
                if link.link_type is LinkType.SPOTIFY_TRACK:
                    self._append_unique_track_id(
                        track_id=link.item_id,
                        target_list=candidate_track_ids,
                        seen=seen_in_message,
                        summary=summary,
                    )
                    continue

                if link.link_type is LinkType.SPOTIFY_ALBUM:
                    album_ids = await self._spotify.get_public_album_track_ids(
                        guild_id, link.item_id
                    )
                    for track_id in album_ids:
                        self._append_unique_track_id(
                            track_id=track_id,
                            target_list=candidate_track_ids,
                            seen=seen_in_message,
                            summary=summary,
                        )
                    continue

                if link.link_type is LinkType.SPOTIFY_PLAYLIST:
                    playlist_ids = await self._spotify.get_public_playlist_track_ids(
                        guild_id, link.item_id
                    )
                    for track_id in playlist_ids:
                        self._append_unique_track_id(
                            track_id=track_id,
                            target_list=candidate_track_ids,
                            seen=seen_in_message,
                            summary=summary,
                        )
                    continue

                if link.link_type is LinkType.YOUTUBE_VIDEO:
                    matched_track_id, unmatched_id = await self._resolve_youtube_link(
                        guild_id=guild_id,
                        channel_id=channel_id,
                        message_id=message_id,
                        source_url=link.raw_url,
                        video_id=link.item_id,
                    )
                    if matched_track_id:
                        self._append_unique_track_id(
                            track_id=matched_track_id,
                            target_list=candidate_track_ids,
                            seen=seen_in_message,
                            summary=summary,
                        )
                    elif unmatched_id is not None:
                        summary.unmatched_count += 1
                        summary.unmatched_ids.append(unmatched_id)
                    continue
            except SpotifyClientError as exc:
                summary.error_count += 1
                error_str = str(exc)
                if "403" in error_str:
                    summary.error_details.append(
                        "Spotify denied access to a playlist. Your Spotify app is likely in "
                        "Development Mode, which only allows 25 whitelisted users. Apply for "
                        "Extended Quota Mode at developer.spotify.com to lift this restriction."
                    )
                elif "404" in error_str:
                    summary.error_details.append(
                        "A linked playlist or album was not found on Spotify."
                    )
                elif "401" in error_str:
                    summary.error_details.append(
                        "Spotify authentication failed — try re-running /spotify auth_url."
                    )
                else:
                    summary.error_details.append(f"Spotify error: {error_str}")
                self._logger.warning(
                    "Failed processing link",
                    extra={
                        "guild_id": guild_id,
                        "message_id": message_id,
                        "link_type": link.link_type.value,
                        "link_id": link.item_id,
                        "error": error_str,
                    },
                )

        new_tracks, existing_tracks = await self._db.partition_tracks(
            guild_id, target_playlist_id, candidate_track_ids
        )
        summary.duplicate_count += len(existing_tracks)

        if new_tracks:
            added = await self._spotify.add_tracks_to_playlist(
                guild_id, target_playlist_id, new_tracks
            )
            if added:
                inserted = await self._db.insert_added_tracks(
                    guild_id, target_playlist_id, new_tracks[:added], source=source, message_id=message_id
                )
                summary.added_count += inserted
                summary.added_track_ids.extend(new_tracks[:inserted])

        await self._db.mark_message_processed(
            guild_id, message_id, channel_id, status="processed"
        )
        await self._db.add_audit_log(
            guild_id=guild_id,
            actor_user_id=actor_user_id,
            action="message_processed",
            details={
                "channel_id": channel_id,
                "message_id": message_id,
                "source": source,
                "links_found": summary.links_found,
                "added_count": summary.added_count,
                "duplicate_count": summary.duplicate_count,
                "unmatched_count": summary.unmatched_count,
                "error_count": summary.error_count,
                "error_details": summary.error_details,
            },
        )
        self._logger.info(
            "Finished processing message",
            extra={
                "guild_id": guild_id,
                "message_id": message_id,
                "added_count": summary.added_count,
                "duplicate_count": summary.duplicate_count,
                "unmatched_count": summary.unmatched_count,
                "error_count": summary.error_count,
            },
        )

        return summary

    async def sync_playlist_cache(
        self, guild_id: int, playlist_id: str, force: bool
    ) -> int:
        now = datetime.now(timezone.utc)
        cache_key = (guild_id, playlist_id)
        last_synced = self._playlist_synced_at.get(cache_key)
        if (
            not force
            and last_synced is not None
            and (now - last_synced) < self.PLAYLIST_SYNC_INTERVAL
        ):
            self._logger.info(
                "Skipping playlist cache sync; interval not elapsed",
                extra={"guild_id": guild_id, "playlist_id": playlist_id},
            )
            return 0

        self._logger.info(
            "Syncing playlist cache",
            extra={"guild_id": guild_id, "playlist_id": playlist_id, "force": force},
        )
        existing_track_ids = await self._spotify.get_playlist_track_ids(
            guild_id, playlist_id
        )
        inserted = await self._db.insert_added_tracks(
            guild_id=guild_id,
            playlist_id=playlist_id,
            track_ids=existing_track_ids,
            source="playlist_sync",
            message_id=None,
        )
        self._playlist_synced_at[cache_key] = now
        self._logger.info(
            "Playlist cache sync complete",
            extra={
                "guild_id": guild_id,
                "playlist_id": playlist_id,
                "fetched_count": len(existing_track_ids),
                "new_records": inserted,
            },
        )
        return inserted

    async def cleanup_expired_tracks(self, guild_id: int) -> int:
        """Remove tracks that have exceeded the guild's TTL from all playlists and database."""
        guild_settings = await self._db.get_guild_settings(guild_id)
        if guild_settings is None or not guild_settings.track_ttl_hours:
            return 0

        expired = await self._db.get_expired_track_ids(
            guild_id, guild_settings.track_ttl_hours
        )
        if not expired:
            return 0

        # Group by playlist_id
        by_playlist: dict[str, list[str]] = {}
        for playlist_id, track_id in expired:
            by_playlist.setdefault(playlist_id, []).append(track_id)

        self._logger.info(
            "Cleaning up expired tracks",
            extra={
                "guild_id": guild_id,
                "ttl_hours": guild_settings.track_ttl_hours,
                "expired_count": len(expired),
                "playlist_count": len(by_playlist),
            },
        )

        total_removed = 0
        total_deleted = 0
        for playlist_id, track_ids in by_playlist.items():
            if not playlist_id:
                # Tracks with empty playlist_id from migration; just purge from DB
                deleted = await self._db.delete_tracks(guild_id, playlist_id, track_ids)
                total_deleted += deleted
                continue
            try:
                removed = await self._spotify.remove_tracks_from_playlist(
                    guild_id, playlist_id, track_ids
                )
                total_removed += removed
                deleted = await self._db.delete_tracks(guild_id, playlist_id, track_ids)
                total_deleted += deleted
            except SpotifyClientError as exc:
                self._logger.warning(
                    "Failed to remove expired tracks from playlist; "
                    "will retry next cycle. Re-run /spotify auth_url if this persists.",
                    extra={
                        "guild_id": guild_id,
                        "playlist_id": playlist_id,
                        "track_count": len(track_ids),
                        "error": str(exc),
                    },
                )

        await self._db.add_audit_log(
            guild_id=guild_id,
            actor_user_id=None,
            action="track_ttl_cleanup",
            details={
                "ttl_hours": guild_settings.track_ttl_hours,
                "expired_count": len(expired),
                "removed_from_playlists": total_removed,
                "deleted_from_db": total_deleted,
            },
        )
        self._logger.info(
            "Expired track cleanup complete",
            extra={
                "guild_id": guild_id,
                "removed": total_removed,
                "deleted": total_deleted,
            },
        )
        return total_removed

    async def approve_unmatched(
        self, guild_id: int, unmatched_id: int, reviewer_user_id: int
    ) -> str:
        self._logger.info(
            "Approving unmatched item",
            extra={
                "guild_id": guild_id,
                "unmatched_id": unmatched_id,
                "reviewer_user_id": reviewer_user_id,
            },
        )
        item = await self._db.get_unmatched_item(guild_id, unmatched_id)
        if item is None:
            raise ProcessorError(f"Unmatched item {unmatched_id} does not exist")
        if item.status != "pending":
            raise ProcessorError(f"Unmatched item {unmatched_id} is already {item.status}")

        # Resolve target playlist from the item's channel, fall back to guild default
        target_playlist_id: str | None = None
        if item.channel_id:
            target_playlist_id = await self._db.resolve_target_playlist(guild_id, item.channel_id)
        if not target_playlist_id:
            guild_settings = await self._db.get_guild_settings(guild_id)
            if guild_settings:
                target_playlist_id = guild_settings.target_playlist_id
        if not target_playlist_id:
            raise ProcessorError("No target playlist configured for this guild")

        track_id = item.candidate_track_id
        if not track_id:
            match_track_id = await self._rematch_unmatched_item(guild_id, item)
            if match_track_id is None:
                raise ProcessorError(
                    "No candidate track is available for this unmatched item"
                )
            track_id = match_track_id

        await self.sync_playlist_cache(
            guild_id=guild_id, playlist_id=target_playlist_id, force=False
        )
        new_tracks, existing = await self._db.partition_tracks(guild_id, target_playlist_id, [track_id])
        if existing:
            await self._db.set_unmatched_status(
                guild_id, unmatched_id, status="approved", reviewed_by=reviewer_user_id
            )
            await self._db.add_audit_log(
                guild_id,
                reviewer_user_id,
                "unmatched_approved_duplicate",
                {"unmatched_id": unmatched_id, "track_id": track_id},
            )
            self._logger.info(
                "Approved unmatched item as duplicate",
                extra={"guild_id": guild_id, "unmatched_id": unmatched_id, "track_id": track_id},
            )
            return f"Item #{unmatched_id} matched an existing playlist track and was marked approved."

        await self._spotify.add_tracks_to_playlist(
            guild_id, target_playlist_id, [track_id]
        )
        await self._db.insert_added_tracks(
            guild_id=guild_id,
            playlist_id=target_playlist_id,
            track_ids=[track_id],
            source="unmatched_approval",
            message_id=item.message_id,
        )
        await self._db.set_unmatched_status(
            guild_id, unmatched_id, status="approved", reviewed_by=reviewer_user_id
        )
        await self._db.add_audit_log(
            guild_id,
            reviewer_user_id,
            "unmatched_approved",
            {"unmatched_id": unmatched_id, "track_id": track_id},
        )
        self._logger.info(
            "Approved unmatched item and added track",
            extra={"guild_id": guild_id, "unmatched_id": unmatched_id, "track_id": track_id},
        )
        return f"Approved unmatched item #{unmatched_id} and added track `{track_id}`."

    async def reject_unmatched(
        self, guild_id: int, unmatched_id: int, reviewer_user_id: int
    ) -> bool:
        self._logger.info(
            "Rejecting unmatched item",
            extra={
                "guild_id": guild_id,
                "unmatched_id": unmatched_id,
                "reviewer_user_id": reviewer_user_id,
            },
        )
        updated = await self._db.set_unmatched_status(
            guild_id, unmatched_id, status="rejected", reviewed_by=reviewer_user_id
        )
        if updated:
            await self._db.add_audit_log(
                guild_id,
                reviewer_user_id,
                "unmatched_rejected",
                {"unmatched_id": unmatched_id},
            )
            self._logger.info(
                "Rejected unmatched item",
                extra={"guild_id": guild_id, "unmatched_id": unmatched_id},
            )
        return updated

    async def _resolve_youtube_link(
        self,
        guild_id: int,
        channel_id: int,
        message_id: int,
        source_url: str,
        video_id: str,
    ) -> tuple[str | None, int | None]:
        self._logger.info(
            "Resolving YouTube link",
            extra={"guild_id": guild_id, "message_id": message_id, "video_id": video_id},
        )
        metadata = await self._youtube.fetch_metadata(video_id)
        if metadata is None:
            unmatched_id = await self._db.create_unmatched_item(
                guild_id=guild_id,
                channel_id=channel_id,
                message_id=message_id,
                source_url=source_url,
                youtube_video_id=video_id,
                youtube_title=None,
                youtube_channel=None,
                candidate_track_id=None,
                candidate_name=None,
                candidate_artist=None,
                confidence=None,
                reason="youtube_metadata_unavailable",
            )
            self._logger.info(
                "Queued unmatched item due to missing YouTube metadata",
                extra={"guild_id": guild_id, "message_id": message_id, "video_id": video_id},
            )
            return None, unmatched_id

        queries = self._search_queries(metadata)
        candidates_by_id: dict[str, SpotifyTrack] = {}
        for query in queries:
            query_candidates = await self._spotify.search_tracks(guild_id, query, limit=7)
            for candidate in query_candidates:
                candidates_by_id.setdefault(candidate.track_id, candidate)
            if len(candidates_by_id) >= 15:
                break

        candidates = list(candidates_by_id.values())
        if not candidates:
            unmatched_id = await self._db.create_unmatched_item(
                guild_id=guild_id,
                channel_id=channel_id,
                message_id=message_id,
                source_url=source_url,
                youtube_video_id=video_id,
                youtube_title=metadata.title,
                youtube_channel=metadata.channel_name,
                candidate_track_id=None,
                candidate_name=None,
                candidate_artist=None,
                confidence=None,
                reason="no_spotify_candidates",
            )
            self._logger.info(
                "Queued unmatched item due to no Spotify candidates",
                extra={"guild_id": guild_id, "message_id": message_id, "video_id": video_id},
            )
            return None, unmatched_id

        decision = select_best_match(
            metadata=metadata,
            candidates=candidates,
            threshold=self._settings.youtube_match_threshold,
        )
        if decision.best_candidate and decision.is_confident:
            self._logger.info(
                "Resolved YouTube link to confident Spotify match",
                extra={
                    "guild_id": guild_id,
                    "message_id": message_id,
                    "video_id": video_id,
                    "track_id": decision.best_candidate.track.track_id,
                    "confidence": decision.best_candidate.confidence,
                },
            )
            return decision.best_candidate.track.track_id, None

        best = decision.best_candidate
        unmatched_id = await self._db.create_unmatched_item(
            guild_id=guild_id,
            channel_id=channel_id,
            message_id=message_id,
            source_url=source_url,
            youtube_video_id=video_id,
            youtube_title=metadata.title,
            youtube_channel=metadata.channel_name,
            candidate_track_id=best.track.track_id if best else None,
            candidate_name=best.track.name if best else None,
            candidate_artist=", ".join(best.track.artists) if best else None,
            confidence=best.confidence if best else None,
            reason="confidence_below_threshold",
        )
        self._logger.info(
            "Queued unmatched item due to low confidence",
            extra={
                "guild_id": guild_id,
                "message_id": message_id,
                "video_id": video_id,
                "confidence": best.confidence if best else None,
            },
        )
        return None, unmatched_id

    async def _rematch_unmatched_item(
        self, guild_id: int, item: UnmatchedItem
    ) -> str | None:
        if not item.youtube_video_id:
            return None
        metadata = await self._youtube.fetch_metadata(item.youtube_video_id)
        if metadata is None:
            return None
        queries = self._search_queries(metadata)
        for query in queries:
            candidates = await self._spotify.search_tracks(guild_id, query, limit=7)
            if not candidates:
                continue
            decision = select_best_match(
                metadata=metadata,
                candidates=candidates,
                threshold=self._settings.youtube_match_threshold,
            )
            if decision.best_candidate:
                return decision.best_candidate.track.track_id
        return None

    @staticmethod
    def _search_queries(metadata: YouTubeMetadata) -> list[str]:
        cleaned_title = clean_youtube_title(metadata.title)
        artist_hint, song_title = infer_artist_and_title(
            cleaned_title, metadata.channel_name
        )
        candidates: list[str] = []
        if artist_hint:
            candidates.append(f"track:{song_title} artist:{artist_hint}")
            candidates.append(f"{artist_hint} {song_title}")
        candidates.append(song_title)
        candidates.append(cleaned_title)

        deduped: list[str] = []
        seen: set[str] = set()
        for query in candidates:
            normalized = " ".join(query.split()).strip()
            if not normalized:
                continue
            lower = normalized.lower()
            if lower in seen:
                continue
            seen.add(lower)
            deduped.append(normalized)
        return deduped

    @staticmethod
    def _append_unique_track_id(
        track_id: str,
        target_list: list[str],
        seen: set[str],
        summary: ProcessingSummary,
    ) -> None:
        if track_id in seen:
            summary.duplicate_count += 1
            return
        seen.add(track_id)
        target_list.append(track_id)
