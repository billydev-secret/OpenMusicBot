from __future__ import annotations

import secrets
import logging
import webbrowser
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import discord
from discord import app_commands
from discord.ext import commands, tasks

from .config import Settings
from .database import Database
from .message_parsing import parse_spotify_playlist_id
from .message_processor import MessageProcessor, ProcessorError
from .models import ProcessingSummary
from .spotify_client import SpotifyClient, SpotifyClientError


def _is_manage_guild(interaction: discord.Interaction) -> bool:
    member = interaction.user
    return isinstance(member, discord.Member) and member.guild_permissions.manage_guild


def _require_guild(interaction: discord.Interaction) -> discord.Guild | None:
    return interaction.guild


async def _send_response(
    interaction: discord.Interaction, content: str, ephemeral: bool = True
) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(content, ephemeral=ephemeral)
    else:
        await interaction.response.send_message(content, ephemeral=ephemeral)


def _extract_code_and_state(
    code_or_redirect_url: str, provided_state: str | None
) -> tuple[str | None, str | None]:
    value = code_or_redirect_url.strip()
    if value.startswith("http://") or value.startswith("https://"):
        parsed = urlparse(value)
        query = parse_qs(parsed.query)
        code = (query.get("code") or [None])[0]
        state = (query.get("state") or [None])[0]
        if code and state:
            return str(code), str(state)
        if code and provided_state:
            return str(code), provided_state
        return None, None
    if value and provided_state:
        return value, provided_state.strip()
    return None, None


def _interaction_command_name(interaction: discord.Interaction) -> str | None:
    data = interaction.data
    if not isinstance(data, dict):
        return None
    root_name = data.get("name")
    if not isinstance(root_name, str):
        return None

    options = data.get("options")
    parts = [root_name]
    while isinstance(options, list) and options:
        current = options[0]
        if not isinstance(current, dict):
            break
        option_name = current.get("name")
        option_type = current.get("type")
        if isinstance(option_name, str) and option_type in {1, 2}:  # subcommand/subcommand group
            parts.append(option_name)
            options = current.get("options")
            continue
        break
    return " ".join(parts)


