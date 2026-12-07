import argparse
import asyncio
import contextlib
import hmac
import html
from http import HTTPStatus
import json
import logging
import os
from pathlib import Path
import signal
from urllib.parse import urlsplit

from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Response

from .core import MediaCore, ROOT

LOG = logging.getLogger("gamestream.server")
MAX_PACKET = 4 * 1024 * 1024 + 32


class ViewerFeed:
    """One bounded outgoing stream; network writes never run in ingest."""

    def __init__(self, broadcast, connection, discord_user_id=None):
        self.broadcast, self.connection = broadcast, connection
        self.discord_user_id = discord_user_id
        self.queue = asyncio.Queue(maxsize=broadcast.viewer_queue_packets)
        self.queued_bytes = 0
        self.closed = False
        self.close_task = None
        self.task = asyncio.create_task(self.run(), name="gameroom-viewer-sender")

    def enqueue(self, message):
        if self.closed:
            return False
        size = len(message) if isinstance(message, bytes) else len(message.encode("utf-8"))
        if self.queue.full() or self.queued_bytes + size > self.broadcast.viewer_queue_bytes:
            self.fail("Viewer fell behind; reconnect to resume")
            return False
        # Queue references to the same immutable compressed bytes for all viewers.
        self.queue.put_nowait((asyncio.get_running_loop().time(), message, size))
        self.queued_bytes += size
        return True

    def fail(self, reason):
        if self.closed:
            return
        LOG.info("Viewer disconnected. %s", reason)
        self.closed = True
        self.broadcast.remove_viewer(self.connection, self)
        while not self.queue.empty():
            self.queue.get_nowait()
        self.queued_bytes = 0
        if asyncio.current_task() is not self.task:
            self.task.cancel()
        self.close_task = asyncio.create_task(self.close(reason), name="gameroom-viewer-close")

    async def close(self, reason):
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.connection.close(1013, reason), 1)

    async def run(self):
        try:
            while True:
                queued_at, message, size = await self.queue.get()
                self.queued_bytes -= size
                if asyncio.get_running_loop().time() - queued_at > self.broadcast.viewer_queue_seconds:
                    self.fail("Viewer fell behind; reconnect to resume")
                    return
                async with asyncio.timeout(self.broadcast.viewer_send_timeout):
                    await self.connection.send(message)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.fail("Viewer connection stalled; reconnect to resume")

    async def stop(self):
        self.closed = True
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        if self.close_task:
            await self.close_task
        while not self.queue.empty():
            self.queue.get_nowait()
        self.queued_bytes = 0


