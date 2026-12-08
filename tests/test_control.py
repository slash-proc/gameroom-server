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

from tests.presenter_fixture import enrollment_request, grant_headers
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
        self.app = Broadcast()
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
        if isinstance(token, dict):
            headers = await grant_headers(self.ws_url + path, self.tls, token)
        else:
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

    async def relay(self, name="My PC"):
        status, invitation = await self.api("/api/admin/enrollments", {"name": name}, self.app.control.admin_token)
        self.assertEqual(status, 201)
        enrollment, key = enrollment_request(invitation["enrollment_token"])
        status, device = await self.api("/api/devices", enrollment)
        device["private_key_pem"] = key
        self.assertEqual(status, 201)
        client = await self.socket("/control", device)
        await self.message(client, "connected")
        await client.send(json.dumps({"type": "hello", "device_id": device["device_id"], "settings": QUALITY,
                                      "protocol_version": 2, "stream_password": "owner-test-password"}))
        self.assertEqual((await self.message(client, "state"))["status"], "connected")
        return device, client

    async def action(self, client, action, **fields):
        await client.send(json.dumps({"type": "action", "action": action, **fields}))
        return await self.message(client, "command")

    async def test_local_start_live_readonly_room_and_revocation(self):
        device, control = await self.relay()
        command = await self.action(control, "start", request_id="first-capture")
        room_id = command["room_id"]
        self.assertNotIn("settings", command)
        starting = await self.message(control, "state")
        self.assertNotIn("watch_url", starting, "Do not advertise a link before the first keyframe")
        publisher = await self.socket(f"/ingest/{room_id}", device)
        await publisher.send(source_info("Room test", 320, 180, 30))
        await publisher.send(packet(1, self.video[0], 0, 33333, key=True))
        while (await self.message(control, "state"))["status"] != "live":
            pass
        await control.send(json.dumps({"type": "hello", "protocol_version": 2, "settings": QUALITY, "saved": True,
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
        self.assertEqual((await self.action(control, "stop"))["action"], "stop")
        self.assertEqual((await self.message(control, "state"))["status"], "stopped")
        self.assertEqual(json.loads(await asyncio.wait_for(viewer.recv(), 3)), {"type": "offline"})
        await asyncio.wait_for(publisher.wait_closed(), 3)
        refused = await self.socket(f"/ingest/{room_id}", device)
        await asyncio.wait_for(refused.wait_closed(), 3)
        self.assertEqual(refused.close_reason, "Capture stopped")
        # A new capture resumes through the original viewer socket and link.
        restarted = await self.action(control, "start", request_id="resume-capture")
        self.assertEqual(restarted["room_id"], room_id)
        await self.message(control, "state")
        publisher = await self.socket(f"/ingest/{room_id}", device)
        await publisher.send(source_info("Resumed room", 320, 180, 30))
        await publisher.send(record)
        self.assertEqual(json.loads(await asyncio.wait_for(viewer.recv(), 3))["source"], "Resumed room")
        self.assertEqual(await asyncio.wait_for(viewer.recv(), 3), record)
        resumed = await self.message(control, "state")
        self.assertEqual(resumed["watch_url"], synced["watch_url"])
        again = await self.action(control, "settings", request_id="updated-capture")
        self.assertEqual(again["room_id"], restarted["room_id"])
        await self.message(control, "state")
        # A late error from the first capture cannot poison its replacement.
        await control.send(json.dumps({"type": "result", "request_id": command["request_id"],
                                       "ok": False, "error": "Old capture closed"}))
        await control.send(json.dumps({"type": "hello", "protocol_version": 2, "settings": QUALITY}))
        current = await self.message(control, "state")
        self.assertEqual(current["status"], "starting")
        self.assertNotIn("error", current)
        await control.send(json.dumps({"type": "result", "request_id": again["request_id"],
                                       "ok": False, "error": "Current capture failed"}))
        current = await self.message(control, "state")
        self.assertEqual(current["status"], "error")
        self.assertEqual(current["error"], "Current capture failed")
        await control.close()
        await asyncio.wait_for(viewer.wait_closed(), 3)
        async with self.http.get(self.http_url + parsed.path) as response:
            self.assertEqual(response.status, 404)

    async def test_room_ownership_and_credentials_remain_separate(self):
        first, first_control = await self.relay()
        second, _ = await self.relay("Another PC")
        room = await self.action(first_control, "start")
        with self.assertRaises(InvalidStatus):
            await self.socket(f'/ingest/{room["room_id"]}', second)
        headers = await grant_headers(self.ws_url + "/control", self.tls, first)
        async with self.http.post(self.http_url + "/api/discord/pairing", json={"user_id": "100"},
                                  headers=headers) as response:
            self.assertEqual(response.status, 401, "Device grants cannot impersonate the bot")
        status, _ = await self.api("/api/devices", {"name": "Bad"}, self.app.control.bot_token)
        self.assertEqual(status, 401, "Bot credentials cannot enroll relays")
        stored = json.dumps(self.app.control.store.load()[0])
        self.assertNotIn(first["private_key_pem"], stored)
        self.assertNotIn(second["private_key_pem"], stored)
        self.assertNotIn("token_hash", stored)
        self.assertIn("certificate_fingerprint", stored)

    async def test_v2_room_commands_contain_no_capture_settings(self):
        _, control = await self.relay()
        started = await self.action(control, "start", request_id="new-capture")
        self.assertEqual(started, {"type": "command", "action": "start",
                                   "request_id": "new-capture", "room_id": started["room_id"]})
        updated = await self.action(control, "settings", request_id="new-settings")
        self.assertEqual(updated["room_id"], started["room_id"])
        self.assertEqual(updated["request_id"], "new-settings")
        self.assertNotIn("settings", updated)
        self.assertNotIn("10.2.3.4", json.dumps(self.app.control.store.load()[0]))

    async def test_old_routes_and_control_protocol_are_rejected(self):
        for path, token in (("/watch", None), ("/ingest", "legacy-secret")):
            with self.subTest(path=path), self.assertRaises(InvalidStatus) as failure:
                await self.socket(path, token)
            self.assertEqual(failure.exception.response.status_code, 404)
        device, control = await self.relay()
        await control.send(json.dumps({"type": "hello", "request_id": "old-protocol", "settings": QUALITY}))
        result = await self.message(control, "result")
        self.assertEqual(result["request_id"], "old-protocol")
        self.assertEqual(result["error"], "unsupported_protocol")
        body = await self.action(control, "start")
        publisher = await self.socket(f'/ingest/{body["room_id"]}', device)
        await publisher.send(source_info("Authenticated relay", 320, 180, 30))


if __name__ == "__main__":
    unittest.main()
