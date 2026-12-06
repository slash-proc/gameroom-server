"""Optional Discord integration on the server's own listener and event loop."""
from dataclasses import dataclass

import aiohttp
from aiohttp import web

from .control import ApiError


@dataclass
class DiscordIntegration:
    bot: object = None
    session: object = None


def attach_discord(app: web.Application, hub):
    # Imports and configuration checks run only when the feature is enabled.
    from gameroom_discord_bot.app import GameroomBot
    from gameroom_discord_bot.config import EmbeddedConfig
    from gameroom_discord_bot.http import interaction_handler
    from gameroom_discord_bot.transport import HttpTransport, Response

    config = EmbeddedConfig.from_env()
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
            integration.bot = GameroomBot("", "", config.application_id, HttpTransport(session), api_handler=local_api)
            try:
                yield
            finally:
                await integration.bot.close()

    app.cleanup_ctx.append(runtime)
    app.router.add_post("/discord/interactions", interaction_handler(config.public_key, lambda: integration.bot))
    return integration
