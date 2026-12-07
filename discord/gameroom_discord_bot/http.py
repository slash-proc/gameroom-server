import json
import re
import time

import aiohttp
from aiohttp import web
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .app import GameroomBot
from .config import bot_token_from_env
from .transport import HttpTransport

MAX_INTERACTION_BYTES = 64 * 1024

def valid_signature(body, signature, timestamp, public_key, *, now=None):
    if not re.fullmatch(r"[0-9]{10,12}", timestamp) or abs((time.time() if now is None else now) - int(timestamp)) > 300:
        return False
    if not re.fullmatch(r"[a-fA-F0-9]{128}", signature) or not re.fullmatch(r"[a-fA-F0-9]{64}", public_key):
        return False
    try:
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key))
        key.verify(bytes.fromhex(signature), timestamp.encode("ascii") + body)
        return True
    except (InvalidSignature, ValueError):
        return False


def interaction_handler(public_key, bot):
    """Return a route handler; the host owns bot/transport startup and cleanup.

    `bot` can also be a zero-argument provider when startup creates the instance
    after the application's routes are frozen. The size limit applies even when
    the host application accepts larger requests on its other routes.
    """
    async def interactions(request):
        if request.content_length is not None and request.content_length > MAX_INTERACTION_BYTES:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_INTERACTION_BYTES, actual_size=request.content_length)
        chunks, size = [], 0
        async for chunk in request.content.iter_chunked(8192):
            size += len(chunk)
            if size > MAX_INTERACTION_BYTES:
                raise web.HTTPRequestEntityTooLarge(max_size=MAX_INTERACTION_BYTES, actual_size=size)
            chunks.append(chunk)
        body = b"".join(chunks)
        if not valid_signature(body, request.headers.get("X-Signature-Ed25519", ""), request.headers.get("X-Signature-Timestamp", ""), public_key):
            return web.json_response({"error": "invalid_signature"}, status=401)
        try:
            payload = json.loads(body)
            if not isinstance(payload, dict):
                raise ValueError("Expected object")
        except (ValueError, UnicodeDecodeError):
            return web.json_response({"error": "invalid_json"}, status=400)
        try:
            active_bot = bot() if callable(bot) else bot
            reply = await active_bot.handle(payload)
        except (AttributeError, TypeError, KeyError):
            return web.json_response({"error": "invalid_interaction"}, status=400)
        return web.json_response(reply, headers={"Cache-Control": "no-store"})
    return interactions


def create_app(public_key, bot=None, *, config=None):
    app = web.Application(client_max_size=MAX_INTERACTION_BYTES)
    state = {"bot": bot}

    if bot is None:
        if config is None:
            raise ValueError("A bot or runtime configuration is required")

        async def runtime(application):
            connector = aiohttp.TCPConnector(ssl=config.tls())
            async with aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=15)) as session:
                state["bot"] = GameroomBot(config.server_url, config.control_token, config.application_id,
                                          HttpTransport(session), bot_token=bot_token_from_env())
                yield
                await state["bot"].close()
        app.cleanup_ctx.append(runtime)
    else:
        async def cleanup(application):
            await bot.close()
        app.on_cleanup.append(cleanup)

    async def health(request):
        return web.json_response({"ok": True}, headers={"Cache-Control": "no-store"})

    app.router.add_get("/health", health)
    app.router.add_post("/interactions", interaction_handler(public_key, lambda: state["bot"]))
    return app
