from __future__ import annotations

import asyncio
import logging

import aiohttp
import discord

from openmusicbot.config import Settings
from openmusicbot.database import Database
from openmusicbot.discord_commands import MusicBot
from openmusicbot.logging_utils import setup_logging, setup_pretty_logging
from openmusicbot.message_processor import MessageProcessor
from openmusicbot.spotify_client import SpotifyClient
from openmusicbot.youtube_resolver import YouTubeResolver


async def run_bot() -> None:
    settings = Settings.from_env()
    if settings.log_format == "json":
        setup_logging(settings.log_level)
    else:
        setup_pretty_logging(settings.log_level)
    logger = logging.getLogger("openmusicbot.main")
    logger.info(
        "Starting bot runtime",
        extra={
            "database_path": str(settings.database_path),
            "schema_path": str(settings.schema_path),
            "log_level": settings.log_level,
            "http_timeout_seconds": settings.http_timeout_seconds,
            "http_retry_attempts": settings.http_retry_attempts,
            "youtube_match_threshold": settings.youtube_match_threshold,
        },
    )

    database = Database(settings.database_path, settings.schema_path)
    await database.connect()
    logger.info("Database connected")

    timeout = aiohttp.ClientTimeout(total=settings.http_timeout_seconds)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        spotify = SpotifyClient(session=session, database=database, settings=settings)
        youtube = YouTubeResolver(
            session=session,
            timeout_seconds=settings.http_timeout_seconds,
            retry_attempts=settings.http_retry_attempts,
        )
        processor = MessageProcessor(
            database=database,
            spotify=spotify,
            youtube=youtube,
            settings=settings,
        )

        intents = discord.Intents.default()
        intents.guilds = True
        intents.messages = True
        # Required to inspect regular message text in on_message.
        # This is a privileged intent and must be enabled in the Discord Developer Portal
        # and in your bot's settings when running at scale.
        intents.message_content = True
        # Bot permissions needed in watched channels:
        # - View Channels
        # - Read Message History
        # - Send Messages
        # Slash commands also require the `applications.commands` OAuth scope.

        bot = MusicBot(
            settings=settings,
            database=database,
            processor=processor,
            spotify=spotify,
            intents=intents,
        )

        try:
            logger.info("Starting Discord client")
            await bot.start(settings.discord_token)
        finally:
            logger.info("Bot shutting down")
            await bot.close()

    await database.close()
    logger.info("Database closed")


def main() -> None:
    try:
        asyncio.run(run_bot())
    except KeyboardInterrupt:
        # Allow clean Ctrl+C shutdown without traceback noise.
        pass


if __name__ == "__main__":
    main()
