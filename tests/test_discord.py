"""Server-hosted Discord uses the same room and ownership state as the API."""
import asyncio
import base64
from copy import deepcopy
import json
import os
from pathlib import Path
import ssl
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from aiohttp import ClientSession, ClientTimeout, TCPConnector
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from websockets.asyncio.client import connect

from server.app import Broadcast
from server.control import ApiError, ControlHub
from server.core import ROOT
from tests.media import create_demo, packet, source_info


QUALITY = {"host": "10.2.3.4", "app_id": None, "width": 320, "height": 180,
           "fps": 30, "bitrate": 60000, "codec": "h264"}


class EnrollmentConfigTests(unittest.TestCase):
    def test_legacy_guild_and_invalid_guild_list(self):
        work = ROOT / "build/test-discord"
        work.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as directory:
            with patch.dict(os.environ, {"DISCORD_GUILD_ID": "123", "DISCORD_GUILD_IDS": ""}):
                self.assertEqual(ControlHub(directory, None).discord_guild_ids, {"123"})
            for value in ("123,", "123, abc", "123,,456"):
                with self.subTest(value=value), patch.dict(os.environ, {"DISCORD_GUILD_IDS": value}):
                    with self.assertRaisesRegex(ValueError, "DISCORD_GUILD_IDS"):
                        ControlHub(directory, None)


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
                with patch("builtins.__import__", side_effect=import_without_discord), self.assertLogs("server.http") as logs:
                    server = await Broadcast().start("127.0.0.1", 0, data / "tls")
                try:
                    self.assertIsNone(server.discord)
                    self.assertIn("Discord command sync skipped. DISCORD_ENABLED is off", logs.output[0])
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
                finally:
                    server.close()
                    await server.wait_closed()


class DiscordCommandSyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_updates_only_stale_commands_in_configured_guilds(self):
        from gameroom_discord_bot.commands import COMMANDS

        base = "https://discord.com/api/v10/applications/123456789/guilds/"
        current_url = base + "111/commands"
        unavailable_url = base + "222/commands"
        stale_url = base + "333/commands"
        query = "?with_localizations=true"
        current = deepcopy(COMMANDS)[::-1]
        for command in current:
            command.update(id="444", application_id="123456789", guild_id="111", version="555",
                           nsfw=False, default_member_permissions=None)
            command.setdefault("options", [])
        stale = deepcopy(COMMANDS)
        stale[0]["options"] = [{"name": "preset", "description": "Presenter preset", "type": 3}]
        responses = {
            ("GET", current_url + query): (200, current),
            ("GET", unavailable_url + query): (403, {"message": "Missing Access"}),
            ("GET", stale_url + query): (200, stale),
            ("PUT", stale_url): (200, COMMANDS),
        }
        calls = []
        synced = asyncio.Event()

        def request(method, url, *, headers, json):
            self.assertEqual(headers["Authorization"], "Bot fixture-discord-token")
            calls.append((method, url, json))
            status, body = responses[method, url]
            response = MagicMock(status=status, json=AsyncMock(return_value=body))
            context = MagicMock()
            context.__aenter__.return_value = response
            if method == "PUT":
                context.__aexit__.side_effect = lambda *_: synced.set()
            return context

        work = ROOT / "build/test-discord"
        work.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as directory:
            data = Path(directory)
            with patch.dict(os.environ, {
                "DISCORD_ENABLED": "1", "TLS_ENABLED": "0", "DISCORD_APPLICATION_ID": "123456789",
                "DISCORD_PUBLIC_KEY": "ab" * 32, "DISCORD_BOT_TOKEN": "fixture-discord-token",
                "DISCORD_GUILD_IDS": "333,111,222", "DISCORD_GUILD_ID": "999",
                "CONTROL_DIRECTORY": str(data / "control"),
            }), patch.object(ClientSession, "request", side_effect=request), self.assertLogs(
                "gameroom_discord_bot.registration", level="INFO"
            ) as logs:
                async with await Broadcast().start("127.0.0.1", 0, data / "tls"):
                    await asyncio.wait_for(synced.wait(), 5)
        self.assertEqual(calls, [
            ("GET", current_url + query, None),
            ("GET", unavailable_url + query, None),
            ("GET", stale_url + query, None),
            ("PUT", stale_url, COMMANDS),
        ])
        self.assertEqual([(record.levelname, record.getMessage()) for record in logs.records], [
            ("INFO", "Checking Discord commands for application 123456789 across 3 configured servers"),
            ("INFO", "Discord commands already current for server 111"),
            ("WARNING", "Discord command sync failed for server 222. reading commands returned HTTP 403"),
            ("INFO", "Discord commands updated for server 333"),
        ])

    async def test_startup_logs_missing_sync_settings_without_contacting_discord(self):
        work = ROOT / "build/test-discord"
        work.mkdir(parents=True, exist_ok=True)
        for token, guilds, missing in (
            ("", "111", "DISCORD_BOT_TOKEN"),
            ("fixture-discord-token", "", "DISCORD_GUILD_IDS"),
            ("", "", "DISCORD_BOT_TOKEN and DISCORD_GUILD_IDS"),
        ):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory(dir=work) as directory:
                data = Path(directory)
                with patch.dict(os.environ, {
                    "DISCORD_ENABLED": "1", "TLS_ENABLED": "0", "DISCORD_APPLICATION_ID": "123456789",
                    "DISCORD_PUBLIC_KEY": "ab" * 32, "DISCORD_BOT_TOKEN": token,
                    "DISCORD_GUILD_IDS": guilds, "DISCORD_GUILD_ID": "",
                    "CONTROL_DIRECTORY": str(data / "control"),
                }), patch.object(ClientSession, "request") as request, self.assertLogs("server.discord") as logs:
                    async with await Broadcast().start("127.0.0.1", 0, data / "tls") as server:
                        self.assertIsNotNone(server.discord.bot)
                request.assert_not_called()
                self.assertEqual([record.getMessage() for record in logs.records], [
                    f"Discord command sync skipped. Missing {missing}",
                ])


