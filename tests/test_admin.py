import asyncio
import json
from pathlib import Path
import ssl
import tempfile
import time
import unittest

from aiohttp import ClientSession, TCPConnector
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from server.app import Broadcast
from server.control import ApiError, ControlHub
from server.core import ROOT


class AdminTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = ROOT / "build/test-admin"
        directory.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=directory)
        self.server = await Broadcast().start("127.0.0.1", 0, Path(self.temporary.name) / "tls")
        self.hub = self.server.hub
        self.origin = f'https://localhost:{self.server.sockets[0].getsockname()[1]}'
        self.tls = ssl.create_default_context(cafile=str(Path(self.temporary.name) / "tls/localhost.crt"))
        self.http = ClientSession(connector=TCPConnector(ssl=self.tls))

    async def asyncTearDown(self):
        await self.http.close()
        self.server.close()
        await self.server.wait_closed()
        self.temporary.cleanup()

    async def api(self, path, method="GET", body=None, headers=None):
        return await self.http.request(method, self.origin + path, json=body,
                                       headers={"X-Gameroom-Admin": "1", **(headers or {})})

    async def login(self):
        async with await self.api("/api/admin/session", "POST", {"token": self.hub.admin_token}) as response:
            self.assertEqual(response.status, 200)
            cookie = response.cookies["gameroom_admin"]
            self.assertTrue(cookie["secure"])
            self.assertTrue(cookie["httponly"])
            self.assertEqual(cookie["samesite"], "Strict")
            self.assertEqual(cookie["path"], "/api/admin")

    async def issue(self, name="Friend's presenter"):
        async with await self.api("/api/admin/enrollments", "POST", {"name": name}) as response:
            self.assertEqual(response.status, 201)
            return await response.json()

    async def test_admin_session_one_use_exchange_and_secret_separation(self):
        async with await self.api("/admin") as response:
            self.assertEqual(response.status, 200)
            self.assertNotIn(self.hub.admin_token, await response.text())
        async with await self.api("/api/admin/enrollments") as response:
            self.assertEqual(response.status, 401)
        async with await self.api("/api/admin/enrollments", headers={"Authorization": f"Bearer {self.hub.bot_token}"}) as response:
            self.assertEqual(response.status, 401)
        await self.login()
        invitation = await self.issue('<script>alert("name")</script>')
        self.assertNotIn(invitation["enrollment_token"], self.hub.enrollment_database.read_text())
        async with await self.api("/api/admin/enrollments") as response:
            listed = await response.text()
            self.assertNotIn(invitation["enrollment_token"], listed)
            self.assertNotIn("token_hash", listed)
        async def redeem():
            async with await self.api("/api/devices", "POST", {"enrollment_token": invitation["enrollment_token"]}) as response:
                return response.status, await response.json()
        results = await asyncio.gather(*(redeem() for _ in range(8)))
        self.assertEqual(sum(status == 201 for status, _ in results), 1)
        self.assertEqual(sum(status == 401 for status, _ in results), 7)
        device = next(body for status, body in results if status == 201)
        self.assertNotIn(device["device_token"], self.hub.database.read_text())
        self.assertNotIn(self.hub.admin_token, json.dumps(device))
        async with await self.api("/api/admin/session", "DELETE") as response:
            self.assertEqual(response.status, 200)
        async with await self.api("/api/admin/enrollments") as response:
            self.assertEqual(response.status, 401)

    async def test_expiry_revocation_persistence_and_no_admin_enrollment_bypass(self):
        await self.login()
        revoked = await self.issue()
        async with await self.api(f'/api/admin/enrollments/{revoked["id"]}', "DELETE") as response:
            self.assertEqual(response.status, 200)
        expired = await self.issue()
        self.hub.enrollments[expired["id"]]["expires_at"] = int(time.time()) - 1
        pending = await self.issue()
        restored = ControlHub(self.hub.directory, self.hub.web_root)
        for item in (revoked, expired):
            with self.assertRaises(ApiError):
                restored.enroll(item["enrollment_token"])
        device = restored.enroll(pending["enrollment_token"])
        restored_again = ControlHub(self.hub.directory, self.hub.web_root)
        self.assertIn(device["device_id"], restored_again.devices)
        with self.assertRaises(ApiError):
            restored_again.enroll(pending["enrollment_token"])
        for body in ({"enrollment_token": self.hub.admin_token}, {"password": self.hub.admin_token}, {}):
            async with await self.api("/api/devices", "POST", body,
                                      {"Authorization": f"Bearer {self.hub.admin_token}"}) as response:
                self.assertEqual(response.status, 401)

    async def test_csrf_session_expiry_and_login_throttling(self):
        await self.login()
        async with self.http.post(self.origin + "/api/admin/enrollments", json={"name": "Missing header"}) as response:
            self.assertEqual(response.status, 403)
        async with await self.api("/api/admin/enrollments", "POST", {"name": "Cross origin"},
                                  {"Origin": "https://untrusted.example"}) as response:
            self.assertEqual(response.status, 403)
        self.server.admin.sessions = {key: 0 for key in self.server.admin.sessions}
        async with await self.api("/api/admin/enrollments") as response:
            self.assertEqual(response.status, 401)
        for _ in range(9):
            async with await self.api("/api/admin/session", "POST", {"token": "invalid"}) as response:
                self.assertEqual(response.status, 401)
        async with await self.api("/api/admin/session", "POST", {"token": self.hub.admin_token}) as response:
            self.assertEqual(response.status, 429)

    async def test_revoking_presenter_closes_control_and_viewers(self):
        await self.login()
        invitation = await self.issue()
        device = self.hub.enroll(invitation["enrollment_token"])
        ws_origin = self.origin.replace("https:", "wss:")
        headers = {"Authorization": f'Bearer {device["device_token"]}'}
        async with connect(ws_origin + "/control", ssl=self.tls, proxy=None, additional_headers=headers) as control:
            await control.recv()
            room = self.hub.new_room(self.hub.devices[device["device_id"]])
            token = room["discord_watch_url"].split("#token=", 1)[1]
            async with connect(ws_origin + f'/watch/{room["id"]}', ssl=self.tls, proxy=None,
                               subprotocols=["gameroom", f"token.{token}"]) as viewer:
                await viewer.recv()
                async with await self.api(f'/api/admin/devices/{device["device_id"]}', "DELETE") as response:
                    self.assertEqual(response.status, 200)
                await asyncio.wait_for(viewer.wait_closed(), 3)
                await asyncio.wait_for(control.wait_closed(), 3)
        with self.assertRaises(InvalidStatus):
            await connect(ws_origin + "/control", ssl=self.tls, proxy=None, additional_headers=headers)
        self.assertNotIn(room["id"], self.hub.rooms)
