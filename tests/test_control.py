"""Local control contract tests; no Discord account or Sunshine host required."""
import asyncio
import json
from pathlib import Path
import ssl
import tempfile
import unittest
from urllib.parse import urlsplit, parse_qs

from aiohttp import ClientSession, TCPConnector
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from tests.media import create_demo, packet, source_info
from server.app import Broadcast
from server.core import ROOT


QUALITY = {"host": "10.2.3.4", "app_id": None, "width": 320, "height": 180,
           "fps": 30, "bitrate": 60000, "codec": "h264"}


class ControlTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.video, _ = create_demo(ROOT / "build/test-control-media", 320, 180, 30, 1)

    async def asyncSetUp(self):
        work = ROOT / "build/test-control"
        work.mkdir(parents=True, exist_ok=True)
        self.directory = tempfile.TemporaryDirectory(dir=work)
        self.app = Broadcast("legacy-secret")
        self.server = await self.app.start("127.0.0.1", 0, Path(self.directory.name) / "tls")
        self.port = self.server.sockets[0].getsockname()[1]
        self.http_url = f"https://localhost:{self.port}"
        self.ws_url = f"wss://localhost:{self.port}"
        self.tls = ssl.create_default_context(cafile=str(Path(self.directory.name) / "tls/localhost.crt"))
        self.http = ClientSession(connector=TCPConnector(ssl=self.tls))
        self.clients = []

    async def asyncTearDown(self):
        for client in self.clients:
            await client.close()
        await self.http.close()
        self.server.close()
        await self.server.wait_closed()
        self.directory.cleanup()

    async def api(self, path, body=None, token=None, method="POST"):
        async with self.http.request(method, self.http_url + path, json=body,
                                     headers={"Authorization": f"Bearer {token or self.app.control.bot_token}", "X-Gameroom-Admin": "1"}) as response:
            return response.status, await response.json()

    async def socket(self, path, token=None, protocols=None, cookie=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if cookie:
            headers["Cookie"] = cookie
        client = await connect(self.ws_url + path, ssl=self.tls, proxy=None, subprotocols=protocols,
                               additional_headers=headers)
        self.clients.append(client)
        return client

    async def message(self, client, kind):
        for _ in range(20):
            message = json.loads(await asyncio.wait_for(client.recv(), 3))
            if message["type"] == kind:
                return message
        self.fail(f"No {kind} message")

    async def relay(self, name="My PC", saved=False, allow=True, presets=None):
        status, invitation = await self.api("/api/admin/enrollments", {"name": name}, self.app.control.admin_token)
        self.assertEqual(status, 201)
        status, device = await self.api("/api/devices", {"enrollment_token": invitation["enrollment_token"]})
        self.assertEqual(status, 201)
        client = await self.socket("/control", device["device_token"])
        await self.message(client, "connected")
        await client.send(json.dumps({"type": "hello", "device_id": device["device_id"], "settings": QUALITY,
                                      "saved": saved, "allow_discord": allow,
                                      "stream_password": "owner-test-password",
                                      "presets": [{"name": "Desktop", "settings": QUALITY}] if presets is None else presets}))
        self.assertEqual((await self.message(client, "state"))["status"], "connected")
        return device, client

    async def link(self, client, user_id):
        await client.send(json.dumps({"type": "action", "action": "link", "request_id": "link-test"}))
        code = (await self.message(client, "link"))["code"]
        self.assertEqual((await self.message(client, "result"))["request_id"], "link-test")
        status, body = await self.api("/api/discord/link", {"user_id": user_id, "code": code})
        self.assertEqual(status, 200)
        return code

    async def test_discord_start_live_readonly_room_and_revocation(self):
        device, control = await self.relay(presets=[])
        code = await self.link(control, "100")
        status, body = await self.api("/api/discord/link", {"user_id": "200", "code": code})
        self.assertEqual(status, 400, "Link codes must be one use")
        status, state = await self.api("/api/discord/stream", {"user_id": "100"})
        self.assertEqual(status, 202)
        self.assertNotIn("watch_url", state, "Do not advertise a link before the first keyframe")
        room_id = state["room_id"]
        command = await self.message(control, "command")
        self.assertEqual(command["settings"], QUALITY)
        publisher = await self.socket(f"/ingest/{room_id}", device["device_token"])
        await publisher.send(source_info("Room test", 320, 180, 30))
        await publisher.send(packet(1, self.video[0], 0, 33333, key=True))
        while (await self.message(control, "state"))["status"] != "live":
            pass
        status, state = await self.api(f"/api/rooms/{room_id}?user_id=100", method="GET")
        self.assertEqual(status, 200)
        self.assertEqual(state["status"], "live")
        self.assertNotIn("watch_url", state)
        await control.send(json.dumps({"type": "hello", "settings": QUALITY, "saved": True,
                                       "presets": [], "allow_discord": True}))
        synced = await self.message(control, "state")
        self.assertEqual(synced["status"], "live", "Saving preferences must not hide an active stream")
        parsed = urlsplit(synced["watch_url"])
        self.assertEqual(parsed.path, f"/r/{room_id}")
        token = parse_qs(parsed.fragment)["token"][0]
        with self.assertRaises(InvalidStatus):
            await self.socket(f"/watch/{room_id}", protocols=["gameroom", "token.wrong"])
        async with self.http.post(self.http_url + f"/api/viewer/{room_id}", json={"password": "owner-test-password"},
                                  headers={"Authorization": f"Bearer {token}"}) as response:
            self.assertEqual(response.status, 200)
            name, morsel = next(iter(response.cookies.items()))
            cookie = f"{name}={morsel.value}"
        viewer = await self.socket(f"/watch/{room_id}", protocols=["gameroom", f"token.{token}"], cookie=cookie)
        self.assertEqual(viewer.subprotocol, "gameroom", "Never reflect the secret as the selected protocol")
        self.assertEqual(json.loads(await viewer.recv())["source"], "Room test")
        legacy_viewer = await self.socket(f"/watch/{room_id}", protocols=["screenroom", f"token.{token}"], cookie=cookie)
        self.assertEqual(legacy_viewer.subprotocol, "screenroom", "Existing players retain their negotiated protocol")
        self.assertEqual(json.loads(await legacy_viewer.recv())["source"], "Room test")
        await legacy_viewer.close()
        record = packet(1, self.video[0], 33333, 33333, 1, key=True)
        await publisher.send(record)
        self.assertEqual(await asyncio.wait_for(viewer.recv(), 3), record)
        async with self.http.get(self.http_url + parsed.path) as response:
            body = await response.text()
            self.assertEqual(response.status, 200)
            self.assertIn(f'hx-get="/status/{room_id}"', body)
            self.assertNotIn(token, body)
        async with self.http.get(self.http_url + f"/status/{room_id}") as response:
            self.assertEqual(response.status, 401)
        await viewer.send('{"type":"keyboard","key":"x"}')
        with self.assertRaises(ConnectionClosed):
            await viewer.recv()
        self.assertEqual(viewer.close_code, 1008)
        viewer = await self.socket(f"/watch/{room_id}", protocols=["gameroom", f"token.{token}"], cookie=cookie)
        self.assertEqual(json.loads(await viewer.recv())["source"], "Room test")
        status, stopped = await self.api("/api/discord/stop", {"user_id": "100"})
        self.assertEqual(status, 200)
        self.assertEqual(stopped["status"], "offline")
        self.assertEqual(stopped["room_id"], room_id)
        self.assertEqual((await self.message(control, "command"))["action"], "stop")
        self.assertEqual((await self.message(control, "state"))["status"], "stopped")
        self.assertEqual(json.loads(await asyncio.wait_for(viewer.recv(), 3)), {"type": "offline"})
        await asyncio.wait_for(publisher.wait_closed(), 3)
        refused = await self.socket(f"/ingest/{room_id}", device["device_token"])
        await asyncio.wait_for(refused.wait_closed(), 3)
        self.assertEqual(refused.close_reason, "Capture stopped")
        # A new capture resumes through the original viewer socket and link.
        status, restarted = await self.api("/api/discord/stream", {"user_id": "100"})
        self.assertEqual(status, 202)
        self.assertEqual(restarted["room_id"], room_id)
        self.assertEqual(restarted["capture_epoch"], state["capture_epoch"] + 1)
        await self.message(control, "command")
        await self.message(control, "state")
        publisher = await self.socket(f"/ingest/{room_id}", device["device_token"])
        await publisher.send(source_info("Resumed room", 320, 180, 30))
        await publisher.send(record)
        self.assertEqual(json.loads(await asyncio.wait_for(viewer.recv(), 3))["source"], "Resumed room")
        self.assertEqual(await asyncio.wait_for(viewer.recv(), 3), record)
        resumed = await self.message(control, "state")
        self.assertEqual(resumed["watch_url"], synced["watch_url"])
        status, _ = await self.api("/api/discord/watch", {
            "room_id": room_id, "user_id": "200", "guild_id": "1", "channel_id": "2",
            "nickname": "New viewer", "capture_epoch": state["capture_epoch"],
        })
        self.assertEqual(status, 409, "An old Discord announcement must not admit new viewers after restart")
        status, again = await self.api("/api/discord/stream", {"user_id": "100"})
        self.assertEqual(status, 202)
        self.assertEqual(again["room_id"], restarted["room_id"])
        await self.message(control, "command")
        # A late error from the first capture cannot poison its replacement.
        await control.send(json.dumps({"type": "result", "request_id": command["request_id"],
                                       "ok": False, "error": "Old capture closed"}))
        # A later message on the same socket acts as a processing barrier.
        await control.send('{"type":"action","action":"link"}')
        await self.message(control, "link")
        status, current = await self.api(f'/api/rooms/{again["room_id"]}?user_id=100', method="GET")
        self.assertEqual(status, 200)
        self.assertEqual(current["status"], "starting")
        self.assertNotIn("error", current)
        # A failure for the current command still reaches callers.
        status, _ = await self.api("/api/discord/stream", {"user_id": "100"})
        self.assertEqual(status, 202)
        active = await self.message(control, "command")
        await control.send(json.dumps({"type": "result", "request_id": active["request_id"],
                                       "ok": False, "error": "Current capture failed"}))
        await control.send('{"type":"action","action":"link"}')
        await self.message(control, "link")
        status, current = await self.api(f'/api/rooms/{again["room_id"]}?user_id=100', method="GET")
        self.assertEqual(status, 200)
        self.assertEqual(current["status"], "error")
        self.assertEqual(current["error"], "Current capture failed")
        await control.close()
        await asyncio.wait_for(viewer.wait_closed(), 3)
        async with self.http.get(self.http_url + parsed.path) as response:
            self.assertEqual(response.status, 404)

    async def test_identity_separation_ownership_and_local_config_sync(self):
        first, first_control = await self.relay(saved=True)
        second, second_control = await self.relay("Another PC")
        await self.link(first_control, "100")
        await self.link(second_control, "200")
        status, first_room = await self.api("/api/discord/stream", {"user_id": "100"})
        self.assertEqual(status, 202)
        room_id = first_room["room_id"]
        status, _ = await self.api(f"/api/rooms/{room_id}?user_id=200", method="GET")
        self.assertEqual(status, 403)
        with self.assertRaises(InvalidStatus):
            await self.socket(f"/ingest/{room_id}", second["device_token"])
        status, _ = await self.api("/api/discord/stream", {"user_id": "100"}, first["device_token"])
        self.assertEqual(status, 401, "Device credentials cannot impersonate the bot")
        status, _ = await self.api("/api/devices", {"name": "Bad"}, self.app.control.bot_token)
        self.assertEqual(status, 401, "Bot credentials cannot enroll relays")
        # Local GUI changes synchronize repeatedly without reconnecting.
        await second_control.send(json.dumps({"type": "hello", "settings": QUALITY, "saved": True,
                                             "presets": [], "allow_discord": False}))
        await self.message(second_control, "state")
        status, body = await self.api("/api/discord/stream", {"user_id": "200"})
        self.assertEqual(status, 403)
        self.assertEqual(body["error"], "discord_disabled")
        stored = json.dumps(self.app.control.store.load()[0])
        self.assertNotIn(first["device_token"], stored)
        self.assertNotIn(second["device_token"], stored)
        self.assertIn("token_hash", stored)

    async def test_discord_uses_current_relay_settings_and_ignores_old_overrides(self):
        other = {**QUALITY, "width": 640, "height": 360}
        presets = [{"name": "Other", "settings": other}]
        _, control = await self.relay(saved=False, presets=presets)
        await self.link(control, "100")
        status, _ = await self.api("/api/discord/stream", {"user_id": "100"})
        self.assertEqual(status, 202)
        command = await self.message(control, "command")
        self.assertEqual(command["settings"], QUALITY)
        self.assertFalse(command["save_settings"])

        current = {**QUALITY, "width": 1920, "height": 1080}
        await control.send(json.dumps({"type": "hello", "settings": current, "saved": True,
                                       "presets": presets, "allow_discord": True}))
        while "device_id" not in await self.message(control, "state"):
            pass
        status, _ = await self.api("/api/discord/stream", {
            "user_id": "100", "preset": "Other", "settings": other, "save_settings": False,
        })
        self.assertEqual(status, 202)
        command = await self.message(control, "command")
        self.assertEqual(command["settings"], current)
        self.assertTrue(command["save_settings"])

    async def test_legacy_switch_and_invalid_quality(self):
        self.server.legacy_enabled = False
        for path, token in (("/watch", None), ("/ingest", "legacy-secret")):
            with self.subTest(path=path), self.assertRaises(InvalidStatus) as failure:
                await self.socket(path, token)
            self.assertEqual(failure.exception.response.status_code, 404)
        device, control = await self.relay()
        await self.link(control, "100")
        await control.send(json.dumps({"type": "action", "action": "start", "request_id": "bad-quality",
                                       "settings": {**QUALITY, "fps": True}}))
        result = await self.message(control, "result")
        self.assertEqual(result["request_id"], "bad-quality")
        self.assertEqual(result["error"], "invalid_settings")
        # The compatibility switch never disables the authenticated room path.
        status, body = await self.api("/api/discord/stream", {"user_id": "100"})
        self.assertEqual(status, 202)
        publisher = await self.socket(f'/ingest/{body["room_id"]}', device["device_token"])
        await publisher.send(source_info("Authenticated relay", 320, 180, 30))


if __name__ == "__main__":
    unittest.main()
