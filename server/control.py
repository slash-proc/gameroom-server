"""Device identity and stream ownership. Media remains in Broadcast/Wasmtime."""
import asyncio
import contextlib
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import time
from urllib.parse import parse_qs, urlsplit

from aiohttp import web
from websockets.exceptions import ConnectionClosed


class ApiError(Exception):
    def __init__(self, status, code, message, **extra):
        self.status, self.code, self.message, self.extra = status, code, message, extra
        super().__init__(message)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def settings(value):
    if not isinstance(value, dict):
        raise ApiError(400, "invalid_settings", "Expected stream settings")
    result = {}
    for field, low, high in (("width", 1, 8192), ("height", 1, 8192), ("fps", 1, 240), ("bitrate", 1000, 300000)):
        number = value.get(field)
        if type(number) is not int or not low <= number <= high:
            raise ApiError(400, "invalid_settings", f"{field} must be between {low} and {high}")
        result[field] = number
    codec = value.get("codec")
    if codec not in ("h264", "hevc", "av1"):
        raise ApiError(400, "invalid_settings", "Choose H.264, HEVC, or AV1")
    host = value.get("host", "")
    if not isinstance(host, str) or not 1 <= len(host) <= 253 or any(ord(char) < 33 for char in host):
        raise ApiError(400, "invalid_settings", "Set the Sunshine host")
    result.update(host=host, codec=codec)
    app_id = value.get("app_id")
    if app_id is not None and (type(app_id) is not int or not 0 <= app_id <= 0x7fffffff):
        raise ApiError(400, "invalid_settings", "Invalid Sunshine application")
    result["app_id"] = app_id
    return result