class Broadcast:
    def __init__(self, token="", web_root=None, on_live=None, on_offline=None, on_viewers=None,
                 *, viewer_queue_bytes=16 * 1024 * 1024, viewer_queue_packets=256,
                 viewer_send_timeout=2.0, viewer_queue_seconds=0.5):
        if min(viewer_queue_bytes, viewer_queue_packets, viewer_send_timeout, viewer_queue_seconds) <= 0:
            raise ValueError("Viewer queue limits and timeouts must be positive")
        self.token = token
        self.web_root = Path(web_root or ROOT / "web")
        self.publisher = None
        self.last_keyframe_request = -float("inf")
        self.ended = False
        self.viewers = {}
        self.feeds = {}
        self.viewer_queue_bytes = viewer_queue_bytes
        self.viewer_queue_packets = viewer_queue_packets
        self.viewer_send_timeout = viewer_send_timeout
        self.viewer_queue_seconds = viewer_queue_seconds
        self.ready = set()
        self.info = None
        self.packets = 0
        self.bytes = 0
        self.on_live = on_live
        self.on_offline = on_offline
        self.on_viewers = on_viewers

    def response(self, status, body, content_type="text/html; charset=utf-8"):
        body = body.encode() if isinstance(body, str) else body
        return Response(status, HTTPStatus(status).phrase, Headers({
            "Content-Type": content_type, "Content-Length": str(len(body)),
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        }), body)

    def status(self):
        source = html.escape(self.info["source"]) if self.info else "No source connected"
        labels = {"h264": "H.264", "hevc": "HEVC", "av1": "AV1"}
        facts = []
        if self.info:
            facts.extend((
                ("Resolution", f'{self.info["width"]} × {self.info["height"]}'),
                ("Target frame rate", f'{self.info["fps"]} fps'),
                ("Video codec", labels[self.info["codec"]]),
                ("Audio codec", "Opus"),
                ("Target bitrate", f'{self.info["bitrate"] / 1000:g} Mbps'),
            ))
        rows = "".join(f"<div><dt>{label}</dt><dd>{value}</dd></div>" for label, value in facts)
        names = "".join(f"<li>{html.escape(name)}</li>" for name in self.viewer_names())
        return (f'<div class="source"><span class="dot {"live" if self.publisher else ""}"></span><strong>{source}</strong></div>'
                f'<dl class="stream-facts">{rows}</dl>'
                f'<span id="viewer-count" hx-swap-oob="innerHTML">{len(self.viewers)}</span>'
                f'<ul id="viewer-list" hx-swap-oob="innerHTML">{names}</ul>')

    def viewer_names(self):
        return list(self.viewers.values())

    def has_discord_viewer(self, user_id):
        return any(feed.discord_user_id == user_id for feed in self.feeds.values())

    def process_request(self, connection, request):
        path = urlsplit(request.path).path
        if request.headers.get("Upgrade", "").lower() == "websocket":
            if path == "/ingest":
                supplied = request.headers.get("Authorization", "")
                if not hmac.compare_digest(supplied, f"Bearer {self.token}"):
                    return self.response(401, "Relay token required", "text/plain")
            elif path != "/watch":
                return self.response(404, "Not found", "text/plain")
            return None
        # websockets' HTTP parser already rejects methods other than GET.
        if path == "/health":
            return self.response(200, json.dumps({"ok": True, "source": self.info, "viewers": len(self.viewers), "wasm": True}), "application/json")
        if path == "/status":
            return self.response(200, self.status())
        routes = {
            "/": ("index.html", "text/html; charset=utf-8"),
            "/admin": ("admin.html", "text/html; charset=utf-8"),
            "/admin/": ("admin.html", "text/html; charset=utf-8"),
            "/admin.js": ("admin.js", "text/javascript"),
            "/admin.css": ("admin.css", "text/css"),
            "/player.js": ("player.js", "text/javascript"),
            "/native-playback.js": ("native-playback.js", "text/javascript"),
            "/clips.js": ("clips.js", "text/javascript"),
            "/clip-worker.js": ("clip-worker.js", "text/javascript"),
            "/appearance.js": ("appearance.js", "text/javascript"),
            "/core.js": ("core.js", "text/javascript"),
            "/style.css": ("style.css", "text/css"),
            "/core.wasm": ("core.wasm", "application/wasm"),
            "/vendor/htmx.min.js": ("vendor/htmx.min.js", "text/javascript"),
            "/vendor/mediabunny.min.mjs": ("vendor/mediabunny.min.mjs", "text/javascript"),
            "/vendor/MEDIABUNNY-LICENSE": ("vendor/MEDIABUNNY-LICENSE", "text/plain"),
        }
        if path not in routes:
            return self.response(404, "Not found", "text/plain")
        filename, mime = routes[path]
        try:
            return self.response(200, (self.web_root / filename).read_bytes(), mime)
        except FileNotFoundError:
            return self.response(503, "Build the web assets first", "text/plain")

    @staticmethod
    def parse_hello(raw):
        if not isinstance(raw, str) or len(raw) > 4096:
            raise ValueError("Expected a source description")
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("type") != "source":
            raise ValueError("Expected a source description")
        for field in ("width", "height", "fps"):
            if type(data.get(field)) is not int or not 1 <= data[field] <= 16384:
                raise ValueError(f"Invalid {field}")
        codec = data.get('codec', 'h264')
        if codec not in ('h264', 'hevc', 'av1'):
            raise ValueError('Unknown video codec')
        bitrate = data.get('bitrate', 60000)
        if type(bitrate) is not int or not 1 <= bitrate <= 1000000:
            raise ValueError('Invalid bitrate')
        return {"type": "source", "source": str(data.get("source", "Sunshine"))[:160],
                "width": data["width"], "height": data["height"], "fps": data["fps"],
                "codec": codec, "bitrate": bitrate,
                "audio": "opus", "sampleRate": 48000, "channels": 2}

    async def notify(self, message):
        for viewer in tuple(self.viewers):
            self.feeds[viewer].enqueue(message)

    def remove_viewer(self, connection, feed):
        if self.feeds.get(connection) is feed:
            self.feeds.pop(connection, None)
            self.viewers.pop(connection, None)
            self.ready.discard(connection)
            if self.on_viewers:
                self.on_viewers()

    async def ingest(self, connection):
        if self.ended:
            await connection.close(1000, "Stream ended")
            return
        if self.publisher is not None:
            await connection.close(1013, "A source is already connected")
            return
        self.publisher = connection
        self.last_keyframe_request = -float("inf")
        live = False
        try:
            self.info = self.parse_hello(await asyncio.wait_for(connection.recv(), 10))
            core = MediaCore()
            self.ready.clear()
            await self.notify(json.dumps(self.info))
            LOG.info("Source connected: %s", self.info["source"])
            async for packet in connection:
                if self.ended:
                    break
                if not isinstance(packet, bytes):
                    raise ValueError("Only binary media is accepted after the source description")
                info = core.process(packet)
                if info['kind'] == 1 and info['format'] != {'h264': 1, 'hevc': 2, 'av1': 3}[self.info['codec']]:
                    raise ValueError('Media codec does not match the source description')
                self.packets += 1
                self.bytes += len(packet)
                if not live and info['kind'] == 1 and info['key']:
                    live = True
                    if self.on_live:
                        await self.on_live()
                if self.ended:
                    break
                for viewer in tuple(self.viewers):
                    if viewer not in self.ready:
                        if info["kind"] != 1 or not info["key"]:
                            continue
                        self.ready.add(viewer)
                    self.feeds[viewer].enqueue(packet)
                # Buffered publisher messages must still give outgoing tasks time.
                await asyncio.sleep(0)
        except (ValueError, KeyError, TypeError, json.JSONDecodeError, asyncio.TimeoutError) as error:
            LOG.warning("Rejected source: %s", error)
            await connection.close(1008, "Invalid source stream")
        except ConnectionClosed:
            pass
        finally:
            self.publisher = None
            self.info = None
            self.ready.clear()
            if not self.ended:
                await self.notify(json.dumps({"type": "offline"}))
                if self.on_offline:
                    await self.on_offline()
            LOG.info("Source disconnected")

    async def request_keyframe(self, *, minimum_interval=0):
        publisher = self.publisher
        now = asyncio.get_running_loop().time()
        if publisher is None or self.info is None or now - self.last_keyframe_request < minimum_interval:
            return
        self.last_keyframe_request = now
        with contextlib.suppress(ConnectionClosed, TimeoutError):
            async with asyncio.timeout(1):
                await publisher.send(json.dumps({"type": "request_idr"}))

    async def watch(self, connection, name="Guest", *, discord_user_id=None):
        if self.ended:
            await connection.close(1000, "Stream ended")
            return
        self.viewers[connection] = name
        feed = ViewerFeed(self, connection, discord_user_id)
        self.feeds[connection] = feed
        if self.on_viewers:
            self.on_viewers()
        try:
            feed.enqueue(json.dumps(self.info or {"type": "offline"}))
            await self.request_keyframe()
            async for _ in connection:
                # Watching has no application input/control channel, even for hand-crafted packets.
                await connection.close(1008, "View-only connection")
                break
        except ConnectionClosed:
            pass
        finally:
            self.remove_viewer(connection, feed)
            await feed.stop()

    async def close_connections(self):
        connections = tuple(self.viewers) + ((self.publisher,) if self.publisher else ())
        await asyncio.gather(*(asyncio.wait_for(connection.close(1000, "Stream ended"), 2)
                               for connection in connections), return_exceptions=True)

    async def close_publisher(self):
        if self.publisher is not None:
            await asyncio.wait_for(self.publisher.close(1000, "Capture stopped"), 2)

    async def handler(self, connection):
        path = urlsplit(connection.request.path).path
        if path == "/ingest":
            await self.ingest(connection)
        else:
            await self.watch(connection)

    async def start(self, host="0.0.0.0", port=18443, certificates="data/tls", unix_socket=None):
        # HTTP APIs and media share one TLS listener. The adapter retains the
        # existing Broadcast API for the native sender and transport tests.
        from .http import HttpServer
        return await HttpServer(self, certificates).start(host, port, unix_socket)


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=18443)
    parser.add_argument("--certificates", default=os.environ.get("TLS_DIRECTORY", "data/tls"))
    args = parser.parse_args()
    app = Broadcast(os.environ.get("RELAY_TOKEN", ""))
    server = await app.start(args.host, args.port, args.certificates)
    scheme = "https" if os.environ.get("TLS_ENABLED", "1").lower() in ("1", "true", "yes") else "http"
    LOG.info("Viewer: %s://localhost:%d", scheme, args.port)
    stop = asyncio.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(signum, stop.set)
    async with server:
        await stop.wait()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    asyncio.run(main())
