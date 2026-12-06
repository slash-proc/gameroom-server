import json
import os
from pathlib import Path
import ssl
import tempfile
import unittest
from unittest.mock import patch

from aiohttp import ClientSession, TCPConnector
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from websockets.asyncio.client import connect

from server.app import Broadcast
from server.core import ROOT
from tests.viewer_fixture import create_room


class DiscordResponse:
    status = 200

    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def json(self):
        return self.value


class DiscordApi:
    def __init__(self):
        self.calls = []
        self.identity = {"application": {"id": "123456789"}, "user": {"id": "100"}, "scopes": ["identify"]}
        self.instance = {"application_id": "123456789", "instance_id": "test-instance", "users": ["100"],
                         "location": {"guild_id": "700", "channel_id": "800"}}

    def request(self, method, url, *, headers=None, data=None):
        self.calls.append((method, url, headers, data))
        if url.endswith("/oauth2/token"):
            return DiscordResponse({"access_token": "fake-user-oauth", "expires_in": 3600})
        if url.endswith("/oauth2/@me"):
            return DiscordResponse(self.identity)
        if "/activity-instances/" in url:
            return DiscordResponse(self.instance)
        raise AssertionError("Unexpected Discord API request")


class ActivityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = ROOT / "build/test-activity"
        directory.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=directory)
        public = Ed25519PrivateKey.generate().public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
        self.environment = patch.dict(os.environ, {"DISCORD_ENABLED": "true", "DISCORD_APPLICATION_ID": "123456789",
            "DISCORD_PUBLIC_KEY": public, "DISCORD_GUILD_ID": "700", "DISCORD_CLIENT_SECRET": "fake-client-secret",
            "DISCORD_BOT_TOKEN": "fake-bot-token", "CONTROL_DIRECTORY": str(Path(self.temporary.name) / "control")})
        self.environment.start()
        self.server = await Broadcast().start("127.0.0.1", 0, Path(self.temporary.name) / "tls")
        self.origin = f'https://localhost:{self.server.sockets[0].getsockname()[1]}'
        self.tls = ssl.create_default_context(cafile=str(Path(self.temporary.name) / "tls/localhost.crt"))
        self.http = ClientSession(connector=TCPConnector(ssl=self.tls))
        self.activity = self.server.discord.activity
        self.discord = DiscordApi()
        self.activity.http = self.discord
        self.room, _ = await create_room(self.server, self.origin)
        self.room["status"] = "live"
        self.activity.bind(self.room["id"], "700", "800")

    async def asyncTearDown(self):
        await self.http.close()
        self.server.close()
        await self.server.wait_closed()
        self.environment.stop()
        self.temporary.cleanup()

    async def api(self, path, body=None, token=None):
        response = await self.http.request("GET" if body is None else "POST", self.origin + path, json=body,
                                           headers={"Authorization": f"Bearer {token}"} if token else {})
        async with response:
            return response.status, await response.json()

    async def auth(self):
        status, body = await self.api("/api/discord/activity/auth", {"code": "test-code", "code_verifier": "a" * 43})
        self.assertEqual(status, 200)
        self.assertEqual(body["access_token"], "fake-user-oauth")
        form = self.discord.calls[0][3]
        self.assertEqual(form["code_verifier"], "a" * 43)
        self.assertEqual(form["client_secret"], "fake-client-secret")
        return body["session_token"]

    async def test_authenticated_instance_uses_existing_readonly_media_path(self):
        status, _ = await self.api("/api/discord/activity/view", token=self.server.hub.admin_token)
        self.assertEqual(status, 401)
        token = await self.auth()
        status, _ = await self.api("/api/discord/activity/view", token=token)
        self.assertEqual(status, 403)
        status, view = await self.api("/api/discord/activity/join", {"instance_id": "test-instance", "user_id": "999"}, token)
        self.assertEqual(status, 200)
        self.assertEqual(view["room_id"], self.room["id"])
        self.assertNotIn("fake-client-secret", json.dumps(view))
        self.assertEqual(self.discord.calls[-1][2], {"Authorization": "Bot fake-bot-token"})
        async with connect(self.origin.replace("https:", "wss:") + f'/activity/watch/{view["room_id"]}', ssl=self.tls, proxy=None,
                           subprotocols=["gameroom", "token." + view["token"]]) as viewer:
            self.assertEqual(json.loads(await viewer.recv())["type"], "offline")
            await viewer.send('{"type":"keyboard"}')
            await viewer.wait_closed()
            self.assertEqual(viewer.close_code, 1008)
        replacement, _ = await create_room(self.server, self.origin)
        replacement["status"] = "live"
        self.activity.bind(replacement["id"], "700", "800")
        status, changed = await self.api("/api/discord/activity/view", token=token)
        self.assertEqual(status, 200)
        self.assertEqual(changed["room_id"], replacement["id"])
        await self.server.hub.stop(self.server.hub.devices[replacement["device_id"]], send_command=False)
        status, _ = await self.api("/api/discord/activity/view", token=token)
        self.assertEqual(status, 404)

    async def test_unverified_users_other_apps_guilds_and_expired_sessions_are_rejected(self):
        self.discord.identity["application"]["id"] = "999"
        status, _ = await self.api("/api/discord/activity/auth", {"code": "test-code", "code_verifier": "a" * 43})
        self.assertEqual(status, 403)
        self.discord.identity["application"]["id"] = "123456789"
        token = await self.auth()
        self.discord.instance["users"] = ["999"]
        status, _ = await self.api("/api/discord/activity/join", {"instance_id": "test-instance"}, token)
        self.assertEqual(status, 403)
        self.discord.instance["users"] = ["100"]
        self.discord.instance["location"]["guild_id"] = "999"
        status, _ = await self.api("/api/discord/activity/join", {"instance_id": "test-instance"}, token)
        self.assertEqual(status, 403)
        for session in self.activity.sessions.values():
            session["expires_at"] = 0
        status, _ = await self.api("/api/discord/activity/view", token=token)
        self.assertEqual(status, 401)

    async def test_proxy_routes_and_missing_setup_do_not_disable_browser_or_bot(self):
        async with self.http.get(self.origin + "/activity/") as response:
            self.assertEqual(response.status, 200)
            self.assertIn('src="/activity-player.js"', await response.text())
        async with self.http.get(self.origin + "/") as response:
            self.assertIn('src="/player.js"', await response.text())
        async with self.http.get(self.origin + "/activity/admin") as response:
            self.assertEqual(response.status, 404)
        status, auth = await self.api("/activity/api/discord/activity/auth", {"code": "test-code", "code_verifier": "a" * 43})
        self.assertEqual(status, 200)
        status, view = await self.api("/activity/api/discord/activity/join", {"instance_id": "test-instance"}, auth["session_token"])
        self.assertEqual(status, 200)
        self.assertEqual(view["room_id"], self.room["id"])
        self.discord.calls.clear()
        self.activity.client_secret = ""
        status, config = await self.api("/activity/api/discord/activity/config")
        self.assertEqual(status, 200)
        self.assertIn("DISCORD_CLIENT_SECRET", config["missing"])
        status, _ = await self.api("/activity/api/discord/activity/auth", {"code": "test-code", "code_verifier": "a" * 43})
        self.assertEqual(status, 503)
        self.assertFalse(self.discord.calls)
        self.assertIsNotNone(self.server.discord.bot)
