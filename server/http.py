"""One TLS listener for HTTP control APIs and the existing binary WSS transport."""
import asyncio
import contextlib
import json
import logging
import os
from pathlib import Path
import re
import ssl

from aiohttp import web, WSMsgType
from websockets.exceptions import ConnectionClosed
from yarl import URL

from .app import MAX_PACKET
from .certificates import ensure_certificate
from .control import ControlHub, ApiError
from .viewers import ViewerAccess, nickname_from_protocol
from .admin import Admin
from .core import MediaCore
from .proxy import ClientAddress


LOG = logging.getLogger(__name__)
DOCUMENT_POLICY = (
    "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
    "form-action 'self'; style-src 'self'; img-src 'self' data:"
)
WEBSOCKET_AUTHORITY = re.compile(r"(?:[a-zA-Z0-9._-]+|\[[a-fA-F0-9:.]+\])(?::[0-9]+)?")


class Socket:
    """The small socket interface used by Broadcast, independent of HTTP stack."""
    def __init__(self, socket, request):
        self.socket, self.request = socket, request

    async def send(self, value):
        try:
            if isinstance(value, bytes):
                await self.socket.send_bytes(value)
            else:
                await self.socket.send_str(value)
        except (ConnectionResetError, RuntimeError) as error:
            raise ConnectionClosed(None, None) from error

    async def recv(self):
        message = await self.socket.receive()
        if message.type in (WSMsgType.TEXT, WSMsgType.BINARY):
            return message.data
        raise ConnectionClosed(None, None)

    async def close(self, code=1000, reason=""):
        await self.socket.close(code=code, message=reason.encode())

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return await self.recv()
        except ConnectionClosed:
            raise StopAsyncIteration


