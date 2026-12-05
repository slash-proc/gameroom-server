import asyncio
import json
from pathlib import Path
import ssl
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit

from aiohttp import ClientSession, TCPConnector
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from server.app import Broadcast
from server.core import ROOT
from tests.viewer_fixture import create_room, PASSWORD


class ViewerAccessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = ROOT / "build/test-viewer-access"
        directory.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=directory)
        self.server = await Broadcast().start("127.0.0.1", 0, Path(self.temporary.name) / "tls")
        self.origin = f'https://localhost:{self.server.sockets[0].getsockname()[1]}'
        self.tls = ssl.create_default_context(cafile=str(Path(self.temporary.name) / "tls/localhost.crt"))
        self.http = ClientSession(connector=TCPConnector(ssl=self.tls))
        self.room, _ = await create_room(self.server, self.origin)
        self.token = self.link_token(self.room["watch_url"])

    async def asyncTearDown(self):
        await self.http.close()
        self.server.close()
        await self.server.wait_closed()
        self.temporary.cleanup()

    @staticmethod
    def link_token(link):
        return parse_qs(urlsplit(link).fragment)["token"][0]

    async def login(self, password=PASSWORD, room=None, token=None):
        room = room or self.room
        return await self.http.post(self.origin + f'/api/viewer/{room["id"]}',
                                    json={"password": password}, headers={"Authorization": f"Bearer {token or self.token}"})

    async def watch(self, room=None, token=None, cookie="", origin=None):
        return await connect(self.origin.replace("https:", "wss:") + f'/watch/{(room or self.room)["id"]}',
                             ssl=self.tls, proxy=None, subprotocols=["gameroom", f"token.{token or self.token}"],
                             additional_headers={"Cookie": cookie}, origin=origin)

    async def test_password_required_for_status_and_media_and_cookie_is_room_scoped(self):
        headers = {"Authorization": f"Bearer {self.token}"}
        async with self.http.get(self.origin + f'/status/{self.room["id"]}', headers=headers) as response:
            self.assertEqual(response.status, 401)
        with self.assertRaises(InvalidStatus):
            await self.watch()
        async with await self.login("wrong") as response:
            self.assertEqual(response.status, 401)
        async with await self.login() as response:
            self.assertEqual(response.status, 200)
            cookie_name, morsel = next(iter(response.cookies.items()))
            self.assertTrue(morsel["secure"])
            self.assertTrue(morsel["httponly"])
            self.assertEqual(morsel["samesite"], "Strict")
            cookie = f"{cookie_name}={morsel.value}"
        async with self.http.get(self.origin + f'/status/{self.room["id"]}', headers=headers) as response:
            self.assertEqual(response.status, 200)
        async with await self.watch(cookie=cookie) as socket:
            self.assertEqual(json.loads(await socket.recv())["type"], "offline")
        other, _ = await create_room(self.server, self.origin)
        other_token = self.link_token(other["watch_url"])
        with self.assertRaises(InvalidStatus):
            await self.watch(other, other_token, cookie)
        with self.assertRaises(InvalidStatus):
            await self.watch(cookie=cookie + "x")
        with self.assertRaises(InvalidStatus):
            await self.watch(cookie=f"{cookie_name}=0.invalid")
        with self.assertRaises(InvalidStatus):
            await self.watch(cookie=f"{cookie_name}=99999999999999.invalid")
        with self.assertRaises(InvalidStatus):
            await self.watch(cookie=cookie, origin="https://other.example.com")
        device = self.server.hub.devices[self.room["device_id"]]
        async with await self.watch(cookie=cookie) as socket:
            await socket.recv()
            await self.server.hub.viewer_password(device, "replacement-password")
            await asyncio.wait_for(socket.wait_closed(), 3)
        with self.assertRaises(InvalidStatus):
            await self.watch(cookie=cookie)
        async with await self.login("replacement-password") as response:
            self.assertEqual(response.status, 200)
        self.assertNotIn(PASSWORD, self.server.hub.database.read_text())
        self.assertNotIn("replacement-password", self.server.hub.database.read_text())

    async def test_discord_token_bypasses_only_its_room_and_is_never_sent_to_relay(self):
        self.room["status"] = "live"
        regular = self.server.hub.room_state(self.room)
        discord = self.server.hub.room_state(self.room, discord=True)
        self.assertNotEqual(regular["watch_url"], discord["watch_url"])
        token = self.link_token(discord["watch_url"])
        async with await self.watch(token=token) as socket:
            self.assertEqual(json.loads(await socket.recv())["type"], "offline")
        other, _ = await create_room(self.server, self.origin)
        with self.assertRaises(InvalidStatus):
            await self.watch(other, token)
        device = self.server.hub.devices[self.room["device_id"]]
        await self.server.hub.viewer_password(device, "")
        async with await self.watch(token=token) as socket:
            await socket.recv()
        async with await self.login() as response:
            self.assertEqual(response.status, 403)
        await self.server.hub.stop(device, send_command=False)
        with self.assertRaises(InvalidStatus):
            await self.watch(token=token)

    async def test_rate_limit_health_and_legacy_viewer_cannot_bypass(self):
        for _ in range(10):
            async with await self.login("") as response:
                self.assertEqual(response.status, 401)
        async with await self.login() as response:
            self.assertEqual(response.status, 429)
        async with self.http.get(self.origin + "/health") as response:
            self.assertEqual(await response.json(), {"ok": True, "wasm": True})
        with self.assertRaises(InvalidStatus):
            await connect(self.origin.replace("https:", "wss:") + "/watch", ssl=self.tls, proxy=None)

    async def test_enrollment_password_and_existing_setup_token(self):
        bootstrap = dict(line.split("=", 1) for line in (self.server.hub.directory / "bootstrap.env").read_text().splitlines())
        target = self.origin + "/api/devices"
        async with self.http.post(target, json={"name": "Relay", "password": "wrong"}) as response:
            self.assertEqual(response.status, 401)
        async with self.http.post(target, json={"name": "Relay", "password": bootstrap["RELAY_ENROLLMENT_PASSWORD"]}) as response:
            self.assertEqual(response.status, 201)
            device = await response.json()
        self.assertNotIn(device["device_token"], self.server.hub.database.read_text())
        async with self.http.post(target, json={"name": "Advanced"},
                                  headers={"Authorization": f"Bearer {self.server.hub.admin_token}"}) as response:
            self.assertEqual(response.status, 201)
        for _ in range(8):
            async with self.http.post(target, json={"password": ""}) as response:
                self.assertEqual(response.status, 401)
        async with self.http.post(target, json={"password": ""}) as response:
            self.assertEqual(response.status, 429)
