import asyncio
import json
from pathlib import Path
import ssl
import tempfile
import unittest
import urllib.request
from aiohttp import ClientSession, TCPConnector
from tests.presenter_fixture import grant_headers
from tests.viewer_fixture import create_room, PASSWORD
from urllib.parse import urlsplit, parse_qs

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from tests.media import create_demo, is_keyframe, packet, source_info
from server.app import Broadcast
from server.core import MediaCore, ROOT


class CoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = ROOT / 'build/test-media'
        cls.video, cls.audio = create_demo(cls.work, 320, 180, 30, 1)

    def test_real_h264_and_opus(self):
        core = MediaCore()
        for i, frame in enumerate(self.video):
            parsed = core.process(packet(1, frame, i * 33333, 33333, i, is_keyframe(frame)))
            self.assertEqual(parsed['kind'], 1)
            self.assertEqual(parsed['timestamp'], i * 33333)
            self.assertTrue(parsed['codec'].startswith('avc1.'))
            # AVCC output is length-prefixed; the browser receives complete NALs.
            out = core.output()
            offset = 0
            while offset < len(out):
                size = int.from_bytes(out[offset:offset + 4], 'big')
                self.assertGreater(size, 0)
                offset += 4 + size
            self.assertEqual(offset, len(out))
        for i, audio in enumerate(self.audio):
            parsed = core.process(packet(2, audio, i * 10000, 10000, i))
            self.assertEqual(parsed['kind'], 2)
            self.assertEqual(core.output(), audio)

    def test_corrupt_packets_and_false_keyframes_are_rejected(self):
        frame = self.video[0]
        valid = packet(1, frame, 0, 33333, key=True)
        for invalid in [b'', b'junk', valid[:-1], b'BAD!' + valid[4:], packet(1, frame, 0, 33333, key=False), packet(2, b'x', 0, 0)]:
            with self.subTest(length=len(invalid)), self.assertRaises(ValueError):
                MediaCore().process(invalid)


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        work = ROOT / 'build/test-transport'
        work.mkdir(parents=True, exist_ok=True)
        self.directory = tempfile.TemporaryDirectory(dir=work)
        self.app = Broadcast()
        self.server = await self.app.start('127.0.0.1', 0, Path(self.directory.name) / 'tls')
        self.port = self.server.sockets[0].getsockname()[1]
        self.tls = ssl.create_default_context(cafile=str(Path(self.directory.name) / 'tls/localhost.crt'))
        self.url = f'wss://localhost:{self.port}'
        self.room, self.publisher_device = await create_room(self.server, f'https://localhost:{self.port}')
        self.viewer_token = parse_qs(urlsplit(self.room['watch_url']).fragment)['token'][0]
        self.app = self.room['broadcast']
        async with ClientSession(connector=TCPConnector(ssl=self.tls)) as session:
            async with session.post(f'https://localhost:{self.port}/api/viewer/{self.room["id"]}',
                                    headers={'Authorization': f'Bearer {self.viewer_token}'}, json={'password': PASSWORD}) as response:
                self.assertEqual(response.status, 200)
                self.cookie = '; '.join(f'{name}={cookie.value}' for name, cookie in response.cookies.items())
        self.clients = []

    async def asyncTearDown(self):
        for client in self.clients:
            await client.close()
        self.server.close()
        await self.server.wait_closed()
        self.directory.cleanup()

    async def client(self, path, token=None):
        path += f'/{self.room["id"]}'
        if token == "test-relay":
            headers = await grant_headers(self.url + path, self.tls, self.publisher_device)
        elif token:
            headers = {"Authorization": f"Bearer {token}"}
        else:
            headers = {"Cookie": self.cookie}
        client = await connect(self.url + path, ssl=self.tls, proxy=None,
                               subprotocols=['gameroom', f'token.{self.viewer_token}'] if not token else None,
                               additional_headers=headers)
        self.clients.append(client)
        return client

    async def recv(self, client):
        return await asyncio.wait_for(client.recv(), 3)

    async def test_https_page_and_wasm(self):
        def request(path):
            with urllib.request.urlopen(f'https://localhost:{self.port}{path}', context=self.tls, timeout=3) as response:
                return response.status, response.headers['Content-Type'], response.read()
        status, mime, body = await asyncio.to_thread(request, '/')
        self.assertEqual(status, 200)
        self.assertIn(b'hx-get="/status"', body)
        status, mime, body = await asyncio.to_thread(request, '/core.wasm')
        self.assertEqual(mime, 'application/wasm')
        self.assertEqual(body[:4], b'\x00asm')

    async def test_pages_serve_the_gameroom_icon(self):
        origin = f"https://localhost:{self.port}"
        async with ClientSession(connector=TCPConnector(ssl=self.tls)) as session:
            for path in ("/", f'/r/{self.room["id"]}', "/admin"):
                with self.subTest(path=path):
                    async with session.get(origin + path) as response:
                        self.assertEqual(response.status, 200)
                        page = await response.text()
                        self.assertIn('rel="icon" type="image/png" sizes="256x256" href="/icon.png"', page)
                        self.assertIn('rel="apple-touch-icon" href="/icon.png"', page)
            async with session.get(origin + "/icon.png") as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.content_type, "image/png")
                self.assertTrue((await response.read()).startswith(b"\x89PNG\r\n\x1a\n"))

    async def test_browser_policies_allow_only_the_resources_each_page_uses(self):
        origin = f"https://localhost:{self.port}"
        async with ClientSession(connector=TCPConnector(ssl=self.tls)) as session:
            for path in ("/", f'/r/{self.room["id"]}', "/admin"):
                with self.subTest(path=path):
                    async with session.get(origin + path) as response:
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
                        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
                        policy = response.headers["Content-Security-Policy"]
                        self.assertIn("frame-ancestors 'none'", policy)
                        self.assertIn("base-uri 'none'", policy)
                        self.assertNotIn("'unsafe-inline'", policy)
                        self.assertNotIn("'unsafe-eval'", policy)
                        if path == "/admin":
                            self.assertNotIn("wasm-unsafe-eval", policy)
                            self.assertNotIn("worker-src", policy)
                        else:
                            self.assertIn(f"connect-src 'self' {self.url}", policy)
                            self.assertIn("script-src 'self' 'wasm-unsafe-eval'", policy)
                            self.assertIn("worker-src 'self'", policy)
                            self.assertIn("media-src blob:", policy)
            async with session.get(origin + "/clip-worker.js") as response:
                self.assertEqual(response.headers["Content-Security-Policy"], "default-src 'none'; script-src 'self'")

    async def test_wss_fans_out_identical_media_to_two_viewers(self):
        first = await self.client('/watch')
        second = await self.client('/watch')
        self.assertEqual(json.loads(await self.recv(first))['type'], 'offline')
        await self.recv(second)
        publisher = await self.client('/ingest', 'test-relay')
        await publisher.send(source_info('Test Sunshine bridge', 320, 180, 30))
        self.assertEqual(json.loads(await self.recv(first))['source'], 'Test Sunshine bridge')
        await self.recv(second)
        video, audio = await asyncio.to_thread(create_demo, Path(self.directory.name) / 'media', 320, 180, 30, 1)
        records = [packet(1, video[0], 0, 33333, key=True), packet(2, audio[0], 0, 10000),
                   packet(1, video[1], 33333, 33333)]
        for record in records:
            await publisher.send(record)
            self.assertEqual(await self.recv(first), record)
            self.assertEqual(await self.recv(second), record)
        self.assertEqual(self.app.packets, 3)

    async def test_viewers_cannot_send_input_and_ingest_requires_token(self):
        with self.assertRaises(InvalidStatus):
            await self.client('/ingest', 'wrong')
        viewer = await self.client('/watch')
        await self.recv(viewer)
        await viewer.send(json.dumps({'type': 'keyboard', 'key': 'x'}))
        with self.assertRaises(ConnectionClosed):
            await self.recv(viewer)
        self.assertEqual(viewer.close_code, 1008)

    async def test_malformed_source_is_closed(self):
        publisher = await self.client('/ingest', 'test-relay')
        await publisher.send(source_info('Malformed source', 320, 180, 30))
        await publisher.send(b'not a media record')
        with self.assertRaises(ConnectionClosed):
            await self.recv(publisher)
        self.assertEqual(publisher.close_code, 1008)


if __name__ == '__main__':
    unittest.main()
