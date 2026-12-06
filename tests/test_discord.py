"""Server-hosted Discord uses the same room and ownership state as the API."""
import asyncio
import json
import os
from pathlib import Path
import ssl
import tempfile
import time
import unittest
from unittest.mock import patch

from aiohttp import ClientSession, ClientTimeout, TCPConnector
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from websockets.asyncio.client import connect

from server.app import Broadcast
from server.core import ROOT
from tests.media import create_demo, packet, source_info


QUALITY = {"host": "10.2.3.4", "app_id": None, "width": 320, "height": 180,
           "fps": 30, "bitrate": 60000, "codec": "h264"}


class PlainHttpTests(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_discord_and_ingress_terminated_tls(self):
        work = ROOT / "build/test-http"
        work.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as directory:
            data = Path(directory)
            with patch.dict(os.environ, {"TLS_ENABLED": "0", "DISCORD_ENABLED": "0",
                                         "DISCORD_PUBLIC_KEY": "invalid", "DISCORD_APPLICATION_ID": "invalid",
                                         "CONTROL_DIRECTORY": str(data / "control")}):
                # Disabled Discord must work even when its package is absent.
                original_import = __import__
                def import_without_discord(name, *args, **kwargs):
                    if name.startswith("gameroom_discord_bot"):
                        raise AssertionError("Disabled feature imported Discord")
                    return original_import(name, *args, **kwargs)
                with patch("builtins.__import__", side_effect=import_without_discord):
                    server = await Broadcast().start("127.0.0.1", 0, data / "tls")
                try:
                    self.assertIsNone(server.discord)
                    self.assertFalse((data / "tls").exists(), "HTTP mode should not create a development certificate")
                    url = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}'
                    async with ClientSession() as client:
                        async with client.get(url + "/health") as response:
                            self.assertEqual(response.status, 200)
                            self.assertTrue((await response.json())["ok"])
                        async with client.get(url + "/") as response:
                            self.assertIn("Gameroom", await response.text())
                        async with client.post(url + "/discord/interactions", json={"type": 1}) as response:
                            self.assertEqual(response.status, 404)
                        for path in ("/activity", "/activity/", "/activity-player.js", "/discord-sdk.js", "/api/discord/activity/config"):
                            async with client.get(url + path) as response:
                                self.assertEqual(response.status, 404)
                finally:
                    server.close()
                    await server.wait_closed()


class RecordingDiscord:
    def __init__(self):
        self.calls = []

    async def request(self, method, url, *, headers=None, body=None):
        from gameroom_discord_bot.transport import Response
        if not url.startswith("https://discord.com/api/v10/webhooks/"):
            raise AssertionError("Embedded control unexpectedly used an HTTP API request")
        self.calls.append((method, url, body))
        return Response(200, {})


class EmbeddedDiscordTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.video, _ = create_demo(ROOT / "build/test-discord-media", 320, 180, 30, 1)

    async def asyncSetUp(self):
        work = ROOT / "build/test-discord"
        work.mkdir(parents=True, exist_ok=True)
        self.directory = tempfile.TemporaryDirectory(dir=work)
        data = Path(self.directory.name)
        self.key = Ed25519PrivateKey.generate()
        public = self.key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
        self.environment = patch.dict(os.environ, {"DISCORD_ENABLED": "true", "TLS_ENABLED": "1",
            "DISCORD_APPLICATION_ID": "123456789", "DISCORD_PUBLIC_KEY": public,
            "CONTROL_DIRECTORY": str(data / "control"), "PUBLIC_URL": "https://watch.example.com"})
        self.environment.start()
        for field in ("GAMEROOM_URL", "DISCORD_BOT_TOKEN", "BOT_CONTROL_TOKEN"):
            os.environ.pop(field, None)
        self.broadcast = Broadcast()
        self.server = await self.broadcast.start("127.0.0.1", 0, data / "tls")
        self.hub = self.broadcast.control
        self.integration = self.server.discord
        self.bot = self.integration.bot
        self.transport = RecordingDiscord()
        self.bot.transport = self.transport
        self.tls = ssl.create_default_context(cafile=str(data / "tls/localhost.crt"))
        self.port = self.server.sockets[0].getsockname()[1]
        self.url = f"https://localhost:{self.port}"
        self.ws_url = f"wss://localhost:{self.port}"
        self.http = ClientSession(connector=TCPConnector(ssl=self.tls), timeout=ClientTimeout(total=5))
        self.clients = []
        self.sequence = 0

    async def asyncTearDown(self):
        for client in self.clients:
            await client.close()
        await self.http.close()
        self.server.close()
        await self.server.wait_closed()
        self.environment.stop()
        self.directory.cleanup()

    async def interaction(self, data, owner="100", interaction_type=2, guild_id=None, channel_id=None):
        self.sequence += 1
        payload = {"type": interaction_type, "id": str(self.sequence), "token": "test-interaction-token",
                   "application_id": "123456789", "member": {"user": {"id": owner}}, "data": data}
        if guild_id is not None:
            payload["guild_id"] = guild_id
        if channel_id is not None:
            payload["channel_id"] = channel_id
        body = json.dumps(payload).encode()
        timestamp = str(int(time.time()))
        headers = {"Content-Type": "application/json", "X-Signature-Timestamp": timestamp,
                   "X-Signature-Ed25519": self.key.sign(timestamp.encode() + body).hex()}
        async with self.http.post(self.url + "/discord/interactions", data=body, headers=headers) as response:
            self.assertEqual(response.status, 200)
            return await response.json()

    async def message(self, client, kind):
        for _ in range(25):
            item = json.loads(await asyncio.wait_for(client.recv(), 3))
            if item["type"] == kind:
                return item
        self.fail(f"No {kind} message")

    async def relay(self, saved=True, allow=True):
        async with self.http.post(self.url + "/api/admin/enrollments", json={"name": "Embedded test"},
                                 headers={"Authorization": f"Bearer {self.hub.admin_token}", "X-Gameroom-Admin": "1"}) as response:
            self.assertEqual(response.status, 201)
            invitation = await response.json()
        # Only the one-use invitation is sent by the presenter.
        async with self.http.post(self.url + "/api/devices", json={"enrollment_token": invitation["enrollment_token"]}) as response:
            self.assertEqual(response.status, 201)
            device = await response.json()
        client = await connect(self.ws_url + "/control", ssl=self.tls, proxy=None,
                               additional_headers={"Authorization": f'Bearer {device["device_token"]}'})
        self.clients.append(client)
        await self.message(client, "connected")
        await client.send(json.dumps({"type": "hello", "settings": QUALITY, "saved": saved,
                                      "presets": [], "allow_discord": allow}))
        await self.message(client, "state")
        await client.send('{"type":"action","action":"link"}')
        code = (await self.message(client, "link"))["code"]
        await self.interaction({"name": "linkrelay", "options": [{"name": "code", "value": code}]})
        await asyncio.wait_for(self.bot.idle(), 5)
        self.assertEqual(self.hub.devices[device["device_id"]]["discord_user_id"], "100")
        return device, client

    async def test_enrollment_token_connects_and_links_without_admin_token(self):
        device, control = await self.relay()
        self.assertEqual(self.hub.devices[device["device_id"]]["discord_user_id"], "100")
        await self.interaction({"name": "stream"})
        command = await self.message(control, "command")
        self.assertEqual(command["action"], "start")
        await self.interaction({"name": "stopstream"})
        await asyncio.wait_for(self.bot.idle(), 5)
        self.assertFalse(self.hub.rooms)

    async def test_startstream_enrolls_guild_member_and_continues_without_admin(self):
        self.hub.discord_guild_id = "987654321"
        self.bot.pause = lambda _: asyncio.sleep(0.01)
        reply = await self.interaction({"name": "startstream"}, guild_id="987654321")
        self.assertEqual(reply, {"type": 5, "data": {"flags": 64}})
        async with asyncio.timeout(5):
            while not any("Enrollment token:" in call[2].get("content", "") for call in self.transport.calls):
                await asyncio.sleep(0.01)
        delivery = next(body for method, _, body in self.transport.calls if "Enrollment token:" in body.get("content", ""))
        token = delivery["content"].split("```\n", 1)[1].split("\n```", 1)[0]
        self.assertIn("https://watch.example.com", delivery["content"])
        self.assertNotIn(self.hub.admin_token, delivery["content"])
        self.assertFalse(any(method == "POST" for method, _, _ in self.transport.calls))
        async with self.http.post(self.url + "/api/devices", json={"enrollment_token": token}) as response:
            self.assertEqual(response.status, 201)
            device = await response.json()
        self.assertEqual(self.hub.devices[device["device_id"]]["discord_user_id"], "100")
        async with self.http.post(self.url + "/api/devices", json={"enrollment_token": token}) as response:
            self.assertEqual(response.status, 401)
        control = await connect(self.ws_url + "/control", ssl=self.tls, proxy=None,
                                additional_headers={"Authorization": f'Bearer {device["device_token"]}'})
        self.clients.append(control)
        await self.message(control, "connected")
        await control.send(json.dumps({"type": "hello", "settings": QUALITY, "saved": True, "presets": [], "allow_discord": True}))
        command = await self.message(control, "command")
        publisher = await connect(self.ws_url + "/ingest/" + command["room_id"], ssl=self.tls, proxy=None,
                                  additional_headers={"Authorization": f'Bearer {device["device_token"]}'})
        self.clients.append(publisher)
        await publisher.send(source_info("Discord enrolled presenter", 320, 180, 30))
        await publisher.send(packet(1, self.video[0], 0, 33333, key=True))
        await asyncio.wait_for(self.bot.idle(), 5)
        self.assertFalse(self.bot.enrolling)
        public = [body for method, _, body in self.transport.calls if method == "POST"]
        self.assertEqual(len(public), 1)
        self.assertNotIn(token, json.dumps(public))
        count = len(self.hub.enrollments)
        for owner, guild in (("200", "111111111"), ("300", None)):
            await self.interaction({"name": "startstream"}, owner=owner, guild_id=guild)
            await asyncio.wait_for(self.bot.idle(), 5)
        self.assertEqual(len(self.hub.enrollments), count, "Other Discord servers and DMs must not issue invitations")

    async def test_shared_listener_signatures_and_cleanup(self):
        self.assertIsNotNone(self.bot)
        async with self.http.post(self.url + "/discord/interactions", json={"type": 1}) as response:
            self.assertEqual(response.status, 401)
        reply = await self.interaction({}, interaction_type=1)
        self.assertEqual(reply, {"type": 1})
        session = self.integration.session
        self.server.close()
        await self.server.wait_closed()
        self.assertTrue(session.closed)
        self.assertFalse(self.bot.jobs)

    async def test_signed_commands_use_local_rooms_and_preserve_ownership(self):
        device, control = await self.relay()
        reply = await self.interaction({"name": "stream"})
        self.assertEqual(reply, {"type": 5, "data": {"flags": 64}})
        command = await self.message(control, "command")
        self.assertEqual(command["settings"], QUALITY)
        room_id = command["room_id"]
        publisher = await connect(self.ws_url + "/ingest/" + room_id, ssl=self.tls, proxy=None,
                                  additional_headers={"Authorization": f'Bearer {device["device_token"]}'})
        self.clients.append(publisher)
        await publisher.send(source_info("Embedded Discord", 320, 180, 30))
        await publisher.send(packet(1, self.video[0], 0, 33333, key=True))
        await asyncio.wait_for(self.bot.idle(), 5)
        self.assertEqual(self.hub.rooms[room_id]["status"], "live")
        public = [body for method, _, body in self.transport.calls if method == "POST"]
        self.assertEqual(len(public), 1)
        self.assertIn("https://watch.example.com/r/", public[0]["components"][0]["components"][0]["url"])
        await self.interaction({"name": "stopstream"}, owner="200")
        await asyncio.wait_for(self.bot.idle(), 5)
        self.assertIn(room_id, self.hub.rooms, "An unlinked Discord account stopped another relay")
        self.assertEqual(len([c for c in self.transport.calls if c[0] == "POST"]), 1)
        await self.interaction({"name": "stopstream"})
        await asyncio.wait_for(self.bot.idle(), 5)
        self.assertNotIn(room_id, self.hub.rooms)

    async def test_activity_button_launch_does_not_change_browser_viewing(self):
        device, control = await self.relay()
        await self.interaction({"name": "startstream"})
        command = await self.message(control, "command")
        room_id = command["room_id"]
        publisher = await connect(self.ws_url + "/ingest/" + room_id, ssl=self.tls, proxy=None,
                                  additional_headers={"Authorization": f'Bearer {device["device_token"]}'})
        self.clients.append(publisher)
        await publisher.send(source_info("Activity button", 320, 180, 30))
        await publisher.send(packet(1, self.video[0], 0, 33333, key=True))
        await asyncio.wait_for(self.bot.idle(), 5)
        public = next(body for method, _, body in self.transport.calls if method == "POST")
        controls = public["components"][0]["components"]
        self.assertEqual([item["label"] for item in controls], ["Watch in browser", "Watch in Discord"])
        click = {"custom_id": "activity:" + room_id}
        unavailable = await self.interaction(click, owner="200", interaction_type=3, guild_id="700", channel_id="800")
        self.assertEqual(unavailable["type"], 4)
        self.assertEqual(unavailable["data"]["flags"], 64)
        self.assertIn("DISCORD_CLIENT_SECRET", unavailable["data"]["content"])
        activity = self.integration.activity
        activity.client_secret, activity.bot_token = "fake-secret", "fake-token"
        self.hub.discord_guild_id = "700"
        launched = await self.interaction(click, owner="200", interaction_type=3, guild_id="700", channel_id="800")
        self.assertEqual(launched, {"type": 12})
        self.assertEqual(activity.bindings["700", "800"]["room_id"], room_id)
        wrong = await self.interaction(click, owner="200", interaction_type=3, guild_id="999", channel_id="800")
        self.assertEqual(wrong["type"], 4)
        self.assertEqual(self.hub.rooms[room_id]["status"], "live")

    async def test_settings_required_and_discord_preference_share_hub_validation(self):
        device, control = await self.relay(saved=False)
        await self.interaction({"name": "stream"})
        await asyncio.wait_for(self.bot.idle(), 5)
        self.assertFalse(self.hub.rooms)
        self.assertTrue(self.bot.sessions, "The local 409 must produce Discord's setup form")
        self.hub.devices[device["device_id"]]["allow_discord"] = False
        await self.interaction({"name": "stream"})
        await asyncio.wait_for(self.bot.idle(), 5)
        self.assertFalse(self.hub.rooms)
        self.assertIn("disabled", self.transport.calls[-1][2]["content"])


if __name__ == "__main__":
    unittest.main()
