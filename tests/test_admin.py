import asyncio
from contextlib import closing
import json
from pathlib import Path
import ssl
import sqlite3
import tempfile
import time
from types import SimpleNamespace
import unittest

from aiohttp import ClientSession, TCPConnector
from cryptography import x509
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from server.app import Broadcast
from server.control import ApiError, ControlHub
from server.core import ROOT
from server.proxy import ClientAddress
from server.storage import IdentityStore
from tests.presenter_fixture import enrollment_request, grant_headers, local_device
from tests.viewer_fixture import discord_invite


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
        self.assertNotIn(invitation["enrollment_token"], json.dumps(self.hub.store.load()[1]))
        async with await self.api("/api/admin/enrollments") as response:
            listed = await response.text()
            self.assertNotIn(invitation["enrollment_token"], listed)
            self.assertNotIn("token_hash", listed)
        body, key = enrollment_request(invitation["enrollment_token"])
        async with await self.api("/api/devices", "POST", {"enrollment_token": invitation["enrollment_token"]}) as response:
            self.assertEqual(response.status, 400)
            self.assertEqual((await response.json())["error"], "invalid_csr")
        async def redeem():
            async with await self.api("/api/devices", "POST", body) as response:
                return response.status, await response.json()
        results = await asyncio.gather(*(redeem() for _ in range(8)))
        self.assertEqual(sum(status == 201 for status, _ in results), 1)
        self.assertEqual(sum(status == 401 for status, _ in results), 7)
        device = next(body for status, body in results if status == 201)
        self.assertNotIn("device_token", device)
        certificate = x509.load_pem_x509_certificate(device["certificate_pem"].encode())
        issuer = x509.load_pem_x509_certificate(device["issuer_certificate_pem"].encode())
        issuer.public_key().verify(certificate.signature, certificate.tbs_certificate_bytes)
        self.assertNotIn(key, json.dumps(self.hub.store.load()[0]))
        self.assertFalse(device["name_locked"])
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
        device = local_device(restored, self.origin, pending)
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
        device = local_device(self.hub, self.origin, invitation)
        ws_origin = self.origin.replace("https:", "wss:")
        headers = await grant_headers(ws_origin + "/control", self.tls, device)
        stale_headers = await grant_headers(ws_origin + "/control", self.tls, device)
        async with connect(ws_origin + "/control", ssl=self.tls, proxy=None, additional_headers=headers) as control:
            await control.recv()
            room = self.hub.new_room(self.hub.devices[device["device_id"]])
            async with self.http.post(self.origin + f'/api/viewer/{room["id"]}/invite',
                                      json={"code": discord_invite(room)}) as response:
                self.assertEqual(response.status, 204)
                name, cookie = next(iter(response.cookies.items()))
            async with connect(ws_origin + f'/watch/{room["id"]}', ssl=self.tls, proxy=None,
                               subprotocols=["gameroom"], additional_headers={"Cookie": f"{name}={cookie.value}"}) as viewer:
                await viewer.recv()
                async with await self.api(f'/api/admin/devices/{device["device_id"]}', "DELETE") as response:
                    self.assertEqual(response.status, 200)
                await asyncio.wait_for(viewer.wait_closed(), 3)
                await asyncio.wait_for(control.wait_closed(), 3)
        with self.assertRaises(InvalidStatus):
            await connect(ws_origin + "/control", ssl=self.tls, proxy=None, additional_headers=stale_headers)
        self.assertNotIn(room["id"], self.hub.rooms)

    async def test_stop_keeps_the_room_even_if_control_send_fails(self):
        class OfflineControl:
            async def send(self, value):
                raise ConnectionClosed(None, None)

        credentials = local_device(self.hub, self.origin, name="Presenter")
        device = self.hub.devices[credentials["device_id"]]
        device.update(socket=OfflineControl(), origin=self.origin)
        room = self.hub.new_room(device)
        results = await asyncio.gather(self.hub.stop(device), self.hub.stop(device))
        self.assertTrue(all(result["status"] == "stopped" for result in results))
        self.assertIn(room["id"], self.hub.rooms)
        self.assertEqual(room["status"], "offline")
        self.assertEqual(room["capture_epoch"], 1)
        self.assertTrue(room["watch_url"])
        self.assertFalse(room["broadcast"].ended)

    async def test_enrollment_commit_failure_preserves_pending_invitation(self):
        invitation = self.hub.issue_enrollment("Presenter")
        with closing(sqlite3.connect(self.hub.store.path)) as db, db:
            db.execute("CREATE TRIGGER fail_enroll BEFORE INSERT ON enrollments "
                       "BEGIN SELECT RAISE(ABORT, 'test write failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            local_device(self.hub, self.origin, invitation)
        devices, enrollments = self.hub.store.load()
        self.assertFalse(devices)
        self.assertNotIn("used_at", enrollments[invitation["id"]])
        self.assertNotIn("used_at", self.hub.enrollments[invitation["id"]])

    async def test_legacy_identity_files_are_imported_only_once(self):
        legacy = Path(self.temporary.name) / "legacy"
        legacy.mkdir()
        (legacy / "devices.json").write_text('{"existing": {"id": "existing", "discord_user_id": "123"}}')
        (legacy / "enrollments.json").write_text('{"pending": {"id": "pending", "expires_at": 2000000000}}')
        store = IdentityStore(legacy)
        devices, enrollments = store.load()
        self.assertEqual(devices["existing"]["discord_user_id"], "123")
        self.assertIn("pending", enrollments)
        store.save(devices={})
        self.assertEqual(IdentityStore(legacy).load(), ({}, enrollments))


class ClientAddressTests(unittest.TestCase):
    def test_only_trusted_proxies_supply_client_addresses(self):
        address = ClientAddress("192.0.2.0/28")
        headers = {"X-Forwarded-For": "203.0.113.1, 198.51.100.10, 192.0.2.2"}
        self.assertEqual(address(SimpleNamespace(remote="192.0.2.1", headers=headers)), "198.51.100.10")
        self.assertEqual(address(SimpleNamespace(remote="198.51.100.21", headers=headers)), "198.51.100.21")