class ControlHub:
    def __init__(self, directory, web_root):
        self.directory, self.web_root = Path(directory), web_root
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.database = self.directory / "devices.json"
        self.devices = json.loads(self.database.read_text()) if self.database.exists() else {}
        self.rooms, self.codes = {}, {}
        bootstrap_path = self.directory / "bootstrap.env"
        stored = dict(line.split("=", 1) for line in bootstrap_path.read_text().splitlines() if "=" in line) if bootstrap_path.exists() else {}
        self.admin_token = os.environ.get("ADMIN_TOKEN") or stored.get("ADMIN_TOKEN") or secrets.token_urlsafe(32)
        self.bot_token = os.environ.get("BOT_CONTROL_TOKEN") or stored.get("BOT_CONTROL_TOKEN") or secrets.token_urlsafe(32)
        enrollment_password = os.environ.get("RELAY_ENROLLMENT_PASSWORD") or stored.get("RELAY_ENROLLMENT_PASSWORD") or secrets.token_urlsafe(24)
        if "\n" in enrollment_password or "\r" in enrollment_password:
            raise ValueError("RELAY_ENROLLMENT_PASSWORD must be a single line")
        from .viewers import password_digest, PasswordAttempts
        self.enrollment_hash = password_digest(enrollment_password)
        self.enrollment_attempts = PasswordAttempts()
        self.write_private(bootstrap_path, f"ADMIN_TOKEN={self.admin_token}\nBOT_CONTROL_TOKEN={self.bot_token}\nRELAY_ENROLLMENT_PASSWORD={enrollment_password}\n")
        self.public_url = os.environ.get("PUBLIC_URL", "").rstrip("/")
        if self.public_url and (urlsplit(self.public_url).scheme != "https" or urlsplit(self.public_url).path not in ("", "/")):
            raise ValueError("PUBLIC_URL must be an HTTPS origin")

    @staticmethod
    def write_private(path, value):
        temporary = path.with_suffix(path.suffix + ".new")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as output:
            output.write(value)
        os.chmod(temporary, 0o600)
        temporary.replace(path)

    def persist(self):
        serializable = {key: {field: value for field, value in device.items() if field not in ("socket", "room_id", "origin")} for key, device in self.devices.items()}
        self.write_private(self.database, json.dumps(serializable, indent=2))

    @staticmethod
    def bearer(request):
        header = request.headers.get("Authorization", "")
        return header[7:] if header.startswith("Bearer ") else ""

    def require_role(self, request, token):
        if not hmac.compare_digest(digest(self.bearer(request)), digest(token)):
            raise ApiError(401, "unauthorized", "A valid service token is required")

    def authenticate_device(self, request):
        hashed = digest(self.bearer(request))
        for device in self.devices.values():
            if hmac.compare_digest(hashed, device["token_hash"]):
                return device
        raise ApiError(401, "unauthorized", "A valid relay token is required")

    @staticmethod
    def authenticate_viewer(room, token):
        if token:
            hashed = digest(token)
            if hmac.compare_digest(hashed, room["discord_token_hash"]):
                return "discord"
            if hmac.compare_digest(hashed, room["token_hash"]):
                return "password"
        raise ApiError(401, "invalid_viewer_token", "This viewing link is invalid or has expired")

    def room(self, room_id):
        room = self.rooms.get(room_id)
        if not room or room["status"] == "stopped":
            raise ApiError(404, "room_not_found", "This stream has ended")
        return room

    async def send(self, device, value):
        socket = device.get("socket")
        if not socket:
            raise ApiError(409, "relay_offline", "Open Gameroom and connect this relay first")
        try:
            await socket.send(json.dumps(value))
        except ConnectionClosed:
            raise ApiError(409, "relay_offline", "The relay disconnected")

    async def state(self, device, room):
        with contextlib.suppress(ApiError):
            await self.send(device, {"type": "state", **self.room_state(room)})

    @staticmethod
    def room_state(room, discord=False):
        result = {"room_id": room["id"], "status": room["status"]}
        if room["status"] == "live":
            result["watch_url"] = room["discord_watch_url"] if discord else room["watch_url"]
        if room.get("error"):
            result["error"] = room["error"]
        return result

    async def live(self, room):
        if room["status"] == "stopped":
            return
        room["status"] = "live"
        room.pop("error", None)
        await self.state(self.devices[room["device_id"]], room)

    async def offline(self, room):
        if room["status"] not in ("stopped", "error"):
            room["status"] = "starting"
            await self.state(self.devices[room["device_id"]], room)

    def new_room(self, device):
        from .app import Broadcast
        room_id, token, discord_token = secrets.token_urlsafe(18), secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        room = {"id": room_id, "device_id": device["id"], "status": "starting", "token_hash": digest(token),
                "watch_url": f'{device["origin"]}/r/{room_id}#token={token}',
                "discord_token_hash": digest(discord_token),
                "discord_watch_url": f'{device["origin"]}/r/{room_id}#token={discord_token}',
                "password_hash": device.get("viewer_password_hash", "")}
        room["broadcast"] = Broadcast(web_root=self.web_root, on_live=lambda: self.live(room), on_offline=lambda: self.offline(room))
        self.rooms[room_id] = room
        device["room_id"] = room_id
        return room

    async def stop(self, device, send_command=True):
        room = self.rooms.get(device.pop("room_id", None))
        if send_command:
            await self.send(device, {"type": "command", "action": "stop", "request_id": secrets.token_hex(12)})
        if not room:
            return {"status": "stopped"}
        room["status"] = "stopped"
        room["token_hash"] = ""
        room["discord_token_hash"] = ""
        room["watch_url"] = ""
        room["discord_watch_url"] = ""
        broadcast = room["broadcast"]
        connections = tuple(broadcast.viewers) + ((broadcast.publisher,) if broadcast.publisher else ())
        await asyncio.gather(*(connection.close(1000, "Stream ended") for connection in connections), return_exceptions=True)
        await self.state(device, room)
        self.rooms.pop(room["id"], None)
        return self.room_state(room)

    async def start(self, device, chosen, save_settings=False, action="start", request_id=None):
        chosen = settings(chosen)
        if not device.get("socket"):
            raise ApiError(409, "relay_offline", "Open Gameroom and connect this relay first")
        room = self.rooms.get(device.get("room_id"))
        if room is None or room["status"] == "stopped":
            room = self.new_room(device)
        room["status"] = "starting"
        room.pop("error", None)
        device["settings"] = chosen
        if save_settings:
            device["saved_settings"] = chosen
        else:
            device.pop("saved_settings", None)
        self.persist()
        room["request_id"] = request_id or secrets.token_hex(12)
        await self.send(device, {"type": "command", "action": action, "request_id": room["request_id"],
                                 "room_id": room["id"], "settings": chosen, "save_settings": bool(save_settings)})
        await self.state(device, room)
        return self.room_state(room)

    def owner(self, user_id):
        if not isinstance(user_id, str) or not user_id or len(user_id) > 32:
            raise ApiError(400, "invalid_user", "Expected a Discord user ID")
        device = next((device for device in self.devices.values() if device.get("discord_user_id") == user_id), None)
        if not device:
            raise ApiError(404, "relay_not_linked", "Link your relay with /linkrelay first")
        if not device.get("allow_discord", True):
            raise ApiError(403, "discord_disabled", "Discord control is disabled in this relay")
        return device

    async def api(self, request):
        path = request.path
        if path == "/api/devices":
            if request.method != "POST":
                raise ApiError(405, "method_not_allowed", "Use POST")
            body = await self.body(request)
            supplied = body.get("password")
            setup = hmac.compare_digest(digest(self.bearer(request)), digest(self.admin_token))
            setup = setup or (isinstance(supplied, str) and hmac.compare_digest(digest(supplied), digest(self.admin_token)))
            if not setup:
                await self.enrollment_attempts.verify(request.remote, body.get("password"), self.enrollment_hash)
            name = body.get("name", "My PC")
            if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
                raise ApiError(400, "invalid_name", "Name this relay (up to 80 characters)")
            device_id, token = secrets.token_hex(16), secrets.token_urlsafe(32)
            self.devices[device_id] = {"id": device_id, "name": name.strip(), "token_hash": digest(token), "allow_discord": True, "presets": []}
            self.persist()
            return web.json_response({"device_id": device_id, "device_token": token}, status=201, headers={"Cache-Control": "no-store"})
        self.require_role(request, self.bot_token)
        if path.startswith("/api/rooms/"):
            if request.method != "GET":
                raise ApiError(405, "method_not_allowed", "Use GET")
            body = None
        else:
            if request.method != "POST":
                raise ApiError(405, "method_not_allowed", "Use POST")
            body = await self.body(request)
        result = await self.discord_api(request.path_qs, body)
        return web.json_response(result, status=202 if path == "/api/discord/stream" else 200,
                                 headers={"Cache-Control": "no-store"})

    async def discord_api(self, target, body=None):
        """Trusted internal command boundary, shared with the authenticated API.

        The HTTP entry point validates the bot service token. The embedded
        Discord adapter reaches this boundary only after verifying Discord's
        signature and extracting the caller's identity from its interaction.
        Ownership and relay preferences are enforced here for both callers.
        """
        parsed = urlsplit(target)
        path = parsed.path
        if path.startswith("/api/rooms/"):
            if body is not None:
                raise ApiError(405, "method_not_allowed", "Use GET")
            device = self.owner(parse_qs(parsed.query).get("user_id", [None])[0])
            room = self.room(path[len("/api/rooms/"):])
            if room["device_id"] != device["id"]:
                raise ApiError(403, "wrong_owner", "This is another user's stream")
            return self.room_state(room, discord=True)
        if not isinstance(body, dict):
            raise ApiError(400, "invalid_json", "Expected a JSON object")
        if path == "/api/discord/link":
            code, user_id = body.get("code", ""), body.get("user_id")
            if not isinstance(code, str) or not isinstance(user_id, str) or not user_id or len(user_id) > 32:
                raise ApiError(400, "invalid_link", "Expected a linking code and Discord user ID")
            record = self.codes.pop(code.upper().replace("-", ""), None)
            if not record or record["expires"] < time.monotonic():
                raise ApiError(400, "invalid_code", "This linking code is invalid or expired")
            device = self.devices[record["device_id"]]
            if device.get("discord_user_id") not in (None, user_id):
                # Only a new code generated locally can intentionally relink a device.
                device.pop("discord_user_id", None)
            for other in self.devices.values():
                if other.get("discord_user_id") == user_id:
                    other.pop("discord_user_id")
            device["discord_user_id"] = user_id
            self.persist()
            await self.send(device, {"type": "linked", "user_id": user_id})
            return {"ok": True, "device_id": device["id"], "name": device["name"]}
        device = self.owner(body.get("user_id"))
        if path == "/api/discord/stop":
            return await self.stop(device)
        if path != "/api/discord/stream":
            raise ApiError(404, "not_found", "Unknown control endpoint")
        preset = body.get("preset")
        chosen = body.get("settings")
        if preset is not None:
            found = next((item for item in device.get("presets", []) if item["name"] == preset), None)
            if not found:
                raise ApiError(404, "preset_not_found", "This preset does not exist on your relay")
            chosen = found["settings"]
        if chosen is None:
            chosen = device.get("saved_settings")
        if chosen is None and device.get("presets"):
            # /stream can start immediately with any available preset. Prefer
            # the one currently selected in the GUI, otherwise the first saved.
            presets = device["presets"]
            selected = next((item for item in presets if item["settings"] == device.get("settings")), presets[0])
            chosen = selected["settings"]
        if chosen is None:
            raise ApiError(409, "settings_required", "Choose stream settings before starting", settings=device.get("settings"))
        save = body.get("save_settings") if "save_settings" in body else bool(device.get("saved_settings"))
        await self.start(device, chosen, save is True)
        return self.room_state(self.room(device["room_id"]), discord=True)

    async def viewer_password(self, device, password):
        from .viewers import password_digest, password_matches, password_bytes
        encoded = password_bytes(password)
        if not isinstance(password, str) or (password and not encoded) or len(encoded) > 256:
            raise ApiError(400, "invalid_password", "Use a password of 1 to 256 UTF-8 bytes")
        previous = device.get("viewer_password_hash", "")
        if not password and not previous:
            return
        if password and await asyncio.to_thread(password_matches, password, previous):
            return
        hashed = await asyncio.to_thread(password_digest, password) if password else ""
        device["viewer_password_hash"] = hashed
        self.persist()
        room = self.rooms.get(device.get("room_id"))
        if room:
            room["password_hash"] = hashed
            # Existing grants depend on the password hash. Reconnect viewers
            # immediately so a changed password also takes effect on open WSS.
            await asyncio.gather(*(viewer.close(1000, "Stream password changed")
                                   for viewer in tuple(room["broadcast"].viewers)), return_exceptions=True)

    @staticmethod
    async def body(request):
        value = await request.json()
        if not isinstance(value, dict):
            raise ApiError(400, "invalid_json", "Expected a JSON object")
        return value

    async def control(self, device, connection, request):
        # Set before the first await so concurrent duplicate connections cannot win.
        if device.get("socket"):
            await connection.close(1008, "Relay already connected")
            return
        device["socket"] = connection
        device["origin"] = self.public_url or f"https://{request.host}"
        try:
            await self.send(device, {"type": "connected", "device_id": device["id"], "name": device["name"]})
            async for raw in connection:
                request_id = None
                try:
                    if not isinstance(raw, str) or len(raw) > 65536:
                        raise ApiError(400, "invalid_message", "Expected a control message")
                    message = json.loads(raw)
                    if not isinstance(message, dict):
                        raise ApiError(400, "invalid_message", "Expected a control object")
                    request_id = message.get("request_id")
                    kind = message.get("type")
                    if kind == "hello":
                        if message.get("device_id", device["id"]) != device["id"]:
                            raise ApiError(403, "wrong_device", "This token belongs to another relay")
                        device["settings"] = settings(message.get("settings"))
                        if "stream_password" in message:
                            await self.viewer_password(device, message["stream_password"])
                        device["allow_discord"] = message.get("allow_discord", True) is True
                        if message.get("saved") is True:
                            device["saved_settings"] = device["settings"]
                        else:
                            device.pop("saved_settings", None)
                        presets = message.get("presets", [])
                        if not isinstance(presets, list) or len(presets) > 32:
                            raise ApiError(400, "invalid_presets", "Use up to 32 presets")
                        normalized = []
                        for item in presets:
                            if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not 1 <= len(item["name"]) <= 80:
                                raise ApiError(400, "invalid_presets", "Name every preset")
                            normalized.append({"name": item["name"], "settings": settings(item.get("settings"))})
                        device["presets"] = normalized
                        self.persist()
                        current = self.rooms.get(device.get("room_id"))
                        await self.send(device, {"type": "state", "device_id": device["id"],
                                                 **(self.room_state(current) if current else {"status": "connected"})})
                    elif kind == "result":
                        if message.get("ok") is False:
                            room = self.rooms.get(device.get("room_id"))
                            # A cancelled capture may finish after a replacement
                            # has started. Only the current command can fail it.
                            if room and room["status"] != "stopped" and message.get("request_id") == room.get("request_id"):
                                room["status"] = "error"
                                room["error"] = str(message.get("error", "Relay could not start the stream"))[:512]
                                await self.state(device, room)
                    elif kind == "action":
                        action = message.get("action")
                        if action == "link":
                            # Keep only the newest local code for each device.
                            self.codes = {code: value for code, value in self.codes.items() if value["expires"] > time.monotonic() and value["device_id"] != device["id"]}
                            code = secrets.token_hex(4).upper()
                            self.codes[code] = {"device_id": device["id"], "expires": time.monotonic() + 300}
                            await self.send(device, {"type": "link", "code": code, "expires_in": 300})
                            result = {"code": code, "link_code": code, "expires_in": 300}
                        elif action == "stop":
                            result = await self.stop(device)
                        elif action in ("start", "settings"):
                            if "stream_password" in message:
                                await self.viewer_password(device, message["stream_password"])
                            if not device.get("viewer_password_hash"):
                                raise ApiError(409, "stream_password_required", "Set a stream password before starting")
                            chosen = message.get("settings") or device.get("settings")
                            result = await self.start(device, chosen, message.get("save_settings") is True, action, request_id)
                        else:
                            raise ApiError(400, "unknown_action", "Unknown relay action")
                        await self.send(device, {"type": "result", "request_id": request_id, "ok": True, **result})
                    else:
                        raise ApiError(400, "unknown_message", "Unknown control message")
                except (json.JSONDecodeError, ApiError) as error:
                    await self.send(device, {"type": "result", "request_id": request_id, "ok": False,
                                             "error": error.code if isinstance(error, ApiError) else "invalid_json",
                                             "message": str(error)})
        except (ConnectionClosed, ApiError):
            pass
        finally:
            if device.get("socket") is connection:
                device.pop("socket", None)
                await self.stop(device, send_command=False)
