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
from tests.media import source_info
from tests.presenter_fixture import enrollment_request, grant_headers
from tests.viewer_fixture import create_room, discord_invite, PASSWORD


class ViewerAccessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = ROOT / "build/test-viewer-access"
        directory.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=directory)
        self.server = await Broadcast().start("127.0.0.1", 0, Path(self.temporary.name) / "tls")
        self.origin = f'https://localhost:{self.server.sockets[0].getsockname()[1]}'
        self.tls = ssl.create_default_context(cafile=str(Path(self.temporary.name) / "tls/localhost.crt"))
        self.http = ClientSession(connector=TCPConnector(ssl=self.tls))
        self.room, self.presenter_device = await create_room(self.server, self.origin)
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

    async def watch(self, room=None, token=None, cookie="", origin=None, name_protocol=None):
        protocols = ["gameroom"]
        token = self.token if token is None else token
        if token:
            protocols.append(f"token.{token}")
        if name_protocol:
            protocols.append(name_protocol)
        return await connect(self.origin.replace("https:", "wss:") + f'/watch/{(room or self.room)["id"]}',
                             ssl=self.tls, proxy=None, subprotocols=protocols,
                             additional_headers={"Cookie": cookie}, origin=origin)

    async def redeem_discord_invite(self, code, room=None):
        return await self.http.post(self.origin + f'/api/viewer/{(room or self.room)["id"]}/invite', json={"code": code})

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
        stored = json.dumps(self.server.hub.store.load()[0])
        self.assertNotIn(PASSWORD, stored)
        self.assertNotIn("replacement-password", stored)

    async def test_discord_invite_redeems_once_and_its_name_and_access_are_room_scoped(self):
        code = discord_invite(self.room, "Discord name")
        other, _ = await create_room(self.server, self.origin)
        async with await self.redeem_discord_invite(code, other) as response:
            self.assertEqual(response.status, 401)
        async with await self.redeem_discord_invite(code) as response:
            self.assertEqual(response.status, 204)
            name, morsel = next(iter(response.cookies.items()))
            cookie = f"{name}={morsel.value}"
        async with await self.redeem_discord_invite(code) as response:
            self.assertEqual(response.status, 401)
        pending = discord_invite(self.room, "Discord name")
        async with await self.watch(token="", cookie=cookie, name_protocol="name.Rm9yZ2Vk") as socket:
            self.assertEqual(json.loads(await socket.recv())["type"], "offline")
            self.assertEqual(self.room["broadcast"].viewer_names(), ["Discord name"])
            async with await self.redeem_discord_invite(pending) as response:
                self.assertEqual(response.status, 409)
        with self.assertRaises(InvalidStatus):
            await self.watch(other, "", cookie)
        device = self.server.hub.devices[self.room["device_id"]]
        await self.server.hub.viewer_password(device, "")
        async with await self.watch(token="", cookie=cookie) as socket:
            await socket.recv()
        async with await self.login() as response:
            self.assertEqual(response.status, 403)
        await self.server.hub.revoke_device(device["id"])
        with self.assertRaises(InvalidStatus):
            await self.watch(token="", cookie=cookie)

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

    async def test_clip_keyframe_requests_require_viewer_access_and_are_rate_limited(self):
        target = self.origin + f'/api/viewer/{self.room["id"]}/keyframe'
        regular = {"Authorization": f"Bearer {self.token}"}
        async with self.http.post(target, headers=regular) as response:
            self.assertEqual(response.status, 401)
        async with self.http.get(target) as response:
            self.assertEqual(response.status, 405)
        async with await self.redeem_discord_invite(discord_invite(self.room)) as response:
            self.assertEqual(response.status, 204)

        channel = self.origin.replace("https:", "wss:") + f'/ingest/{self.room["id"]}'
        async with connect(channel, ssl=self.tls, proxy=None,
                           additional_headers=await grant_headers(channel, self.tls, self.presenter_device)) as publisher:
            await publisher.send(source_info("Clip keyframe test", 640, 360, 30, "hevc"))
            async with asyncio.timeout(3):
                while self.room["broadcast"].info is None:
                    await asyncio.sleep(.01)
            async with await self.login() as response:
                self.assertEqual(response.status, 200)
            async with self.http.post(target, headers=regular) as response:
                self.assertEqual(response.status, 204)
            self.assertEqual(json.loads(await asyncio.wait_for(publisher.recv(), 1)), {"type": "request_idr"})
            async with self.http.post(target) as response:
                self.assertEqual(response.status, 204)
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(publisher.recv(), .1)

    async def test_enrollment_requires_generated_token(self):
        target = self.origin + "/api/devices"
        async with self.http.post(target, json={"name": "Relay", "password": "wrong"}) as response:
            self.assertEqual(response.status, 401)
        invitation = self.server.hub.issue_enrollment("Relay")
        body, key = enrollment_request(invitation["enrollment_token"])
        async with self.http.post(target, json=body) as response:
            self.assertEqual(response.status, 201)
            device = await response.json()
        self.assertNotIn("device_token", device)
        self.assertNotIn(key, json.dumps(self.server.hub.store.load()[0]))
        async with self.http.post(target, json={"name": "Advanced"},
                                  headers={"Authorization": f"Bearer {self.server.hub.admin_token}"}) as response:
            self.assertEqual(response.status, 401)
        async with self.http.post(target, json={"password": self.server.hub.admin_token}) as response:
            self.assertEqual(response.status, 401)