class HttpServer:
    def __init__(self, broadcast, certificates):
        self.broadcast, self.certificates = broadcast, certificates
        directory = Path(os.environ.get("CONTROL_DIRECTORY", str(Path(certificates).parent / "control")))
        self.hub = ControlHub(directory, broadcast.web_root)
        self.viewer_access = ViewerAccess()
        self.client_address = ClientAddress(os.environ.get("TRUSTED_PROXY_NETWORKS", ""))
        self.admin = Admin(self.hub, self.client_address)
        broadcast.control = self.hub
        self.websockets = set()
        self.shutdown = None
        self.discord = None

    async def start(self, host, port, unix_socket=None):
        # Compile and instantiate once before opening the readiness endpoint.
        MediaCore()
        tls = None
        if os.environ.get("TLS_ENABLED", "1").lower() in ("1", "true", "yes"):
            cert, key = ensure_certificate(self.certificates)
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.minimum_version = ssl.TLSVersion.TLSv1_2
            tls.load_cert_chain(cert, key)
        app = web.Application(client_max_size=128 * 1024)
        app.on_response_prepare.append(self.browser_security_headers)
        if os.environ.get("DISCORD_ENABLED", "0").lower() in ("1", "true", "yes"):
            from .discord import attach_discord
            self.discord = attach_discord(app, self.hub)
        else:
            LOG.info("Discord command sync skipped. DISCORD_ENABLED is off")
        app.router.add_route("*", "/{path:.*}", self.handle)
        self.runner = web.AppRunner(app, access_log=None, shutdown_timeout=2)
        await self.runner.setup()
        site = web.UnixSite(self.runner, str(unix_socket), ssl_context=tls) if unix_socket else web.TCPSite(self.runner, host, port, ssl_context=tls)
        await site.start()
        self.sockets = site._server.sockets
        return self

    def close(self):
        if self.shutdown is None:
            self.shutdown = asyncio.create_task(self._close())

    async def _close(self):
        await asyncio.gather(*(socket.close(code=1001, message=b"Server shutting down") for socket in tuple(self.websockets)), return_exceptions=True)
        await self.runner.cleanup()

    async def wait_closed(self):
        if self.shutdown:
            await self.shutdown

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.close()
        await self.wait_closed()

    async def socket(self, request, handler, protocols=(), max_size=MAX_PACKET):
        socket = web.WebSocketResponse(protocols=protocols, compress=False, max_msg_size=max_size, heartbeat=25)
        await socket.prepare(request)
        self.websockets.add(socket)
        try:
            await handler(Socket(socket, request))
        finally:
            self.websockets.discard(socket)
            await socket.close()
        return socket

    async def handle(self, request):
        try:
            return await self.route(request)
        except ApiError as error:
            return web.json_response({"error": error.code, "message": error.message, **error.extra}, status=error.status, headers={"Cache-Control": "no-store"})
        except (json.JSONDecodeError, UnicodeDecodeError):
            return web.json_response({"error": "invalid_json", "message": "Expected a JSON object"}, status=400)

    async def browser_security_headers(self, request, response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        if request.path == "/clip-worker.js":
            response.headers["Content-Security-Policy"] = "default-src 'none'; script-src 'self'"
        if response.content_type != "text/html":
            return
        response.headers["X-Frame-Options"] = "DENY"
        if request.path == "/" or request.path.startswith("/r/"):
            # Some browsers require an explicit WebSocket origin in addition to 'self'.
            source = ""
            try:
                origin = (URL(self.hub.public_url) if self.hub.public_url else request.url).origin()
                if WEBSOCKET_AUTHORITY.fullmatch(origin.raw_authority):
                    source = f" {origin.with_scheme('wss' if origin.scheme == 'https' else 'ws')}"
            except ValueError:
                pass
            policy = (f"{DOCUMENT_POLICY}; script-src 'self' 'wasm-unsafe-eval'; "
                      f"connect-src 'self'{source}; worker-src 'self'; media-src blob:")
        else:
            policy = f"{DOCUMENT_POLICY}; script-src 'self'; connect-src 'self'"
        response.headers["Content-Security-Policy"] = policy

    async def route(self, request):
        path = request.path
        upgrade = request.headers.get("Upgrade", "").lower() == "websocket"
        if path.startswith("/api/admin/"):
            return await self.admin.handle(request)
        if path.startswith("/api/viewer/"):
            room_id, separator, action = path[len("/api/viewer/"):].partition("/")
            room = self.hub.room(room_id)
            token = self.hub.bearer(request)
            if separator:
                if request.method != "POST":
                    raise ApiError(405, "method_not_allowed", "Use POST")
                if action == "keyframe":
                    self.authorize_viewer(request, room, token)
                    await room["broadcast"].request_keyframe(minimum_interval=1)
                    return web.Response(status=204, headers={"Cache-Control": "no-store"})
                if action == "invite":
                    self.require_viewer_origin(request)
                    body = await self.hub.body(request)
                    response = web.Response(status=204, headers={"Cache-Control": "no-store"})
                    self.viewer_access.redeem_discord_invite(response, room, body.get("code"))
                    return response
                raise ApiError(404, "not_found", "Not found")
            if request.method == "GET" and not token and self.viewer_access.discord_identity(request, room):
                return web.json_response({"authenticated": True}, headers={"Cache-Control": "no-store"})
            self.hub.authenticate_viewer(room, token)
            if request.method == "POST":
                self.require_viewer_origin(request)
                body = await self.hub.body(request)
                if not room.get("password_hash"):
                    raise ApiError(403, "stream_password_not_set", "The stream owner has not set a password")
                password_hash = room["password_hash"]
                await self.viewer_access.attempts.verify(self.client_address(request), body.get("password"), password_hash)
                if room.get("password_hash") != password_hash or room["status"] == "stopped":
                    raise ApiError(401, "stream_password_changed", "Stream access changed. Try again")
                response = web.json_response({"authenticated": True}, headers={"Cache-Control": "no-store"})
                self.viewer_access.grant(response, room)
                return response
            if request.method != "GET":
                raise ApiError(405, "method_not_allowed", "Use GET or POST")
            return web.json_response({"authenticated": self.viewer_access.authenticated(request, room),
                                      "password_configured": bool(room.get("password_hash"))},
                                     headers={"Cache-Control": "no-store"})
        if path == "/discord/interactions" and self.discord is None:
            raise ApiError(404, "discord_disabled", "Discord integration is not enabled")
        if path.startswith("/api/"):
            return await self.hub.api(request)
        if path == "/control":
            if not upgrade:
                raise ApiError(400, "websocket_required", "Use a device control WebSocket")
            device = self.hub.authenticate_device(request)
            if device.get("socket"):
                raise ApiError(409, "already_connected", "This relay already has a control connection")
            return await self.socket(request, lambda connection: self.hub.control(device, connection, request), max_size=65536)
        if path.startswith("/ingest/") or path.startswith("/watch/"):
            if not upgrade:
                raise ApiError(400, "websocket_required", "Use a media WebSocket")
            role, room_id = path.strip("/").split("/", 1)
            room = self.hub.room(room_id)
            if role == "ingest":
                device = self.hub.authenticate_device(request)
                if device["id"] != room["device_id"]:
                    raise ApiError(403, "wrong_relay", "This room belongs to another relay")
                return await self.socket(request, lambda connection: self.hub.ingest(room, connection))
            offered = [value.strip() for value in request.headers.get("Sec-WebSocket-Protocol", "").split(",")]
            supplied = next((value[6:] for value in offered if value.startswith("token.")), "")
            identity = self.authorize_viewer(request, room, supplied)
            name = identity["name"] if identity else nickname_from_protocol(offered)
            user_id = identity["user_id"] if identity else None
            # Keep the previous application name as an alias for already-open
            # players. The token protocol is never selected or reflected.
            return await self.socket(request, lambda connection: room["broadcast"].watch(connection, name, discord_user_id=user_id),
                                     protocols=("gameroom", "screenroom"))
        if path.startswith("/status/"):
            room = self.hub.room(path[len("/status/"):])
            self.authorize_viewer(request, room, self.hub.bearer(request))
            return self.response(self.broadcast.response(200, room["broadcast"].status()))
        if path.startswith("/r/"):
            # The fragment secret stays in the browser, including on Discord previews.
            room_id = path[len("/r/"):]
            self.hub.room(room_id)
            response = self.static("/", request)
            response.body = response.body.replace(b'hx-get="/status"', f'hx-get="/status/{room_id}"'.encode())
            response.headers.pop("Content-Length", None)
            return response
        if upgrade:
            raise ApiError(404, "not_found", "Not found")
        if path == "/status":
            raise ApiError(401, "room_required", "Open a stream link")
        if path == "/health":
            return web.json_response({"ok": True, "wasm": True}, headers={"Cache-Control": "no-store"})
        return self.static(path, request)

    def require_viewer_origin(self, request):
        origin = request.headers.get("Origin")
        allowed_origins = {self.hub.public_url, f"{request.scheme}://{request.host}"}
        if origin and origin not in allowed_origins:
            raise ApiError(403, "wrong_origin", "Use this server's player page")

    def authorize_viewer(self, request, room, token):
        self.require_viewer_origin(request)
        if not token:
            identity = self.viewer_access.discord_identity(request, room)
            if identity:
                return identity
        self.hub.authenticate_viewer(room, token)
        if not self.viewer_access.authenticated(request, room):
            raise ApiError(401, "stream_password_required", "Enter the stream password")

    def static(self, path, request):
        if request.method not in ("GET", "HEAD"):
            raise ApiError(405, "method_not_allowed", "Use GET")
        # Reuse the static allowlist and legacy status/health representation.
        from types import SimpleNamespace
        return self.response(self.broadcast.process_request(None, SimpleNamespace(path=path, headers={})))

    @staticmethod
    def response(response):
        headers = dict(response.headers.raw_items())
        headers["Referrer-Policy"] = "no-referrer"
        return web.Response(status=response.status_code, body=response.body, headers=headers)
