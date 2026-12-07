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

from .storage import IdentityStore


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
        self.store = IdentityStore(self.directory)
        self.devices, self.enrollments = self.store.load()
        self.rooms, self.codes = {}, {}
        bootstrap_path = self.directory / "bootstrap.env"
        stored = dict(line.split("=", 1) for line in bootstrap_path.read_text().splitlines() if "=" in line) if bootstrap_path.exists() else {}
        self.admin_token = os.environ.get("ADMIN_TOKEN") or stored.get("ADMIN_TOKEN") or secrets.token_urlsafe(32)
        self.bot_token = os.environ.get("BOT_CONTROL_TOKEN") or stored.get("BOT_CONTROL_TOKEN") or secrets.token_urlsafe(32)
        self.write_private(bootstrap_path, f"ADMIN_TOKEN={self.admin_token}\nBOT_CONTROL_TOKEN={self.bot_token}\n")
        self.public_url = os.environ.get("PUBLIC_URL", "").rstrip("/")
        if self.public_url and (urlsplit(self.public_url).scheme != "https" or urlsplit(self.public_url).path not in ("", "/")):
            raise ValueError("PUBLIC_URL must be an HTTPS origin")
        guild_setting = "DISCORD_GUILD_IDS"
        configured_guilds = os.environ.get(guild_setting, "")
        if configured_guilds:
            guild_ids = configured_guilds.split(",")
        else:
            guild_setting = "DISCORD_GUILD_ID"
            legacy_guild = os.environ.get(guild_setting, "")
            guild_ids = [legacy_guild] if legacy_guild else []
        self.discord_guild_ids = frozenset(guild.strip(" \t") for guild in guild_ids)
        if any(not guild.isascii() or not guild.isdigit() or len(guild) > 32 for guild in self.discord_guild_ids):
            raise ValueError(f"{guild_setting} must contain valid Discord server IDs")

    @staticmethod
    def write_private(path, value):
        temporary = path.with_suffix(path.suffix + ".new")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as output:
            output.write(value)
        os.chmod(temporary, 0o600)
        temporary.replace(path)

    @staticmethod
    def device_records(devices):
        return {key: {field: value for field, value in device.items() if field not in
                      ("socket", "room_id", "origin", "transition", "settings_synced")} for key, device in devices.items()}

    def persist(self):
        self.store.save(devices=self.device_records(self.devices))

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
            if not device.get("revoked") and hmac.compare_digest(hashed, device["token_hash"]):
                return device
        raise ApiError(401, "unauthorized", "A valid relay token is required")

    def revoke_enrollment(self, identifier):
        record = self.enrollments.get(identifier)
        if record is None:
            raise ApiError(404, "enrollment_not_found", "Enrollment not found")
        enrollments = self.enrollments | {identifier: record | {"revoked_at": int(time.time())}}
        self.store.save(enrollments=enrollments)
        self.enrollments = enrollments

    def issue_enrollment(self, name, expires_in=86400, *, discord_user_id=None, discord_guild_id=None,
                         reconnect_device_id=None, name_locked=False):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
            raise ApiError(400, "invalid_name", "Name this presenter (up to 80 characters)")
        if type(expires_in) is not int or not 300 <= expires_in <= 604800:
            raise ApiError(400, "invalid_expiry", "Expiry must be between five minutes and seven days")
        now = int(time.time())
        enrollments = {key: record.copy() for key, record in self.enrollments.items()
                       if record["expires_at"] > now - 7 * 86400}
        if len(enrollments) >= 1000:
            raise ApiError(409, "enrollment_limit", "Enrollment limit reached")
        identifier, token = secrets.token_hex(16), secrets.token_urlsafe(32)
        record = {"id": identifier, "name": name.strip(), "created_at": now,
                  "expires_at": now + expires_in, "token_hash": digest(token)}
        if discord_user_id is not None:
            for invitation in enrollments.values():
                if invitation.get("discord_user_id") == discord_user_id and not invitation.get("used_at"):
                    invitation["revoked_at"] = now
            record.update(discord_user_id=discord_user_id, discord_guild_id=discord_guild_id)
            if name_locked:
                record["name_locked"] = True
            if reconnect_device_id is not None:
                record["reconnect_device_id"] = reconnect_device_id
        enrollments[identifier] = record
        self.store.save(enrollments=enrollments)
        self.enrollments = enrollments
        return {key: value for key, value in record.items() if key != "token_hash"} | {"enrollment_token": token}

    def enroll(self, token):
        if not isinstance(token, str) or not 1 <= len(token) <= 256:
            raise ApiError(401, "invalid_enrollment", "Enrollment token is invalid, expired, or already used")
        try:
            hashed = digest(token)
        except UnicodeEncodeError:
            raise ApiError(401, "invalid_enrollment", "Enrollment token is invalid, expired, or already used")
        record = next((item for item in self.enrollments.values()
                       if hmac.compare_digest(hashed, item["token_hash"])), None)
        if not record or record.get("used_at") or record.get("revoked_at") or record["expires_at"] <= time.time():
            raise ApiError(401, "invalid_enrollment", "Enrollment token is invalid, expired, or already used")
        device_id, device_token = secrets.token_hex(16), secrets.token_urlsafe(32)
        consumed = record | {"used_at": int(time.time()), "device_id": device_id}
        device = {"id": device_id, "name": record["name"], "token_hash": digest(device_token),
                  "allow_discord": True, "presets": []}
        if record.get("name_locked"):
            device["name_locked"] = True
        devices = self.device_records(self.devices)
        user_id = record.get("discord_user_id")
        if user_id:
            device["discord_user_id"] = user_id
            for other in devices.values():
                if other.get("discord_user_id") == user_id:
                    other.pop("discord_user_id")
                    other.pop("name_locked", None)
        devices[device_id] = device
        self.store.save(devices=devices, enrollments=self.enrollments | {record["id"]: consumed})
        self.enrollments[record["id"]] = consumed
        if user_id:
            for other in self.devices.values():
                if other.get("discord_user_id") == user_id:
                    other.pop("discord_user_id")
                    other.pop("name_locked", None)
        self.devices[device_id] = device
        result = {"device_id": device_id, "device_token": device_token}
        if device.get("name_locked"):
            result.update(name=device["name"], name_locked=True)
        return result

    async def revoke_device(self, device_id):
        device = self.devices.get(device_id)
        if not device:
            raise ApiError(404, "device_not_found", "Presenter not found")
        remaining = self.device_records(self.devices)
        del remaining[device_id]
        self.store.save(devices=remaining)
        device["revoked"] = True
        del self.devices[device_id]
        room = self.remove_room(device)
        if room:
            await room["broadcast"].close_connections()
        if device.get("socket"):
            with contextlib.suppress(TimeoutError, ConnectionClosed):
                async with asyncio.timeout(2):
                    await device["socket"].close(1008, "Presenter access revoked")
        self.codes = {key: value for key, value in self.codes.items() if value["device_id"] != device_id}

    def discord_enrollment(self, user_id, guild_id, reconnect_device_id=None, username=None):
        self.require_enrollment_guild(guild_id)
        if not self.public_url:
            raise ApiError(503, "public_url_required", "Set PUBLIC_URL before enabling Discord presenter enrollment")
        if not isinstance(user_id, str) or not user_id.isascii() or not user_id.isdigit() or len(user_id) > 32:
            raise ApiError(400, "invalid_user", "Expected a Discord user ID")
        invitation = self.issue_enrollment(username or f"Discord {user_id}", 600,
                                           discord_user_id=user_id, discord_guild_id=guild_id,
                                           reconnect_device_id=reconnect_device_id, name_locked=bool(username))
        return {"status": "enrollment_required", "enrollment_id": invitation["id"],
                "enrollment_token": invitation["enrollment_token"],
                "expires_at": invitation["expires_at"], "server_url": self.public_url,
                "can_reconnect": reconnect_device_id is not None, "name_locked": bool(username)}

    async def set_discord_name(self, device, username):
        if not username or (device.get("name_locked") and device["name"] == username):
            return
        name = {"name": username, "name_locked": True}
        self.store.save(devices=self.device_records(self.devices | {device["id"]: device | name}))
        device.update(name)
        with contextlib.suppress(ApiError):
            await self.send(device, {"type": "presenter_name", **name})

    def require_enrollment_guild(self, guild_id):
        if not self.discord_guild_ids:
            raise ApiError(403, "discord_enrollment_disabled", "Set DISCORD_GUILD_IDS to enable Discord presenter enrollment")
        if not isinstance(guild_id, str) or guild_id not in self.discord_guild_ids:
            raise ApiError(403, "wrong_guild", "Enroll from an authorized Discord server")

    @staticmethod
    def authenticate_viewer(room, token):
        if token and hmac.compare_digest(digest(token), room["token_hash"]):
            return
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
            async with asyncio.timeout(2):
                await socket.send(json.dumps(value))
        except (ConnectionClosed, TimeoutError):
            raise ApiError(409, "relay_offline", "The relay disconnected")

    async def state(self, device, room):
        with contextlib.suppress(ApiError):
            await self.send(device, {"type": "state", **self.room_state(room)})
            self.viewers_changed(room)

    def viewers_changed(self, room):
        device = self.devices.get(room["device_id"])
        if room["status"] == "stopped" or not device or not device.get("socket") or room.get("viewer_update"):
            return
        room["viewer_update"] = asyncio.create_task(self.send_viewers(device, room))

    async def send_viewers(self, device, room):
        broadcast = room["broadcast"]
        try:
            viewers = broadcast.viewer_names()
            while room["status"] != "stopped":
                await self.send(device, {"type": "viewers", "room_id": room["id"], "viewers": viewers})
                current = broadcast.viewer_names()
                if current == viewers:
                    return
                viewers = current
        except ApiError:
            pass
        finally:
            room.pop("viewer_update", None)

    @staticmethod
    def room_state(room, discord=False):
        result = {"room_id": room["id"], "status": room["status"]}
        if discord:
            result["capture_epoch"] = room["capture_epoch"]
        elif room["status"] == "offline":
            # Existing presenters use "stopped" to put their capture controls
            # back in Ready. The server still owns the room and viewer grants.
            result["status"] = "stopped"
        elif room["status"] == "live":
            result["watch_url"] = room["watch_url"]
        if room.get("error"):
            result["error"] = room["error"]
        return result

    async def live(self, room):
        device = self.devices.get(room["device_id"])
        if room["status"] in ("stopped", "offline") or device is None:
            return
        room["status"] = "live"
        room.pop("error", None)
        await self.state(device, room)

    async def offline(self, room):
        device = self.devices.get(room["device_id"])
        if device and room["status"] not in ("stopped", "offline", "error"):
            room["status"] = "starting"
            await self.state(device, room)

    def new_room(self, device):
        from .app import Broadcast
        room_id, token = secrets.token_urlsafe(18), secrets.token_urlsafe(32)
        room = {"id": room_id, "device_id": device["id"], "status": "starting", "capture_epoch": 0, "token_hash": digest(token),
                "watch_url": f'{device["origin"]}/r/{room_id}#token={token}',
                "discord_invites": {}, "discord_sessions": {},
                "password_hash": device.get("viewer_password_hash", "")}
        room["broadcast"] = Broadcast(web_root=self.web_root, on_live=lambda: self.live(room),
                                      on_offline=lambda: self.offline(room), on_viewers=lambda: self.viewers_changed(room))
        self.rooms[room_id] = room
        device["room_id"] = room_id
        return room

    def remove_room(self, device):
        room = self.rooms.pop(device.pop("room_id", None), None)
        if room is None:
            return None
        room["status"] = "stopped"
        room["token_hash"] = ""
        room["watch_url"] = ""
        room["discord_invites"].clear()
        room["discord_sessions"].clear()
        if room.get("viewer_update"):
            room["viewer_update"].cancel()
        room["broadcast"].ended = True
        return room

    async def ingest(self, room, connection):
        if room["status"] == "offline":
            await connection.close(1000, "Capture stopped")
        else:
            await room["broadcast"].ingest(connection)

    async def stop(self, device, *, discord=False):
        async with device.setdefault("transition", asyncio.Lock()):
            room = self.rooms.get(device.get("room_id"))
            if room is None:
                return {"status": "stopped"}
            if room["status"] != "offline":
                room["status"] = "offline"
                room["capture_epoch"] += 1
                room.pop("request_id", None)
                room.pop("error", None)
                with contextlib.suppress(ApiError):
                    await self.send(device, {"type": "command", "action": "stop", "request_id": secrets.token_hex(12)})
                with contextlib.suppress(ConnectionClosed, TimeoutError):
                    await room["broadcast"].close_publisher()
                if room["status"] != "stopped":
                    await self.state(device, room)
            return self.room_state(room, discord=discord)

    async def start(self, device, chosen, save_settings=False, action="start", request_id=None):
        chosen = settings(chosen)
        async with device.setdefault("transition", asyncio.Lock()):
            return await self.start_room(device, chosen, save_settings, action, request_id)

    async def start_room(self, device, chosen, save_settings, action, request_id):
        if device.get("revoked") or not device.get("socket"):
            raise ApiError(409, "relay_offline", "Open Gameroom and connect this relay first")
        updated = device | {"settings": chosen}
        if save_settings:
            updated["saved_settings"] = chosen
        else:
            updated.pop("saved_settings", None)
        self.store.save(devices=self.device_records(self.devices | {device["id"]: updated}))
        device.update(updated)
        if not save_settings:
            device.pop("saved_settings", None)
        room = self.rooms.get(device.get("room_id"))
        if room is None:
            room = self.new_room(device)
            previous = "offline", None, None
        else:
            previous = room["status"], room.get("request_id"), room.get("error")
        room["status"] = "starting"
        room.pop("error", None)
        room["request_id"] = request_id or secrets.token_hex(12)
        try:
            await self.send(device, {"type": "command", "action": action, "request_id": room["request_id"],
                                     "room_id": room["id"], "settings": chosen, "save_settings": bool(save_settings)})
        except (ApiError, asyncio.CancelledError):
            if room["status"] == "starting":
                room["status"], old_request, old_error = previous
                room.pop("request_id", None)
                if old_request is not None:
                    room["request_id"] = old_request
                if old_error is not None:
                    room["error"] = old_error
            raise
        if room["status"] == "stopped":
            raise ApiError(409, "stream_stopped", "The stream was stopped")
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
            # The password alias only transports dynamically issued tokens for
            # existing presenters. No server-wide password or admin fallback.
            result = self.enroll(body.get("enrollment_token", body.get("password")))
            return web.json_response(result, status=201, headers={"Cache-Control": "no-store"})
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
        if path == "/api/discord/room-status":
            room_id = body.get("room_id")
            if not isinstance(room_id, str):
                raise ApiError(400, "invalid_room", "Expected a room ID")
            return {"status": self.room(room_id)["status"]}
        if path == "/api/discord/watch":
            from .viewers import ViewerAccess, viewer_name

            room_id, user_id, guild_id, channel_id = (body.get(key) for key in ("room_id", "user_id", "guild_id", "channel_id"))
            if not isinstance(room_id, str) or not all(isinstance(value, str) and value.isascii()
                    and value.isdecimal() and len(value) <= 32 for value in (user_id, guild_id, channel_id)):
                raise ApiError(400, "invalid_viewer", "Open the watch button in Discord")
            room = self.room(room_id)
            device = self.devices.get(room["device_id"])
            if not device or not device.get("allow_discord", True):
                raise ApiError(403, "discord_disabled", "Discord viewing is unavailable")
            if room["status"] != "live":
                raise ApiError(409, "stream_not_live", "The stream is not live")
            if body.get("capture_epoch", room["capture_epoch"]) != room["capture_epoch"]:
                raise ApiError(409, "watch_announcement_expired", "Open the current Watch stream button")
            if room["broadcast"].has_discord_viewer(user_id):
                return {"status": "already_watching"}
            code = ViewerAccess.discord_invite(room, {"name": viewer_name(body.get("nickname")),
                                                       "user_id": user_id, "guild_id": guild_id,
                                                       "channel_id": channel_id})
            return {"watch_url": room["watch_url"].split("#", 1)[0] + f"#invite={code}"}
        if path == "/api/discord/enrollment-status":
            user_id, guild_id = body.get("user_id"), body.get("guild_id")
            self.require_enrollment_guild(guild_id)
            if "enrollment_id" not in body:
                device = next((item for item in self.devices.values() if item.get("discord_user_id") == user_id), None)
                return {"connected": bool(device and device.get("settings_synced"))}
            identifier = body["enrollment_id"]
            invitation = self.enrollments.get(identifier) if isinstance(identifier, str) else None
            if (not invitation or invitation.get("discord_user_id") != user_id
                    or invitation.get("discord_guild_id") != guild_id or invitation.get("revoked_at")):
                raise ApiError(404, "enrollment_not_found", "Enrollment not found")
            device = self.devices.get(invitation.get("device_id") or invitation.get("reconnect_device_id"))
            if not device or device.get("discord_user_id") != user_id or not device.get("settings_synced"):
                return {"connected": False}
            room = self.rooms.get(device.get("room_id"))
            if room and room["status"] == "live":
                if not device.get("allow_discord", True):
                    raise ApiError(403, "discord_disabled", "Discord control is disabled in this relay")
                if not invitation.get("used_at"):
                    self.revoke_enrollment(identifier)
                return {"connected": True, **self.room_state(room, discord=True)}
            if room:
                return {"connected": True, "room_id": room["id"]}
            return {"connected": True}
        if path == "/api/discord/link":
            code, user_id = body.get("code", ""), body.get("user_id")
            if not isinstance(code, str) or not isinstance(user_id, str) or not user_id or len(user_id) > 32:
                raise ApiError(400, "invalid_link", "Expected a linking code and Discord user ID")
            record = self.codes.pop(code.upper().replace("-", ""), None)
            if not record or record["expires"] < time.monotonic():
                raise ApiError(400, "invalid_code", "This linking code is invalid or expired")
            device = self.devices.get(record["device_id"])
            if not device:
                raise ApiError(400, "invalid_code", "This linking code is invalid or expired")
            if device.get("discord_user_id") not in (None, user_id):
                # Only a new code generated locally can intentionally relink a device.
                device.pop("discord_user_id", None)
                device.pop("name_locked", None)
            for other in self.devices.values():
                if other is not device and other.get("discord_user_id") == user_id:
                    other.pop("discord_user_id")
                    other.pop("name_locked", None)
            device["discord_user_id"] = user_id
            self.persist()
            await self.send(device, {"type": "linked", "user_id": user_id})
            return {"ok": True, "device_id": device["id"], "name": device["name"]}
        username = None
        if path == "/api/discord/stream":
            from .viewers import viewer_name

            supplied = body.get("username")
            if isinstance(supplied, str) and supplied.strip():
                username = viewer_name(supplied)
            if not any(item.get("discord_user_id") == body.get("user_id") for item in self.devices.values()):
                return self.discord_enrollment(body.get("user_id"), body.get("guild_id"), username=username)
        device = self.owner(body.get("user_id"))
        if path == "/api/discord/stop":
            return await self.stop(device, discord=True)
        if path != "/api/discord/stream":
            raise ApiError(404, "not_found", "Unknown control endpoint")
        if not device.get("settings_synced"):
            guild_id = body.get("guild_id")
            if isinstance(guild_id, str) and guild_id in self.discord_guild_ids and self.public_url:
                invite = self.discord_enrollment(body["user_id"], guild_id, reconnect_device_id=device["id"], username=username)
                await self.set_discord_name(device, username)
                return invite
            raise ApiError(409, "relay_offline", "Connect your saved presenter in Gameroom")
        await self.set_discord_name(device, username)
        pending = next((record for record in self.enrollments.values()
                        if record.get("discord_user_id") == body["user_id"]
                        and not record.get("used_at") and not record.get("revoked_at")), None)
        if pending:
            self.revoke_enrollment(pending["id"])
        await self.start(device, device["settings"], bool(device.get("saved_settings")))
        return self.room_state(self.room(device.get("room_id")), discord=True)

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
        if device.get("revoked") or self.devices.get(device["id"]) is not device:
            await connection.close(1008, "Presenter access revoked")
            return
        if device.get("socket"):
            await connection.close(1008, "Relay already connected")
            return
        device["socket"] = connection
        device["origin"] = self.public_url or f"https://{request.host}"
        try:
            await self.send(device, {"type": "connected", "device_id": device["id"], "name": device["name"],
                                     "name_locked": bool(device.get("name_locked"))})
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
                        current_settings = settings(message.get("settings"))
                        presets = message.get("presets", [])
                        if not isinstance(presets, list) or len(presets) > 32:
                            raise ApiError(400, "invalid_presets", "Use up to 32 presets")
                        normalized = []
                        for item in presets:
                            if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not 1 <= len(item["name"]) <= 80:
                                raise ApiError(400, "invalid_presets", "Name every preset")
                            normalized.append({"name": item["name"], "settings": settings(item.get("settings"))})
                        if "stream_password" in message:
                            await self.viewer_password(device, message["stream_password"])
                        device["settings"] = current_settings
                        device["allow_discord"] = message.get("allow_discord", True) is True
                        if message.get("saved") is True:
                            device["saved_settings"] = current_settings
                        else:
                            device.pop("saved_settings", None)
                        device["presets"] = normalized
                        self.persist()
                        device["settings_synced"] = True
                        current = self.rooms.get(device.get("room_id"))
                        await self.send(device, {"type": "state", "device_id": device["id"],
                                                 **(self.room_state(current) if current else {"status": "connected"})})
                        if current:
                            self.viewers_changed(current)
                    elif kind == "result":
                        if message.get("ok") is False:
                            room = self.rooms.get(device.get("room_id"))
                            # A cancelled capture may finish after a replacement
                            # has started. Only the current command can fail it.
                            if room and room.get("request_id") and message.get("request_id") == room["request_id"]:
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
                device.pop("settings_synced", None)
                room = self.remove_room(device)
                if room:
                    await room["broadcast"].close_connections()
