"""Optional Discord integration on the server's own listener and event loop."""
import asyncio
from dataclasses import dataclass
import logging
import os
import re

import aiohttp
from aiohttp import web

from .control import ApiError


LOG = logging.getLogger(__name__)


@dataclass
class DiscordIntegration:
    bot: object = None
    session: object = None


def attach_discord(app: web.Application, hub):
    # Imports and configuration checks run only when the feature is enabled.
    from gameroom_discord_bot.app import GameroomBot
    from gameroom_discord_bot.config import EmbeddedConfig
    from gameroom_discord_bot.http import interaction_handler
    from gameroom_discord_bot.registration import sync_guild_commands
    from gameroom_discord_bot.transport import HttpTransport, Response

    config = EmbeddedConfig.from_env()
    bot_token = os.environ.get("DISCORD_BOT_TOKEN", "")
    if bot_token and not re.fullmatch(r"[!-~]+", bot_token):
        raise ValueError("DISCORD_BOT_TOKEN must contain only printable ASCII without spaces")
    integration = DiscordIntegration()

    async def local_api(path, body=None):
        try:
            result = await hub.discord_api(path, body)
            return Response(202 if path == "/api/discord/stream" else 200, result)
        except ApiError as error:
            return Response(error.status, {"error": error.code, "message": error.message, **error.extra})

    async def runtime(application):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            integration.session = session
            transport = HttpTransport(session)
            integration.bot = GameroomBot("", "", config.application_id, transport, api_handler=local_api)
            sync = None
            missing = []
            if not bot_token:
                missing.append("DISCORD_BOT_TOKEN")
            if not hub.discord_guild_ids:
                missing.append("DISCORD_GUILD_IDS")
            if missing:
                LOG.info("Discord command sync skipped. Missing %s", " and ".join(missing))
            else:
                sync = asyncio.create_task(
                    sync_guild_commands(transport, config.application_id, bot_token, hub.discord_guild_ids)
                )
            try:
                yield
            finally:
                if sync is not None:
                    sync.cancel()
                    await asyncio.gather(sync, return_exceptions=True)
                await integration.bot.close()

    app.cleanup_ctx.append(runtime)
    app.router.add_post("/discord/interactions", interaction_handler(config.public_key, lambda: integration.bot))
    return integration