class RecordingDiscord:
    def __init__(self):
        self.calls = []

    async def request(self, method, url, *, headers=None, body=None):
        from gameroom_discord_bot.transport import Response
        if url.startswith("https://discord.com/api/v10/channels/"):
            if headers.get("Authorization") != "Bot fixture-discord-token":
                raise AssertionError("Channel messages require the Discord bot token")
        elif not url.startswith("https://discord.com/api/v10/webhooks/"):
            raise AssertionError("Embedded control unexpectedly used an HTTP API request")
        self.calls.append((method, url, body))
        if method == "POST":
            return Response(200, {"id": "777"})
        if method == "DELETE":
            return Response(204, {})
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
            "DISCORD_GUILD_IDS": "987654321, 987654322", "DISCORD_GUILD_ID": "987654323",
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

    async def interaction(self, data, owner="100", interaction_type=2, guild_id=None, channel_id="888", nickname=None):
        self.sequence += 1
        payload = {"type": interaction_type, "id": str(self.sequence), "token": f"test-interaction-{self.sequence}",
                   "application_id": "123456789", "member": {"user": {"id": owner, "username": f"streamer-{owner}"}},
                   "data": data}
        if guild_id is not None:
            payload["guild_id"] = guild_id
        if channel_id is not None:
            payload["channel_id"] = channel_id
        if nickname:
            payload["member"]["nick"] = nickname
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

    async def connect_presenter(self, device, allow=True):
        client = await connect(self.ws_url + "/control", ssl=self.tls, proxy=None,
                               additional_headers={"Authorization": f'Bearer {device["device_token"]}'})
        self.clients.append(client)
        connected = await self.message(client, "connected")
        if device.get("name_locked"):
            self.assertTrue(connected["name_locked"])
            self.assertEqual(connected["name"], device["name"])
        await client.send(json.dumps({"type": "hello", "settings": QUALITY, "saved": False,
                                       "name": "Ignored local name", "presets": [], "allow_discord": allow,
                                       "stream_password": "presenter-only-password"}))
        self.assertEqual((await self.message(client, "state"))["status"], "connected")
        return client

    async def disconnect_presenter(self, device, client):
        await client.close()
        async with asyncio.timeout(5):
            while self.hub.devices[device["device_id"]].get("socket"):
                await asyncio.sleep(0.01)

    async def relay(self, allow=True):
        async with self.http.post(self.url + "/api/admin/enrollments", json={"name": "Embedded test"},
                                 headers={"Authorization": f"Bearer {self.hub.admin_token}", "X-Gameroom-Admin": "1"}) as response:
            self.assertEqual(response.status, 201)
            invitation = await response.json()
        # Only the one-use invitation is sent by the presenter.
        async with self.http.post(self.url + "/api/devices", json={"enrollment_token": invitation["enrollment_token"]}) as response:
            self.assertEqual(response.status, 201)
            device = await response.json()
        client = await self.connect_presenter(device, allow)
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
        self.assertEqual(self.hub.rooms[command["room_id"]]["status"], "offline")

    async def request_enrollment(self, owner, guild_id):
        first_call = len(self.transport.calls)
        reply = await self.interaction({"name": "stream"}, owner=owner, guild_id=guild_id)
        webhook = f"https://discord.com/api/v10/webhooks/123456789/test-interaction-{self.sequence}"
        self.assertEqual(reply, {"type": 5, "data": {"flags": 64}})
        async with asyncio.timeout(5):
            while not any("**Token**\n```" in call[2].get("content", "") for call in self.transport.calls[first_call:]):
                await asyncio.sleep(0.01)
        method, url, delivery = next(call for call in self.transport.calls[first_call:]
                                     if "**Token**\n```" in call[2].get("content", ""))
        self.assertEqual((method, url), ("PATCH", webhook + "/messages/@original"))
        token = delivery["content"].split("**Token**\n```\n", 1)[1].split("\n```", 1)[0]
        self.assertIn("**Server URL**\n```\nhttps://watch.example.com\n```\n", delivery["content"])
        self.assertIn("the **Server URL** and **Token**, then select **Connect**.", delivery["content"])
        self.assertNotIn(self.hub.admin_token, delivery["content"])
        self.assertFalse(any(method == "POST" for method, _, _ in self.transport.calls[first_call:]))
        return token, webhook, first_call

    async def enroll_and_stream(self, owner, guild_id, previous_token=None):
        token, webhook, first_call = await self.request_enrollment(owner, guild_id)
        if previous_token is not None:
            self.assertNotEqual(token, previous_token)
            async with self.http.post(self.url + "/api/devices", json={"enrollment_token": previous_token}) as response:
                self.assertEqual(response.status, 401, "The old token must be revoked before the new reply")
        async with self.http.post(self.url + "/api/devices", json={"enrollment_token": token}) as response:
            self.assertEqual(response.status, 201)
            device = await response.json()
        self.assertEqual(device["name"], f"streamer-{owner}")
        self.assertTrue(device["name_locked"])
        self.assertEqual(self.hub.devices[device["device_id"]]["discord_user_id"], owner)
        async with self.http.post(self.url + "/api/devices", json={"enrollment_token": token}) as response:
            self.assertEqual(response.status, 401)
        control = await self.connect_presenter(device)
        self.assertEqual(self.hub.devices[device["device_id"]]["name"], f"streamer-{owner}")
        # This test polls enrollment every 10 ms. Let the bot observe Connect.
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(control.recv(), 0.1)
        self.assertNotIn("room_id", self.hub.devices[device["device_id"]],
                         "Connecting with a Discord token must leave this presenter idle")
        self.assertFalse(any(method == "POST" for method, _, _ in self.transport.calls[first_call:]))

        await control.send('{"type":"action","action":"start"}')
        command = await self.message(control, "command")
        self.assertEqual(command["action"], "start")
        self.assertEqual((await self.message(control, "state"))["status"], "starting")
        if previous_token is not None:
            stopped_room = command["room_id"]
            await control.send('{"type":"action","action":"stop"}')
            self.assertEqual((await self.message(control, "command"))["action"], "stop")
            self.assertEqual((await self.message(control, "state"))["status"], "stopped")
            await asyncio.sleep(0.03)
            self.assertTrue(self.bot.enrolling, "Keep waiting if capture stops before producing video")
            await control.send('{"type":"action","action":"start"}')
            command = await self.message(control, "command")
            self.assertEqual(command["room_id"], stopped_room)
            self.assertEqual((await self.message(control, "state"))["status"], "starting")
        self.assertFalse(any(method == "POST" for method, _, _ in self.transport.calls[first_call:]))
        publisher = await connect(self.ws_url + "/ingest/" + command["room_id"], ssl=self.tls, proxy=None,
                                  additional_headers={"Authorization": f'Bearer {device["device_token"]}'})
        self.clients.append(publisher)
        await publisher.send(source_info("Discord enrolled presenter", 320, 180, 30))
        await publisher.send(packet(1, self.video[0], 0, 33333, key=True))
        live = await self.message(control, "state")
        self.assertEqual(live["status"], "live")
        await asyncio.wait_for(self.bot.idle(), 5)
        self.assertFalse(self.bot.enrolling)
        deliveries = [(method, url, body) for method, url, body in self.transport.calls[first_call:]
                      if url.startswith(webhook)]
        public = [(url, body) for method, url, body in deliveries if method == "POST"]
        self.assertEqual(len(public), 1)
        self.assertEqual(public[0][0], webhook + "?wait=true")
        self.assertEqual(public[0][1]["flags"], 0)
        button = public[0][1]["components"][0]["components"][0]
        self.assertEqual(button["custom_id"], f'watch:{live["room_id"]}:{guild_id}:888:{int(previous_token is not None)}')
        self.assertNotIn("url", button, "The public button must not carry a viewing grant")
        self.assertEqual(deliveries[-2][0], "PATCH")
        self.assertNotIn(token, deliveries[-2][2]["content"])
        self.assertNotIn(token, json.dumps(public))
        invitation = next(record for record in self.hub.enrollments.values()
                          if record.get("device_id") == device["device_id"])
        other_guild = next(guild for guild in self.hub.discord_guild_ids if guild != guild_id)
        with self.assertRaises(ApiError) as wrong_guild:
            await self.hub.discord_api("/api/discord/enrollment-status", {
                "user_id": owner, "guild_id": other_guild, "enrollment_id": invitation["id"],
            })
        self.assertEqual(wrong_guild.exception.code, "enrollment_not_found")

    async def test_stream_replaces_pending_enrollment_and_replies_in_each_authorized_guild(self):
        self.bot.pause = lambda _: asyncio.sleep(0.01)
        previous_token, _, _ = await self.request_enrollment("100", "987654321")
        await self.enroll_and_stream("100", "987654322", previous_token)
        await self.enroll_and_stream("200", "987654321")
        count = len(self.hub.enrollments)
        for owner, guild in (("300", "987654323"), ("400", "111111111"), ("500", None)):
            await self.interaction({"name": "stream"}, owner=owner, guild_id=guild)
            await asyncio.wait_for(self.bot.idle(), 5)
            self.assertIn("authorized Discord server", self.transport.calls[-1][2]["content"])
        self.assertEqual(len(self.hub.enrollments), count, "Other Discord servers and DMs must not issue invitations")
        self.assertEqual(len([call for call in self.transport.calls if call[0] == "POST"]), 2)

    async def test_discord_enrollment_locks_the_verified_username_on_connect(self):
        token, _, _ = await self.request_enrollment("300", "987654321")
        async with self.http.post(self.url + "/api/devices", json={"enrollment_token": token, "name": "Local name"}) as response:
            self.assertEqual(response.status, 201)
            device = await response.json()
        target = self.ws_url + "/control"
        headers = {"Authorization": f'Bearer {device["device_token"]}'}
        async with connect(target, ssl=self.tls, proxy=None, additional_headers=headers) as control:
            connected = await self.message(control, "connected")
        enrollment = {field: device[field] for field in ("device_id", "name", "name_locked")}
        expected = {"device_id": device["device_id"], "name": "streamer-300", "name_locked": True}
        self.assertEqual(enrollment, expected)
        self.assertEqual(connected, {"type": "connected", **expected})
        if output := os.environ.get("GAMEROOM_IDENTITY_TRANSCRIPT"):
            Path(output).write_text(json.dumps({"enrollment": enrollment, "connected": connected}, indent=2) + "\n")

    async def test_disconnected_account_can_enroll_a_replacement_presenter(self):
        device, control = await self.relay()
        await self.disconnect_presenter(device, control)
        count = len(self.hub.enrollments)
        with self.assertRaises(ApiError) as failure:
            await self.hub.discord_api("/api/discord/stream", {"user_id": "100", "guild_id": "111111111"})
        self.assertEqual(failure.exception.code, "relay_offline")
        self.assertEqual(len(self.hub.enrollments), count)

        await self.enroll_and_stream("100", "987654321")
        self.assertNotIn("discord_user_id", self.hub.devices[device["device_id"]])

    async def test_saved_presenter_can_reconnect_and_announce_without_redeeming_new_token(self):
        device, control = await self.relay()
        await self.disconnect_presenter(device, control)
        token, webhook, first_call = await self.request_enrollment("100", "987654321")
        self.assertIn("**Connect** to use your saved profile", self.transport.calls[first_call][2]["content"])

        control = await self.connect_presenter(device)
        await control.send('{"type":"action","action":"start"}')
        command = await self.message(control, "command")
        self.assertFalse(any(method == "POST" for method, _, _ in self.transport.calls[first_call:]))
        publisher = await connect(self.ws_url + "/ingest/" + command["room_id"], ssl=self.tls, proxy=None,
                                  additional_headers={"Authorization": f'Bearer {device["device_token"]}'})
        self.clients.append(publisher)
        await publisher.send(source_info("Reconnected presenter", 320, 180, 30))
        await publisher.send(packet(1, self.video[0], 0, 33333, key=True))
        await asyncio.wait_for(self.bot.idle(), 5)
        public = [(url, body) for method, url, body in self.transport.calls[first_call:] if method == "POST"]
        self.assertEqual([url for url, _ in public], [webhook + "?wait=true"])
        self.assertNotIn(token, json.dumps(public))
        async with self.http.post(self.url + "/api/devices", json={"enrollment_token": token}) as response:
            self.assertEqual(response.status, 401)
        self.assertEqual(self.hub.devices[device["device_id"]]["discord_user_id"], "100")
        await control.send('{"type":"action","action":"stop"}')
        self.assertEqual((await self.message(control, "command"))["action"], "stop")
        await asyncio.wait_for(asyncio.gather(*self.bot.announcements), 5)
        self.assertIn(("DELETE", webhook + "/messages/777", None), self.transport.calls)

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
        self.bot.bot_token = "fixture-discord-token"
        first_call = len(self.transport.calls)
        reply = await self.interaction({"name": "stream"}, guild_id="987654321", channel_id="888")
        self.assertEqual(reply, {"type": 5, "data": {"flags": 64}})
        managed_name = await self.message(control, "presenter_name")
        self.assertEqual(managed_name, {"type": "presenter_name", "name": "streamer-100", "name_locked": True})
        command = await self.message(control, "command")
        self.assertEqual(command["settings"], QUALITY)
        self.assertFalse(command["save_settings"])
        self.assertEqual(self.transport.calls[first_call:], [], "Wait for live video before sending any stream message")
        room_id = command["room_id"]
        publisher = await connect(self.ws_url + "/ingest/" + room_id, ssl=self.tls, proxy=None,
                                  additional_headers={"Authorization": f'Bearer {device["device_token"]}'})
        self.clients.append(publisher)
        await publisher.send(source_info("Embedded Discord", 320, 180, 30))
        await publisher.send(packet(1, self.video[0], 0, 33333, key=True))
        live_state = await self.message(control, "state")
        while live_state["status"] != "live":
            live_state = await self.message(control, "state")
        await asyncio.wait_for(self.bot.idle(), 5)
        self.assertEqual(self.hub.rooms[room_id]["status"], "live")
        public = [(url, body) for method, url, body in self.transport.calls if method == "POST"]
        self.assertEqual(len(public), 1)
        url, message = public[0]
        self.assertEqual(url, "https://discord.com/api/v10/channels/888/messages")
        self.assertEqual(message["flags"], 0)
        self.assertNotIn("presenter-only-password", json.dumps(public))
        button = message["components"][0]["components"][0]
        self.assertEqual(button["custom_id"], f"watch:{room_id}:987654321:888:0")
        self.assertNotIn("url", button)
        self.assertFalse(button.get("disabled"))

        click = {"custom_id": button["custom_id"]}
        rejected = await self.interaction(click, owner="200", interaction_type=3, guild_id="987654321", channel_id="999")
        self.assertIn("original channel", rejected["data"]["content"])
        reply = await self.interaction(click, owner="200", interaction_type=3, guild_id="987654321", nickname="Discord viewer")
        self.assertEqual(reply, {"type": 5, "data": {"flags": 64}})
        await asyncio.wait_for(self.bot.idle(), 5)
        method, delivery, private = self.transport.calls[-1]
        self.assertEqual(method, "PATCH")
        self.assertTrue(delivery.endswith(f"/test-interaction-{self.sequence}/messages/@original"))
        disabled, link = private["components"][0]["components"]
        self.assertEqual(disabled["label"], "Watch stream")
        self.assertIs(disabled["disabled"], True)
        self.assertEqual(link["label"], "Open player")
        self.assertEqual(urlsplit(link["url"]).path, f"/r/{room_id}")
        await self.interaction(click, owner="200", interaction_type=3, guild_id="987654321")
        await asyncio.wait_for(self.bot.idle(), 5)
        retry = self.transport.calls[-1][2]["components"][0]["components"]
        self.assertEqual(retry, [disabled, link])
        code = parse_qs(urlsplit(link["url"]).fragment)["invite"][0]
        async with self.http.post(self.url + f"/api/viewer/{room_id}/invite", json={"code": code}) as response:
            self.assertEqual(response.status, 204)
            name, morsel = next(iter(response.cookies.items()))
            discord_cookie = f"{name}={morsel.value}"

        generic = self.hub.rooms[room_id]["watch_url"]
        token = parse_qs(urlsplit(generic).fragment)["token"][0]
        async with self.http.post(self.url + f"/api/viewer/{room_id}", json={"password": "presenter-only-password"},
                                  headers={"Authorization": f"Bearer {token}"}) as response:
            self.assertEqual(response.status, 200)
            name, morsel = next(iter(response.cookies.items()))
            direct_cookie = f"{name}={morsel.value}"

        transcript = [await self.message(control, "viewers")]
        self.assertEqual(transcript[0], {"type": "viewers", "room_id": room_id, "viewers": []})

        async def expect_roster(names):
            async with asyncio.timeout(5):
                while True:
                    state = await self.message(control, "viewers")
                    if state["viewers"] == names:
                        transcript.append(state)
                        self.assertEqual(state["room_id"], room_id)
                        return

        view_url = self.ws_url + f"/watch/{room_id}"
        direct_name = base64.urlsafe_b64encode(b"<Direct viewer>").decode().rstrip("=")
        async with connect(view_url, ssl=self.tls, proxy=None, subprotocols=["gameroom"],
                           additional_headers={"Cookie": discord_cookie}) as discord_viewer:
            await discord_viewer.recv()
            await expect_roster(["Discord viewer"])
            await self.interaction(click, owner="200", interaction_type=3, guild_id="987654321")
            await asyncio.wait_for(self.bot.idle(), 5)
            private = self.transport.calls[-1][2]
            self.assertEqual(private["content"], "Already watching.")
            self.assertEqual(private["components"][0]["components"], [disabled])
            await self.interaction(click, owner="201", interaction_type=3, guild_id="987654321")
            await asyncio.wait_for(self.bot.idle(), 5)
            other_link = self.transport.calls[-1][2]["components"][0]["components"][1]
            self.assertNotEqual(other_link["url"], link["url"])
            async with connect(view_url, ssl=self.tls, proxy=None,
                               subprotocols=["gameroom", f"token.{token}", f"name.{direct_name}"],
                               additional_headers={"Cookie": direct_cookie}) as direct_viewer:
                await direct_viewer.recv()
                await expect_roster(["Discord viewer", "<Direct viewer>"])
                async with self.http.get(self.url + f"/status/{room_id}") as response:
                    body = await response.text()
                    self.assertIn('id="viewer-count" hx-swap-oob="innerHTML">2', body)
                    self.assertIn("<li>Discord viewer</li><li>&lt;Direct viewer&gt;</li>", body)
            await expect_roster(["Discord viewer"])
        await expect_roster([])
        await self.interaction(click, owner="200", interaction_type=3, guild_id="987654321")
        await asyncio.wait_for(self.bot.idle(), 5)
        new_link = self.transport.calls[-1][2]["components"][0]["components"][1]
        self.assertNotEqual(new_link["url"], link["url"])
        if output := os.environ.get("GAMEROOM_VIEWER_TRANSCRIPT"):
            initial = {key: live_state[key] for key in ("type", "room_id", "status")}
            Path(output).write_text(json.dumps([managed_name, initial, *transcript], indent=2) + "\n")

        await self.interaction({"name": "stopstream"}, owner="200")
        await asyncio.wait_for(self.bot.idle(), 5)
        self.assertIn(room_id, self.hub.rooms, "An unlinked Discord account stopped another relay")
        self.assertEqual(len([c for c in self.transport.calls if c[0] == "POST"]), 1)
        self.assertFalse(any(method == "DELETE" for method, _, _ in self.transport.calls))
        self.bot.now = lambda: time.time() + 901
        await self.interaction({"name": "stopstream"})
        await asyncio.wait_for(self.bot.idle(), 5)
        self.assertEqual(self.hub.rooms[room_id]["status"], "offline")
        await asyncio.wait_for(asyncio.gather(*self.bot.announcements), 5)
        self.assertIn(("DELETE", url + "/777", None), self.transport.calls)
        async with self.http.get(self.url + f"/status/{room_id}") as response:
            self.assertEqual(response.status, 200, "The existing Discord browser grant should survive capture stop")

    async def test_presenter_disconnect_removes_only_its_discord_session_messages(self):
        device, control = await self.relay()
        self.bot.bot_token = "fixture-discord-token"
        first_call = len(self.transport.calls)
        with patch("gameroom_discord_bot.app.ANNOUNCEMENT_POLL_SECONDS", 0.02):
            await self.interaction({"name": "stream"}, guild_id="987654321")
            room_id = (await self.message(control, "command"))["room_id"]
            status_url = self.url + "/api/discord/room-status"
            async with self.http.post(status_url, json={"room_id": room_id}) as response:
                self.assertEqual(response.status, 401)
            publisher = await connect(self.ws_url + "/ingest/" + room_id, ssl=self.tls, proxy=None,
                                      additional_headers={"Authorization": f'Bearer {device["device_token"]}'})
            self.clients.append(publisher)
            await publisher.send(source_info("Discord cleanup", 320, 180, 30))
            await publisher.send(packet(1, self.video[0], 0, 33333, key=True))
            await asyncio.wait_for(self.bot.idle(), 5)
            announcement_url, announcement = next((url, body) for method, url, body
                                                     in self.transport.calls[first_call:] if method == "POST")
            button = announcement["components"][0]["components"][0]
            for user in ("200", "201"):
                await self.interaction({"custom_id": button["custom_id"]}, owner=user, interaction_type=3, guild_id="987654321")
            await asyncio.wait_for(self.bot.idle(), 5)
            private = {url for method, url, _ in self.transport.calls[first_call:] if method == "PATCH"}
            self.assertEqual(len(private), 3)
            self.assertEqual(len(self.bot.reply_watchers), 1)

            # Staying signed in after capture stop keeps the private replies.
            await self.interaction({"name": "stopstream"})
            private.add(f"https://discord.com/api/v10/webhooks/123456789/test-interaction-{self.sequence}/messages/@original")
            await asyncio.wait_for(self.bot.idle(), 5)
            await asyncio.wait_for(asyncio.gather(*self.bot.announcements), 5)
            self.assertEqual({url for method, url, _ in self.transport.calls if method == "DELETE"},
                             {announcement_url + "/777"})
            self.assertEqual(self.hub.rooms[room_id]["status"], "offline")
            self.assertEqual(set(self.bot.room_replies[room_id]), private)

            await control.close()
            await asyncio.wait_for(asyncio.gather(*self.bot.reply_watchers), 5)
        deleted = {url for method, url, _ in self.transport.calls if method == "DELETE"}
        self.assertEqual(deleted, private | {announcement_url + "/777"})
        self.assertNotIn(room_id, self.bot.room_replies)
        self.assertNotIn(room_id, self.hub.rooms)
        async with self.http.post(status_url, json={"room_id": room_id},
                                  headers={"Authorization": f"Bearer {self.hub.bot_token}"}) as response:
            self.assertEqual(response.status, 404)
            self.assertEqual((await response.json())["error"], "room_not_found")

    async def test_relay_can_disable_discord_start(self):
        await self.relay(allow=False)
        await self.interaction({"name": "stream"})
        await asyncio.wait_for(self.bot.idle(), 5)
        self.assertFalse(self.hub.rooms)
        self.assertIn("disabled", self.transport.calls[-1][2]["content"])


if __name__ == "__main__":
    unittest.main()