class MusicBot(commands.Bot):
    """Discord bot containing slash commands and message ingestion logic."""
    SUMMARY_DELETE_SECONDS = 10.0

    def __init__(
        self,
        *,
        settings: Settings,
        database: Database,
        processor: MessageProcessor,
        spotify: SpotifyClient,
        intents: discord.Intents,
    ) -> None:
        super().__init__(
            command_prefix="!",
            intents=intents,
            application_id=settings.discord_application_id,
            help_command=None,
        )
        self._settings = settings
        self._db = database
        self._processor = processor
        self._spotify = spotify
        self._logger = logging.getLogger("openmusicbot.discord")
        self._commands_registered = False
        self._ready_guild_sync_done = False

    async def setup_hook(self) -> None:
        if not self._commands_registered:
            self._register_commands()
            self._commands_registered = True
        # Global sync can take time to propagate. Keep it for correctness.
        try:
            synced = await self.tree.sync()
            self._logger.info(
                "Global command sync complete",
                extra={"global_command_count": len(synced)},
            )
        except Exception as exc:  # noqa: BLE001
            self._logger.warning(
                "Global command sync failed",
                extra={"error": str(exc)},
            )

    async def on_ready(self) -> None:
        self._logger.info(
            "Bot connected",
            extra={
                "event": "ready",
                "bot_user": str(self.user),
                "guild_count": len(self.guilds),
            },
        )
        if not self._ready_guild_sync_done:
            await self._sync_all_guild_commands()
            self._ready_guild_sync_done = True
        if not self._ttl_cleanup_loop.is_running():
            self._ttl_cleanup_loop.start()

    @tasks.loop(hours=24)
    async def _ttl_cleanup_loop(self) -> None:
        """Daily removal of expired tracks from all guilds."""
        try:
            guild_ids = await self._db.get_all_guild_ids()
            for guild_id in guild_ids:
                try:
                    await self._processor.cleanup_expired_tracks(guild_id)
                except Exception as exc:  # noqa: BLE001
                    self._logger.warning(
                        "TTL cleanup failed for guild",
                        extra={"guild_id": guild_id, "error": str(exc)},
                    )
        except Exception as exc:  # noqa: BLE001
            self._logger.exception(
                "TTL cleanup loop error", extra={"error": str(exc)}
            )

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        if interaction.type is discord.InteractionType.application_command:
            self._logger.info(
                "Slash command invoked",
                extra={
                    "guild_id": interaction.guild_id,
                    "channel_id": interaction.channel_id,
                    "user_id": interaction.user.id if interaction.user else None,
                    "command_name": _interaction_command_name(interaction),
                },
            )

    async def on_app_command_completion(
        self,
        interaction: discord.Interaction,
        command: app_commands.Command | app_commands.ContextMenu,
    ) -> None:
        command_name = getattr(command, "qualified_name", None) or getattr(
            command, "name", None
        )
        self._logger.info(
            "Slash command completed",
            extra={
                "guild_id": interaction.guild_id,
                "channel_id": interaction.channel_id,
                "user_id": interaction.user.id if interaction.user else None,
                "command_name": command_name,
            },
        )

    async def on_guild_join(self, guild: discord.Guild) -> None:
        await self._sync_single_guild_commands(guild.id)

    async def _sync_all_guild_commands(self) -> None:
        self._logger.info(
            "Starting guild command sync",
            extra={"guild_count": len(self.guilds)},
        )
        for guild in self.guilds:
            await self._sync_single_guild_commands(guild.id)

    async def _sync_single_guild_commands(self, guild_id: int) -> None:
        try:
            synced = await self.tree.sync(guild=discord.Object(id=guild_id))
            self._logger.info(
                "Guild command sync complete",
                extra={"guild_id": guild_id, "guild_command_count": len(synced)},
            )
        except Exception as exc:  # noqa: BLE001
            self._logger.warning(
                "Guild command sync failed",
                extra={"guild_id": guild_id, "error": str(exc)},
            )

    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None:
            return
        if message.author.bot or message.webhook_id is not None:
            return
        if not message.content:
            return

        channel = message.channel
        # Accept text channels, threads, and forum posts
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return

        guild_id = message.guild.id
        channel_id = channel.id

        # Check if this channel/thread is watched, or its parent channel is
        is_watched = await self._db.is_watched_channel(guild_id, channel_id)
        parent_channel_id: int | None = None
        if not is_watched and isinstance(channel, discord.Thread) and channel.parent_id:
            parent_channel_id = channel.parent_id
            is_watched = await self._db.is_watched_channel(guild_id, parent_channel_id)

        if not is_watched:
            return

        # Resolve target playlist: thread-specific > parent channel > guild default
        target_playlist_id = await self._db.get_watched_channel_playlist(guild_id, channel_id)
        if not target_playlist_id and parent_channel_id:
            target_playlist_id = await self._db.get_watched_channel_playlist(guild_id, parent_channel_id)
        if not target_playlist_id:
            guild_settings = await self._db.get_guild_settings(guild_id)
            if guild_settings:
                target_playlist_id = guild_settings.target_playlist_id

        if not target_playlist_id:
            return

        self._logger.info(
            "Processing watched channel message",
            extra={
                "guild_id": guild_id,
                "channel_id": channel_id,
                "message_id": message.id,
                "author_id": message.author.id,
                "is_thread": isinstance(channel, discord.Thread),
            },
        )
        try:
            summary = await self._processor.process_message(
                guild_id=guild_id,
                channel_id=channel_id,
                message_id=message.id,
                content=message.content,
                source="live",
                actor_user_id=message.author.id,
                target_playlist_id=target_playlist_id,
            )
            guild_settings = await self._db.get_guild_settings(guild_id)
            if (
                guild_settings is not None
                and guild_settings.post_summaries
                and summary.has_activity()
            ):
                delete_after = (
                    None if summary.error_count > 0 else self.SUMMARY_DELETE_SECONDS
                )
                await message.channel.send(
                    summary.to_channel_message(),
                    delete_after=delete_after,
                )
            self._logger.info(
                "Completed watched channel message processing",
                extra={
                    "guild_id": guild_id,
                    "channel_id": channel_id,
                    "message_id": message.id,
                    "added_count": summary.added_count,
                    "duplicate_count": summary.duplicate_count,
                    "unmatched_count": summary.unmatched_count,
                    "error_count": summary.error_count,
                },
            )
        except Exception as exc:  # noqa: BLE001
            self._logger.exception(
                "Unhandled message processing error",
                extra={
                    "guild_id": guild_id,
                    "channel_id": channel_id,
                    "message_id": message.id,
                    "error": str(exc),
                },
            )
            await message.channel.send(
                "I hit an error while processing links in this message."
            )

    async def _scan_channel_history(
        self,
        *,
        guild: discord.Guild,
        channel: discord.TextChannel | discord.Thread,
        limit: int,
        actor_user_id: int,
        source: str,
        target_playlist_id: str | None = None,
    ) -> tuple[int, ProcessingSummary]:
        self._logger.info(
            "Starting channel history scan",
            extra={
                "guild_id": guild.id,
                "channel_id": channel.id,
                "limit": limit,
                "source": source,
                "actor_user_id": actor_user_id,
            },
        )
        scanned = 0
        aggregate = ProcessingSummary()

        async for message in channel.history(limit=limit, oldest_first=True):
            if message.author.bot or message.webhook_id is not None:
                continue
            if not message.content:
                continue
            scanned += 1
            summary = await self._processor.process_message(
                guild_id=guild.id,
                channel_id=channel.id,
                message_id=message.id,
                content=message.content,
                source=source,
                actor_user_id=actor_user_id,
                target_playlist_id=target_playlist_id,
            )
            aggregate.merge(summary)

        self._logger.info(
            "Finished channel history scan",
            extra={
                "guild_id": guild.id,
                "channel_id": channel.id,
                "source": source,
                "scanned": scanned,
                "added_count": aggregate.added_count,
                "duplicate_count": aggregate.duplicate_count,
                "unmatched_count": aggregate.unmatched_count,
                "error_count": aggregate.error_count,
            },
        )
        return scanned, aggregate

    def _register_commands(self) -> None:
        watch_group = app_commands.Group(
            name="watch",
            description="Manage watched channels.",
        )

        @watch_group.command(name="add", description="Add a channel or forum to watch.")
        @app_commands.describe(
            channel="The text channel or forum to watch",
            playlist_url="Optional: Spotify playlist URL for this channel (overrides guild default)",
        )
        @app_commands.default_permissions(manage_guild=True)
        async def watch_add(
            interaction: discord.Interaction,
            channel: discord.TextChannel | discord.ForumChannel,
            playlist_url: str | None = None,
        ) -> None:
            guild = _require_guild(interaction)
            if guild is None:
                await _send_response(interaction, "This command can only be used in a server.")
                return
            if not _is_manage_guild(interaction):
                await _send_response(
                    interaction, "You need Manage Server permission for this command."
                )
                return
            if channel.guild.id != guild.id:
                await _send_response(
                    interaction, "That channel must be in this server."
                )
                return

            playlist_id: str | None = None
            if playlist_url:
                playlist_id = parse_spotify_playlist_id(playlist_url)
                if not playlist_id:
                    await _send_response(
                        interaction,
                        "That does not look like a valid Spotify playlist URL.",
                    )
                    return

            await self._db.ensure_guild(guild.id, self._settings.default_post_summaries)
            await self._db.add_watched_channel(guild.id, channel.id, target_playlist_id=playlist_id)
            await self._db.add_audit_log(
                guild.id,
                interaction.user.id,
                "watch_add",
                {"channel_id": channel.id, "playlist_id": playlist_id},
            )
            playlist_note = f" → playlist `{playlist_id}`" if playlist_id else ""
            channel_type = "forum" if isinstance(channel, discord.ForumChannel) else "channel"
            await _send_response(
                interaction,
                f"Now watching {channel_type} {channel.mention}{playlist_note}. Threads are auto-monitored.",
            )

        @watch_group.command(name="remove", description="Remove a watched channel or forum.")
        @app_commands.default_permissions(manage_guild=True)
        async def watch_remove(
            interaction: discord.Interaction, channel: discord.TextChannel | discord.ForumChannel
        ) -> None:
            guild = _require_guild(interaction)
            if guild is None:
                await _send_response(interaction, "This command can only be used in a server.")
                return
            if not _is_manage_guild(interaction):
                await _send_response(
                    interaction, "You need Manage Server permission for this command."
                )
                return

            removed = await self._db.remove_watched_channel(guild.id, channel.id)
            await self._db.add_audit_log(
                guild.id,
                interaction.user.id,
                "watch_remove",
                {"channel_id": channel.id, "removed": removed},
            )
            if removed:
                await _send_response(interaction, f"Stopped watching {channel.mention}.")
            else:
                await _send_response(interaction, f"{channel.mention} was not being watched.")

        @watch_group.command(name="list", description="Show watched channels.")
        async def watch_list(interaction: discord.Interaction) -> None:
            guild = _require_guild(interaction)
            if guild is None:
                await _send_response(interaction, "This command can only be used in a server.")
                return

            watched = await self._db.list_watched_channels(guild.id)
            if not watched:
                await _send_response(interaction, "No watched channels configured.")
                return

            lines: list[str] = []
            for wc in watched:
                playlist_note = f" → `{wc.target_playlist_id}`" if wc.target_playlist_id else " → (guild default)"
                lines.append(f"- <#{wc.channel_id}>{playlist_note}")
            await _send_response(
                interaction,
                "Watched channels (threads/forum posts auto-monitored):\n" + "\n".join(lines),
            )

        self.tree.add_command(watch_group)

        playlist_group = app_commands.Group(
            name="playlist",
            description="Configure target Spotify playlist.",
        )

        @playlist_group.command(name="set", description="Set the target Spotify playlist.")
        @app_commands.describe(
            spotify_playlist_url="Playlist URL like https://open.spotify.com/playlist/<id>"
        )
        @app_commands.default_permissions(manage_guild=True)
        async def playlist_set(
            interaction: discord.Interaction, spotify_playlist_url: str
        ) -> None:
            guild = _require_guild(interaction)
            if guild is None:
                await _send_response(interaction, "This command can only be used in a server.")
                return
            if not _is_manage_guild(interaction):
                await _send_response(
                    interaction, "You need Manage Server permission for this command."
                )
                return

            playlist_id = parse_spotify_playlist_id(spotify_playlist_url)
            if not playlist_id:
                await _send_response(
                    interaction,
                    "That does not look like a valid Spotify playlist URL.",
                )
                return

            await interaction.response.defer(ephemeral=True, thinking=True)
            await self._db.ensure_guild(guild.id, self._settings.default_post_summaries)
            try:
                metadata = await self._spotify.get_playlist_metadata(guild.id, playlist_id)
            except SpotifyClientError as exc:
                await _send_response(
                    interaction,
                    (
                        "I could not access that playlist. Ensure your Spotify token has "
                        "playlist read scope and access to the playlist.\n"
                        f"Details: {exc}"
                    ),
                )
                return

            await self._db.set_playlist(guild.id, playlist_id)
            seeded = await self._processor.sync_playlist_cache(
                guild_id=guild.id, playlist_id=playlist_id, force=True
            )
            await self._db.add_audit_log(
                guild.id,
                interaction.user.id,
                "playlist_set",
                {"playlist_id": playlist_id, "seeded_tracks": seeded},
            )
            playlist_name = metadata.get("name") or playlist_id
            await _send_response(
                interaction,
                f"Target playlist set to **{playlist_name}**. Seeded {seeded} existing track(s) for dedupe.",
            )

        @playlist_group.command(name="show", description="Show the configured playlist.")
        async def playlist_show(interaction: discord.Interaction) -> None:
            guild = _require_guild(interaction)
            if guild is None:
                await _send_response(interaction, "This command can only be used in a server.")
                return

            guild_settings = await self._db.get_guild_settings(guild.id)
            if guild_settings is None or not guild_settings.target_playlist_id:
                await _send_response(interaction, "No playlist configured yet.")
                return

            playlist_id = guild_settings.target_playlist_id
            try:
                metadata = await self._spotify.get_playlist_metadata(guild.id, playlist_id)
                playlist_name = metadata.get("name", playlist_id)
                playlist_url = (
                    metadata.get("external_urls", {}).get("spotify")
                    or f"https://open.spotify.com/playlist/{playlist_id}"
                )
                track_total = metadata.get("tracks", {}).get("total", "unknown")
                await _send_response(
                    interaction,
                    f"Configured playlist: **{playlist_name}**\n{playlist_url}\nTracks: {track_total}",
                )
            except SpotifyClientError:
                await _send_response(
                    interaction,
                    f"Configured playlist ID: `{playlist_id}`",
                )

        @playlist_group.command(
            name="ttl",
            description="Set how long tracks stay on the playlist (hours). 0 to disable.",
        )
        @app_commands.describe(hours="Hours before a track is removed. 0 = never remove.")
        @app_commands.default_permissions(manage_guild=True)
        async def playlist_ttl(
            interaction: discord.Interaction,
            hours: app_commands.Range[int, 0, 8760],
        ) -> None:
            guild = _require_guild(interaction)
            if guild is None:
                await _send_response(interaction, "This command can only be used in a server.")
                return
            if not _is_manage_guild(interaction):
                await _send_response(
                    interaction, "You need Manage Server permission for this command."
                )
                return

            await self._db.ensure_guild(guild.id, self._settings.default_post_summaries)
            ttl_value = int(hours) if hours > 0 else None
            await self._db.set_track_ttl(guild.id, ttl_value)
            await self._db.add_audit_log(
                guild.id,
                interaction.user.id,
                "playlist_ttl_set",
                {"track_ttl_hours": ttl_value},
            )
            if ttl_value:
                await _send_response(
                    interaction,
                    f"Tracks will be removed after **{ttl_value} hour(s)**.",
                )
            else:
                await _send_response(interaction, "Track TTL disabled. Tracks stay forever.")

        @playlist_group.command(
            name="cleanup",
            description="Remove expired tracks now (requires TTL to be set).",
        )
        @app_commands.default_permissions(manage_guild=True)
        async def playlist_cleanup(interaction: discord.Interaction) -> None:
            guild = _require_guild(interaction)
            if guild is None:
                await _send_response(interaction, "This command can only be used in a server.")
                return
            if not _is_manage_guild(interaction):
                await _send_response(
                    interaction, "You need Manage Server permission for this command."
                )
                return

            guild_settings = await self._db.get_guild_settings(guild.id)
            if not guild_settings or not guild_settings.track_ttl_hours:
                await _send_response(interaction, "No track TTL is configured. Use `/playlist ttl` first.")
                return

            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                removed = await self._processor.cleanup_expired_tracks(guild.id)
            except SpotifyClientError as exc:
                await _send_response(interaction, f"Cleanup failed: {exc}")
                return

            if removed:
                await _send_response(interaction, f"Removed **{removed}** expired track(s).")
            else:
                await _send_response(interaction, "No expired tracks found.")

        self.tree.add_command(playlist_group)

        sync_group = app_commands.Group(
            name="sync",
            description="Manual sync commands.",
        )

        @sync_group.command(
            name="history",
            description="Scan the most recent N messages in each watched channel.",
        )
        @app_commands.default_permissions(manage_guild=True)
        async def sync_history(
            interaction: discord.Interaction,
            limit: app_commands.Range[int, 1, 5000],
        ) -> None:
            guild = _require_guild(interaction)
            if guild is None:
                await _send_response(interaction, "This command can only be used in a server.")
                return
            if not _is_manage_guild(interaction):
                await _send_response(
                    interaction, "You need Manage Server permission for this command."
                )
                return

            capped_limit = min(int(limit), self._settings.sync_history_max)
            await interaction.response.defer(ephemeral=True, thinking=True)

            watched = await self._db.list_watched_channels(guild.id)
            if not watched:
                await _send_response(interaction, "No watched channels configured.")
                return

            aggregate = ProcessingSummary()
            scanned = 0
            for wc in watched:
                channel = guild.get_channel(wc.channel_id) or guild.get_thread(wc.channel_id)
                if not isinstance(channel, (discord.TextChannel, discord.ForumChannel, discord.Thread)):
                    continue

                # For forum channels, scan all visible threads
                if isinstance(channel, discord.ForumChannel):
                    for thread in channel.threads:
                        try:
                            thread_scanned, thread_summary = await self._scan_channel_history(
                                guild=guild,
                                channel=thread,
                                limit=capped_limit,
                                actor_user_id=interaction.user.id,
                                source="sync_history",
                                target_playlist_id=wc.target_playlist_id,
                            )
                            scanned += thread_scanned
                            aggregate.merge(thread_summary)
                        except discord.Forbidden:
                            self._logger.warning(
                                "Missing history permissions during forum thread sync",
                                extra={"guild_id": guild.id, "channel_id": wc.channel_id, "thread_id": thread.id},
                            )
                    continue

                try:
                    channel_scanned, channel_summary = await self._scan_channel_history(
                        guild=guild,
                        channel=channel,
                        limit=capped_limit,
                        actor_user_id=interaction.user.id,
                        source="sync_history",
                        target_playlist_id=wc.target_playlist_id,
                    )
                    scanned += channel_scanned
                    aggregate.merge(channel_summary)
                except discord.Forbidden:
                    self._logger.warning(
                        "Missing history permissions during sync",
                        extra={"guild_id": guild.id, "channel_id": wc.channel_id},
                    )

            await self._db.add_audit_log(
                guild.id,
                interaction.user.id,
                "sync_history",
                {
                    "limit": capped_limit,
                    "scanned": scanned,
                    "added_count": aggregate.added_count,
                    "duplicate_count": aggregate.duplicate_count,
                    "unmatched_count": aggregate.unmatched_count,
                    "error_count": aggregate.error_count,
                },
            )

            await _send_response(
                interaction,
                (
                    f"History sync complete.\nScanned: {scanned}\n"
                    f"Added: {aggregate.added_count}\n"
                    f"Duplicates: {aggregate.duplicate_count}\n"
                    f"Needs review: {aggregate.unmatched_count}\n"
                    f"Errors: {aggregate.error_count}"
                ),
            )

        @sync_group.command(
            name="channel",
            description="Scan the most recent N messages in one channel.",
        )
        @app_commands.default_permissions(manage_guild=True)
        async def sync_channel(
            interaction: discord.Interaction,
            channel: discord.TextChannel | discord.ForumChannel,
            limit: app_commands.Range[int, 1, 5000],
        ) -> None:
            guild = _require_guild(interaction)
            if guild is None:
                await _send_response(interaction, "This command can only be used in a server.")
                return
            if not _is_manage_guild(interaction):
                await _send_response(
                    interaction, "You need Manage Server permission for this command."
                )
                return
            if channel.guild.id != guild.id:
                await _send_response(interaction, "That channel must be in this server.")
                return

            # Resolve per-channel playlist
            channel_playlist = await self._db.get_watched_channel_playlist(guild.id, channel.id)

            capped_limit = min(int(limit), self._settings.sync_history_max)
            await interaction.response.defer(ephemeral=True, thinking=True)

            scanned = 0
            aggregate = ProcessingSummary()

            # For forum channels, scan all visible threads
            if isinstance(channel, discord.ForumChannel):
                for thread in channel.threads:
                    try:
                        thread_scanned, thread_summary = await self._scan_channel_history(
                            guild=guild,
                            channel=thread,
                            limit=capped_limit,
                            actor_user_id=interaction.user.id,
                            source="sync_channel",
                            target_playlist_id=channel_playlist,
                        )
                        scanned += thread_scanned
                        aggregate.merge(thread_summary)
                    except discord.Forbidden:
                        pass
            else:
                try:
                    scanned, aggregate = await self._scan_channel_history(
                        guild=guild,
                        channel=channel,
                        limit=capped_limit,
                        actor_user_id=interaction.user.id,
                        source="sync_channel",
                        target_playlist_id=channel_playlist,
                    )
                except discord.Forbidden:
                    await _send_response(
                        interaction,
                        "I cannot read that channel history. Check View Channel and Read Message History permissions.",
                    )
                    return

            await self._db.add_audit_log(
                guild.id,
                interaction.user.id,
                "sync_channel",
                {
                    "channel_id": channel.id,
                    "limit": capped_limit,
                    "scanned": scanned,
                    "added_count": aggregate.added_count,
                    "duplicate_count": aggregate.duplicate_count,
                    "unmatched_count": aggregate.unmatched_count,
                    "error_count": aggregate.error_count,
                },
            )

            await _send_response(
                interaction,
                (
                    f"Channel sync complete for {channel.mention}.\nScanned: {scanned}\n"
                    f"Added: {aggregate.added_count}\n"
                    f"Duplicates: {aggregate.duplicate_count}\n"
                    f"Needs review: {aggregate.unmatched_count}\n"
                    f"Errors: {aggregate.error_count}"
                ),
            )

        self.tree.add_command(sync_group)

        unmatched_group = app_commands.Group(
            name="unmatched",
            description="Review low-confidence YouTube matches.",
        )

        @unmatched_group.command(name="list", description="List pending unmatched items.")
        async def unmatched_list(
            interaction: discord.Interaction, limit: app_commands.Range[int, 1, 25] = 10
        ) -> None:
            guild = _require_guild(interaction)
            if guild is None:
                await _send_response(interaction, "This command can only be used in a server.")
                return
            items = await self._db.list_unmatched_items(guild.id, status="pending", limit=int(limit))
            if not items:
                await _send_response(interaction, "No unmatched items are pending review.")
                return

            lines: list[str] = []
            for item in items:
                confidence = (
                    f"{item.confidence:.2f}" if item.confidence is not None else "n/a"
                )
                title = (item.youtube_title or "(no title)")[:70]
                candidate = item.candidate_name or "none"
                lines.append(
                    f"#{item.unmatched_id} | conf: {confidence} | yt: {title} | candidate: {candidate}"
                )
            await _send_response(
                interaction,
                "Pending unmatched items:\n" + "\n".join(lines),
            )

        @unmatched_group.command(name="approve", description="Approve an unmatched item.")
        @app_commands.default_permissions(manage_guild=True)
        async def unmatched_approve(
            interaction: discord.Interaction,
            id: int,
        ) -> None:
            guild = _require_guild(interaction)
            if guild is None:
                await _send_response(interaction, "This command can only be used in a server.")
                return
            if not _is_manage_guild(interaction):
                await _send_response(
                    interaction, "You need Manage Server permission for this command."
                )
                return

            try:
                result = await self._processor.approve_unmatched(
                    guild_id=guild.id,
                    unmatched_id=id,
                    reviewer_user_id=interaction.user.id,
                )
                await _send_response(interaction, result)
            except (ProcessorError, SpotifyClientError) as exc:
                await _send_response(interaction, f"Unable to approve item #{id}: {exc}")

        @unmatched_group.command(name="reject", description="Reject an unmatched item.")
        @app_commands.default_permissions(manage_guild=True)
        async def unmatched_reject(
            interaction: discord.Interaction,
            id: int,
        ) -> None:
            guild = _require_guild(interaction)
            if guild is None:
                await _send_response(interaction, "This command can only be used in a server.")
                return
            if not _is_manage_guild(interaction):
                await _send_response(
                    interaction, "You need Manage Server permission for this command."
                )
                return

            updated = await self._processor.reject_unmatched(
                guild_id=guild.id,
                unmatched_id=id,
                reviewer_user_id=interaction.user.id,
            )
            if updated:
                await _send_response(interaction, f"Rejected unmatched item #{id}.")
            else:
                await _send_response(interaction, f"Unmatched item #{id} was not found.")

        self.tree.add_command(unmatched_group)

        @self.tree.command(name="pause", description="Pause automatic link processing.")
        @app_commands.default_permissions(manage_guild=True)
        async def pause(interaction: discord.Interaction) -> None:
            guild = _require_guild(interaction)
            if guild is None:
                await _send_response(interaction, "This command can only be used in a server.")
                return
            if not _is_manage_guild(interaction):
                await _send_response(
                    interaction, "You need Manage Server permission for this command."
                )
                return
            await self._db.ensure_guild(guild.id, self._settings.default_post_summaries)
            await self._db.set_paused(guild.id, True)
            await self._db.add_audit_log(guild.id, interaction.user.id, "pause")
            await _send_response(interaction, "Automatic processing paused.")

        @self.tree.command(name="resume", description="Resume automatic link processing.")
        @app_commands.default_permissions(manage_guild=True)
        async def resume(interaction: discord.Interaction) -> None:
            guild = _require_guild(interaction)
            if guild is None:
                await _send_response(interaction, "This command can only be used in a server.")
                return
            if not _is_manage_guild(interaction):
                await _send_response(
                    interaction, "You need Manage Server permission for this command."
                )
                return
            await self._db.ensure_guild(guild.id, self._settings.default_post_summaries)
            await self._db.set_paused(guild.id, False)
            await self._db.add_audit_log(guild.id, interaction.user.id, "resume")
            await _send_response(interaction, "Automatic processing resumed.")

        @self.tree.command(name="status", description="Show bot status for this server.")
        async def status(interaction: discord.Interaction) -> None:
            guild = _require_guild(interaction)
            if guild is None:
                await _send_response(interaction, "This command can only be used in a server.")
                return

            await self._db.ensure_guild(guild.id, self._settings.default_post_summaries)
            guild_settings = await self._db.get_guild_settings(guild.id)
            counters = await self._db.get_status_counters(guild.id)
            watched = await self._db.list_watched_channels(guild.id)

            playlist_text = "Not configured"
            if guild_settings and guild_settings.target_playlist_id:
                playlist_text = (
                    f"https://open.spotify.com/playlist/{guild_settings.target_playlist_id}"
                )

            pause_state = "Yes" if guild_settings and guild_settings.paused else "No"
            post_summaries = (
                "On" if guild_settings and guild_settings.post_summaries else "Off"
            )
            ttl_text = "Off"
            if guild_settings and guild_settings.track_ttl_hours:
                ttl_text = f"{guild_settings.track_ttl_hours}h"
            watched_lines: list[str] = []
            for wc in watched:
                playlist_note = f" → `{wc.target_playlist_id}`" if wc.target_playlist_id else ""
                watched_lines.append(f"<#{wc.channel_id}>{playlist_note}")
            watched_list = ", ".join(watched_lines) or "(none)"

            await _send_response(
                interaction,
                (
                    f"Paused: {pause_state}\n"
                    f"Summary posts: {post_summaries}\n"
                    f"Track TTL: {ttl_text}\n"
                    f"Default playlist: {playlist_text}\n"
                    f"Watched channels: {watched_list}\n"
                    f"Processed messages: {counters['processed_messages']}\n"
                    f"Tracked playlist items: {counters['added_tracks']}\n"
                    f"Pending unmatched: {counters['pending_unmatched']}"
                ),
                ephemeral=False,
            )

        @self.tree.command(name="help", description="Show command reference and setup notes.")
        async def help_command(interaction: discord.Interaction) -> None:
            help_text = (
                "**OpenMusicBot Help**\n\n"
                "**Admin commands (Manage Server required):**\n"
                "- `/watch add <channel> [playlist_url]`: Watch a channel/forum. Threads auto-monitored. Optional per-channel playlist.\n"
                "- `/watch remove <channel>`: Stop watching a channel/forum.\n"
                "- `/playlist set <spotify_playlist_url>`: Set default guild playlist.\n"
                "- `/sync history <limit>`: Backfill watched channels.\n"
                "- `/sync channel <channel> <limit>`: Backfill one channel.\n"
                "- `/unmatched approve <id>`: Approve low-confidence match.\n"
                "- `/unmatched reject <id>`: Reject low-confidence match.\n"
                "- `/pause`: Pause automatic processing.\n"
                "- `/resume`: Resume automatic processing.\n"
                "- `/playlist ttl <hours>`: Set track expiry time (0 = off).\n"
                "- `/playlist cleanup`: Remove expired tracks now.\n"
                "- `/summary set <enabled>`: Enable/disable auto summary posts.\n"
                "- `/spotify auth_url [open_browser]`: Generate Spotify auth URL.\n"
                "- `/spotify auth_finish <code_or_redirect_url> [state]`: Save Spotify token.\n\n"
                "**Read-only commands:**\n"
                "- `/watch list`\n"
                "- `/playlist show`\n"
                "- `/unmatched list [limit]`\n"
                "- `/status`\n"
                "- `/summary show`\n"
                "- `/help`\n\n"
                "**Common setup checks:**\n"
                "- Bot scopes: `bot`, `applications.commands`\n"
                "- Privileged intent: Message Content enabled\n"
                "- Channel perms: View Channel, Read Message History, Send Messages\n"
                "- Spotify scopes: playlist read/modify private + public\n"
            )
            await _send_response(interaction, help_text, ephemeral=True)

        summary_group = app_commands.Group(
            name="summary",
            description="Configure source-channel summary posting.",
        )

        @summary_group.command(name="set", description="Enable/disable summary messages.")
        @app_commands.default_permissions(manage_guild=True)
        async def summary_set(interaction: discord.Interaction, enabled: bool) -> None:
            guild = _require_guild(interaction)
            if guild is None:
                await _send_response(interaction, "This command can only be used in a server.")
                return
            if not _is_manage_guild(interaction):
                await _send_response(
                    interaction, "You need Manage Server permission for this command."
                )
                return
            await self._db.ensure_guild(guild.id, self._settings.default_post_summaries)
            await self._db.set_post_summaries(guild.id, enabled)
            await self._db.add_audit_log(
                guild.id,
                interaction.user.id,
                "summary_set",
                {"enabled": enabled},
            )
            await _send_response(
                interaction,
                f"Summary posting is now {'enabled' if enabled else 'disabled'}.",
            )

        @summary_group.command(name="show", description="Show summary posting status.")
        async def summary_show(interaction: discord.Interaction) -> None:
            guild = _require_guild(interaction)
            if guild is None:
                await _send_response(interaction, "This command can only be used in a server.")
                return
            guild_settings = await self._db.get_guild_settings(guild.id)
            enabled = bool(guild_settings and guild_settings.post_summaries)
            await _send_response(
                interaction,
                f"Summary posting is {'enabled' if enabled else 'disabled'}.",
            )

        self.tree.add_command(summary_group)

        spotify_group = app_commands.Group(
            name="spotify",
            description="Spotify OAuth helper commands.",
        )

        @spotify_group.command(
            name="auth_url",
            description="Generate a Spotify authorization URL for this server.",
        )
        @app_commands.default_permissions(manage_guild=True)
        async def spotify_auth_url(
            interaction: discord.Interaction,
            open_browser: bool = False,
        ) -> None:
            guild = _require_guild(interaction)
            if guild is None:
                await _send_response(interaction, "This command can only be used in a server.")
                return
            if not _is_manage_guild(interaction):
                await _send_response(
                    interaction, "You need Manage Server permission for this command."
                )
                return

            await self._db.ensure_guild(guild.id, self._settings.default_post_summaries)
            state = secrets.token_urlsafe(24)
            expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)
            await self._db.create_spotify_auth_state(
                state=state,
                guild_id=guild.id,
                user_id=interaction.user.id,
                expires_at=expires_at,
            )
            auth_url = self._spotify.build_authorize_url(state=state, show_dialog=True)

            browser_note = ""
            if open_browser:
                opened = webbrowser.open(auth_url)
                browser_note = (
                    "\nOpened the browser on the bot host machine."
                    if opened
                    else "\nCould not auto-open browser on the bot host; open the URL manually."
                )

            await self._db.add_audit_log(
                guild.id,
                interaction.user.id,
                "spotify_auth_url",
                {"state_expires_at": expires_at.isoformat(), "open_browser": open_browser},
            )
            await _send_response(
                interaction,
                (
                    "Authorize Spotify using this URL (valid for 10 minutes):\n"
                    f"{auth_url}\n\n"
                    "After approving, copy the full redirect URL and run:\n"
                    "`/spotify auth_finish` with that URL."
                    f"{browser_note}"
                ),
            )

        @spotify_group.command(
            name="auth_finish",
            description="Exchange Spotify auth code and store token for this server.",
        )
        @app_commands.default_permissions(manage_guild=True)
        @app_commands.describe(
            code_or_redirect_url="Paste either the code or full redirect URL",
            state="Required if only code is provided",
        )
        async def spotify_auth_finish(
            interaction: discord.Interaction,
            code_or_redirect_url: str,
            state: str | None = None,
        ) -> None:
            guild = _require_guild(interaction)
            if guild is None:
                await _send_response(interaction, "This command can only be used in a server.")
                return
            if not _is_manage_guild(interaction):
                await _send_response(
                    interaction, "You need Manage Server permission for this command."
                )
                return

            code, resolved_state = _extract_code_and_state(code_or_redirect_url, state)
            if not code or not resolved_state:
                await _send_response(
                    interaction,
                    (
                        "Could not read code/state. Provide the full redirect URL "
                        "or provide both code and state."
                    ),
                )
                return

            is_valid, reason = await self._db.consume_spotify_auth_state(
                state=resolved_state,
                guild_id=guild.id,
                user_id=interaction.user.id,
            )
            if not is_valid:
                await _send_response(
                    interaction,
                    f"Authorization state is invalid: `{reason}`. Run `/spotify auth_url` again.",
                )
                return

            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                access_token, refresh_token, token_type, expires_at, scope = (
                    await self._spotify.exchange_authorization_code(code)
                )
                await self._db.save_spotify_token(
                    guild_id=guild.id,
                    access_token=access_token,
                    refresh_token=refresh_token,
                    token_type=token_type,
                    expires_at=expires_at,
                    scope=scope,
                )
            except SpotifyClientError as exc:
                await _send_response(interaction, f"Spotify authorization failed: {exc}")
                return

            await self._db.add_audit_log(
                guild.id,
                interaction.user.id,
                "spotify_auth_finish",
                {"scope": scope, "expires_at": expires_at.isoformat()},
            )
            await _send_response(
                interaction,
                "Spotify token saved for this server. You can now run `/playlist set`.",
            )

        self.tree.add_command(spotify_group)

        @self.tree.error
        async def on_tree_error(
            interaction: discord.Interaction, error: app_commands.AppCommandError
        ) -> None:
            self._logger.exception(
                "App command error",
                extra={
                    "guild_id": interaction.guild_id,
                    "user_id": interaction.user.id if interaction.user else None,
                    "error": str(error),
                },
            )
            await _send_response(
                interaction,
                "The command failed due to an unexpected error. Check logs for details.",
            )
