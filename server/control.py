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
from urllib.parse import urlsplit

from aiohttp import web
from websockets.exceptions import ConnectionClosed

from .storage import IdentityStore


class ApiError(Exception):
    def __init__(self, status, code, message, **extra):
        self.status, self.code, self.message, self.extra = status, code, message, extra
        super().__init__(message)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def discord_id(value):
    return isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 20


class ControlHub:
    def __init__(self, directory, web_root):
        from .presenter_auth import PresenterAuth

        self.directory, self.web_root = Path(directory), web_root
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.store = IdentityStore(self.directory)
        self.devices, self.enrollments = self.store.load()
        migrated = self.device_records(self.devices)
        if migrated != self.devices:
            self.devices = migrated
            self.persist()
        self.rooms = {}
        self.presenter_auth = PresenterAuth(self)
        self.discord_bot = None
        bootstrap_path = self.directory / "bootstrap.env"
        stored = dict(line.split("=", 1) for line in bootstrap_path.read_text().splitlines() if "=" in line) if bootstrap_path.exists() else {}
        self.admin_token = os.environ.get("ADMIN_TOKEN") or stored.get("ADMIN_TOKEN") or secrets.token_urlsafe(32)
        self.bot_token = os.environ.get("BOT_CONTROL_TOKEN") or stored.get("BOT_CONTROL_TOKEN") or secrets.token_urlsafe(32)
        self.write_private(bootstrap_path, f"ADMIN_TOKEN={self.admin_token}\nBOT_CONTROL_TOKEN={self.bot_token}\n")
        self.public_url = os.environ.get("PUBLIC_URL", "").rstrip("/")
        origin = urlsplit(self.public_url)
        if self.public_url and (
            origin.scheme != "https" or not origin.hostname or origin.path
            or origin.username is not None or origin.query or origin.fragment
        ):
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
        if not all(map(discord_id, self.discord_guild_ids)):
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
                      ("socket", "room_id", "origin", "transition", "settings", "saved_settings",
                       "presets", "allow_discord", "token_hash", "discord_pairing_required")}
                for key, device in devices.items()}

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
        authorization = request.headers.get("Authorization", "")
        if authorization.startswith("GameroomGrantV1 "):
            return self.presenter_auth.consume(authorization.removeprefix("GameroomGrantV1 "),
                                               request.method, request.raw_path, self.presenter_origin(request))
        raise ApiError(401, "pairing_required", "Pair this presenter again")

    def presenter_origin(self, request):
        if self.public_url:
            return self.public_url
        if not request.secure:
            raise ApiError(503, "public_url_required", "Set PUBLIC_URL for presenter certificates")
        try:
            return str(request.url.origin())
        except ValueError:
            raise ApiError(400, "invalid_origin", "Use the presenter server's HTTPS URL") from None

    def revoke_enrollment(self, identifier):
        record = self.enrollments.get(identifier)
        if record is None:
            raise ApiError(404, "enrollment_not_found", "Enrollment not found")
        enrollments = self.enrollments | {identifier: record | {"revoked_at": int(time.time())}}
        self.store.save(enrollments=enrollments)
        self.enrollments = enrollments

    def issue_enrollment(self, name, expires_in=86400, *, discord_user_id=None, discord_guild_id=None,
                         discord_channel_id=None, name_locked=False, replace_devices=()):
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
            if discord_id(discord_channel_id):
                record["announcement_origin"] = {"guild_id": discord_guild_id, "channel_id": discord_channel_id}
        enrollments[identifier] = record
        replaced = [item for item in replace_devices if item["id"] in self.devices]
        devices = None
        if replaced:
            devices = self.device_records(self.devices)
            for item in replaced:
                del devices[item["id"]]
        self.store.save(devices=devices, enrollments=enrollments)
        self.enrollments = enrollments
        for item in replaced:
            item["revoked"] = True
            del self.devices[item["id"]]
        return {key: value for key, value in record.items() if key != "token_hash"} | {"enrollment_token": token}

    def enroll(self, token, csr_pem=None, validity=None, *, origin=None, name=None):
        if not isinstance(token, str) or not 1 <= len(token) <= 256:
            raise ApiError(401, "invalid_enrollment", "Enrollment token is invalid, expired, or already used")
        if name is not None and (not isinstance(name, str) or not 1 <= len(name.strip()) <= 80):
            raise ApiError(400, "invalid_name", "Name this presenter (up to 80 characters)")
        try:
            hashed = digest(token)
        except UnicodeEncodeError:
            raise ApiError(401, "invalid_enrollment", "Enrollment token is invalid, expired, or already used")
        record = next((item for item in self.enrollments.values()
                       if hmac.compare_digest(hashed, item["token_hash"])), None)
        if not record or record.get("used_at") or record.get("revoked_at") or record["expires_at"] <= time.time():
            raise ApiError(401, "invalid_enrollment", "Enrollment token is invalid, expired, or already used")
        origin = origin or self.public_url
        if not origin:
            raise ApiError(503, "public_url_required", "Use HTTPS or set PUBLIC_URL")
        device_id = secrets.token_hex(16)
        consumed = record | {"used_at": int(time.time()), "device_id": device_id}
        devices = self.device_records(self.devices)
        user_id = record.get("discord_user_id")
        if user_id and (not isinstance(name, str) or not 1 <= len(name.strip()) <= 80):
            raise ApiError(400, "invalid_name", "Name this presenter (up to 80 characters)")
        certificate, issuer_pem = self.presenter_auth.issue(device_id, csr_pem, validity)
        device_name = name.strip() if user_id else record["name"]
        name_locked = False
        device = {"id": device_id, "name": device_name, "credential_origin": origin,
                  "name_locked": name_locked, **certificate}
        if user_id:
            device["discord_user_id"] = user_id
            if "announcement_origin" in record:
                device["announcement_origin"] = record["announcement_origin"]
        devices[device_id] = device
        self.store.save(devices=devices, enrollments=self.enrollments | {record["id"]: consumed})
        self.enrollments[record["id"]] = consumed
        self.devices[device_id] = device
        return {"device_id": device_id, "certificate_pem": certificate["certificate_pem"],
                "issuer_certificate_pem": issuer_pem,
                "expires_at": certificate["expires_at"], "name": device["name"], "name_locked": device["name_locked"]}

    async def revoke_device(self, device_id):
        device = self.devices.get(device_id)
        if not device:
            raise ApiError(404, "device_not_found", "Presenter not found")
        remaining = self.device_records(self.devices)
        del remaining[device_id]
        self.store.save(devices=remaining)
        device["revoked"] = True
        del self.devices[device_id]
        await self.disconnect_device(device, "credential_revoked")

    async def disconnect_device(self, device, reason):
        room = self.remove_room(device)
        if room:
            await room["broadcast"].close_connections()
        if device.get("socket"):
            with contextlib.suppress(TimeoutError, ConnectionClosed):
                async with asyncio.timeout(2):
                    await device["socket"].close(1008, reason)

    async def discord_pairing(self, user_id, guild_id, channel_id, username, replace_device_id, add=False):
        from .viewers import viewer_name

        self.require_enrollment_guild(guild_id)
        if not self.public_url:
            raise ApiError(503, "public_url_required", "Set PUBLIC_URL before enabling Discord presenter enrollment")
        if not discord_id(user_id):
            raise ApiError(400, "invalid_user", "Expected a Discord user ID")
        username = viewer_name(username) if isinstance(username, str) and username.strip() else f"Discord {user_id}"
        now = time.time()
        user_devices = [record for record in self.devices.values() if record.get("discord_user_id") == user_id]
        active_devices = [
            record for record in user_devices
            if record.get("expires_at", 0) > now and not record.get("name_locked")
        ]
        replaced = []
        if replace_device_id is not None:
            device = next((record for record in user_devices if record["id"] == replace_device_id), None)
            if not device:
                raise ApiError(409, "pairing_changed", "Run /gameroom to view the current pairing")
            replaced = [device]
        elif not add and active_devices:
            return {
                "status": "paired",
                "devices": [
                    {
                        "device_id": record["id"],
                        "name": record["name"],
                        "expires_at": record["expires_at"],
                        "connected": bool(record.get("socket")),
                    }
                    for record in active_devices
                ],
            }
        elif add and len(active_devices) >= 4:
            raise ApiError(409, "device_limit", "Maximum of 4 paired computers reached")
        elif not active_devices:
            replaced = user_devices
        invitation = self.issue_enrollment(username, 600,
                                           discord_user_id=user_id, discord_guild_id=guild_id,
                                           discord_channel_id=channel_id, name_locked=True, replace_devices=replaced)
        for record in replaced:
            await self.disconnect_device(record, "credential_revoked")
        return {"status": "enrollment_required", "enrollment_id": invitation["id"],
                "enrollment_token": invitation["enrollment_token"],
                "expires_at": invitation["expires_at"], "server_url": self.public_url}

    async def discord_unpair(self, user_id, guild_id, device_id):
        self.require_enrollment_guild(guild_id)
        if not discord_id(user_id):
            raise ApiError(400, "invalid_user", "Expected a Discord user ID")
        if not isinstance(device_id, str) or not device_id:
            raise ApiError(400, "invalid_device", "Expected a device ID")
        device = self.devices.get(device_id)
        if not device or device.get("discord_user_id") != user_id:
            raise ApiError(409, "pairing_changed", "Run /gameroom to view the current pairing")
        await self.revoke_device(device_id)
        return {"status": "removed"}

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
    def room_state(room):
        result = {"room_id": room["id"], "status": room["status"]}
        if room["status"] == "offline":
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
        if self.discord_bot and device.get("discord_user_id") and "announcement_end" not in room:
            end = room["announcement_end"] = asyncio.Event()
            self.discord_bot.track_announcement(self.announce(room, device, end))
        await self.state(device, room)

    @staticmethod
    def end_announcement(room):
        end = room.pop("announcement_end", None)
        if end:
            end.set()
        room.pop("announcement_destination", None)

    async def announce(self, room, device, end):
        bot = self.discord_bot
        if end.is_set():
            return
        preferred = device.get("announcement_destination", device.get("announcement_origin"))
        if not preferred:
            return
        epoch = room["capture_epoch"]
        try:
            guilds = await bot.eligible_channels(device["discord_user_id"], self.discord_guild_ids,
                                                 preferred["guild_id"])
            if not self.has_destination(guilds, preferred):
                raise ApiError(403, "invalid_destination", "Announcement channel unavailable")
            if end.is_set():
                return
            room["announcement_destination"] = preferred
            await bot.announce(room["id"], epoch, preferred, end)
        except (RuntimeError, ApiError):
            if not end.is_set():
                room.pop("announcement_destination", None)
                with contextlib.suppress(ApiError):
                    await self.send(device, {"type": "announcement", "room_id": room["id"], "status": "unavailable"})

    @staticmethod
    def has_destination(guilds, destination):
        return any(guild["id"] == destination["guild_id"] and
                   any(channel["id"] == destination["channel_id"] for channel in guild["channels"])
                   for guild in guilds)

    async def announcement_channels(self, device, destination=None):
        if not device.get("discord_user_id") or not self.discord_bot:
            return []
        try:
            return await self.discord_bot.eligible_channels(device["discord_user_id"], self.discord_guild_ids,
                                                            destination)
        except RuntimeError:
            raise ApiError(503, "discord_unavailable", "Announcement channels unavailable") from None

    async def announcement_action(self, device, action, message):
        if action == "list_announcement_channels":
            guilds = await self.announcement_channels(device)
            saved = device.get("announcement_destination", device.get("announcement_origin"))
            selected = saved if saved and self.has_destination(guilds, saved) else None
            return {"guilds": guilds, "destination": selected}
        if "destination" not in message:
            raise ApiError(400, "invalid_destination", "Choose an announcement channel or None")
        requested = message["destination"]
        destination = None
        if requested is not None:
            if not isinstance(requested, dict) or not all(discord_id(requested.get(key))
                                                           for key in ("guild_id", "channel_id")):
                raise ApiError(400, "invalid_destination", "Choose an announcement channel or None")
            destination = {key: requested[key] for key in ("guild_id", "channel_id")}
            guilds = await self.announcement_channels(device, destination["guild_id"])
            if not self.has_destination(guilds, destination):
                raise ApiError(403, "invalid_destination", "Announcement channel unavailable")
        if self.devices.get(device["id"]) is not device or device.get("revoked"):
            raise ApiError(401, "credential_revoked", "Pair this presenter again")
        updated = device | {"announcement_destination": destination}
        self.store.save(devices=self.device_records(self.devices | {device["id"]: updated}))
        device.update(updated)
        return {"destination": destination}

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
        self.end_announcement(room)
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

    async def stop(self, device, request_id=None):
        async with device.setdefault("transition", asyncio.Lock()):
            room = self.rooms.get(device.get("room_id"))
            if room is None:
                return {"status": "stopped"}
            if room["status"] != "offline":
                room["status"] = "offline"
                room["capture_epoch"] += 1
                self.end_announcement(room)
                room.pop("request_id", None)
                room.pop("error", None)
                with contextlib.suppress(ApiError):
                    await self.send(device, {"type": "command", "action": "stop",
                                             "request_id": request_id or secrets.token_hex(12)})
                with contextlib.suppress(ConnectionClosed, TimeoutError):
                    await room["broadcast"].close_publisher()
                if room["status"] != "stopped":
                    await self.state(device, room)
            return self.room_state(room)

    async def start(self, device, action, request_id):
        async with device.setdefault("transition", asyncio.Lock()):
            return await self.start_room(device, action, request_id)

    async def start_room(self, device, action, request_id):
        if device.get("revoked") or not device.get("socket"):
            raise ApiError(409, "relay_offline", "Open Gameroom and connect this relay first")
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
            command = {"type": "command", "action": action, "request_id": room["request_id"], "room_id": room["id"]}
            await self.send(device, command)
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

    async def api(self, request):
        path = request.path
        if path == "/api/presenter/enrollment-policy" and request.method == "GET":
            return web.json_response(self.presenter_auth.enrollment_policy(), headers={"Cache-Control": "no-store"})
        if request.method != "POST":
            raise ApiError(405, "method_not_allowed", "Use POST")
        if path in ("/api/devices", "/api/presenter/auth/challenge", "/api/presenter/auth/prove"):
            body = await self.body(request)
        if path == "/api/devices":
            # The password alias only transports dynamically issued tokens for
            # existing presenters. No server-wide password or admin fallback.
            result = self.enroll(body.get("enrollment_token", body.get("password")),
                                 body.get("csr_pem"), body.get("validity"),
                                 origin=self.presenter_origin(request), name=body.get("name"))
            return web.json_response(result, status=201, headers={"Cache-Control": "no-store"})
        if path == "/api/presenter/auth/challenge":
            result = self.presenter_auth.challenge(body, self.presenter_origin(request))
            return web.json_response(result, headers={"Cache-Control": "no-store"})
        if path == "/api/presenter/auth/prove":
            result = self.presenter_auth.prove(body, self.presenter_origin(request))
            return web.json_response(result, headers={"Cache-Control": "no-store"})
        self.require_role(request, self.bot_token)
        result = await self.discord_api(path, await self.body(request))
        return web.json_response(result, headers={"Cache-Control": "no-store"})

    async def discord_api(self, path, body=None):
        """Trusted internal command boundary, shared with the authenticated API.

        The HTTP entry point validates the bot service token. The embedded
        Discord adapter reaches this boundary only after verifying Discord's
        signature and extracting the caller's identity from its interaction.
        Ownership and announcement context are enforced here for both callers.
        """
        if not isinstance(body, dict):
            raise ApiError(400, "invalid_json", "Expected a JSON object")
        if path == "/api/discord/pairing":
            return await self.discord_pairing(body.get("user_id"), body.get("guild_id"), body.get("channel_id"),
                                              body.get("username"), body.get("replace_device_id"),
                                              bool(body.get("add")))
        if path == "/api/discord/unpair":
            return await self.discord_unpair(body.get("user_id"), body.get("guild_id"), body.get("device_id"))
        if path == "/api/discord/enrollment-status":
            guild_id = body.get("guild_id")
            self.require_enrollment_guild(guild_id)
            identifier = body.get("enrollment_id")
            enrollment = self.enrollments.get(identifier) if isinstance(identifier, str) else None
            if (not enrollment or enrollment.get("discord_guild_id") != guild_id
                    or not discord_id(body.get("user_id")) or enrollment.get("discord_user_id") != body["user_id"]):
                raise ApiError(404, "enrollment_not_found", "Pairing token unavailable")
            if enrollment.get("used_at"):
                return {"status": "paired"}
            if enrollment["expires_at"] <= time.time():
                return {"status": "expired"}
            return {"status": "invalidated" if enrollment.get("revoked_at") else "pending"}
        if path == "/api/discord/room-status":
            room_id = body.get("room_id")
            if not isinstance(room_id, str):
                raise ApiError(400, "invalid_room", "Expected a room ID")
            room = self.room(room_id)
            result = {"status": room["status"]}
            invite_ids = body.get("invite_ids")
            if isinstance(invite_ids, list):
                now = time.monotonic()
                pending = {
                    invite["id"]
                    for invite in room["discord_invites"].values()
                    if invite["expires"] > now
                }
                result["pending_invites"] = [item for item in invite_ids if isinstance(item, str) and item in pending]
            return result
        if path == "/api/discord/watch":
            from .viewers import ViewerAccess, viewer_name

            room_id, user_id, guild_id, channel_id = (body.get(key) for key in ("room_id", "user_id", "guild_id", "channel_id"))
            if not isinstance(room_id, str) or not all(map(discord_id, (user_id, guild_id, channel_id))):
                raise ApiError(400, "invalid_viewer", "Open the watch button in Discord")
            room = self.room(room_id)
            if room.get("announcement_destination") != {"guild_id": guild_id, "channel_id": channel_id}:
                raise ApiError(403, "discord_disabled", "Discord viewing is unavailable")
            if room["status"] != "live":
                raise ApiError(409, "stream_not_live", "The stream is not live")
            if body.get("capture_epoch") != room["capture_epoch"]:
                raise ApiError(409, "watch_announcement_expired", "Open the current Watch stream button")
            if room["broadcast"].has_discord_viewer(user_id):
                return {"status": "already_watching"}
            code = ViewerAccess.discord_invite(room, {"name": viewer_name(body.get("nickname")),
                                                       "user_id": user_id, "guild_id": guild_id,
                                                       "channel_id": channel_id})
            invite_id = room["discord_invites"][digest(code)]["id"]
            return {"watch_url": room["watch_url"].split("#", 1)[0] + f"#invite={code}",
                    "invite_id": invite_id}
        raise ApiError(404, "not_found", "Unknown control endpoint")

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
            await connection.close(1008, "credential_revoked")
            return
        if device.get("socket"):
            await connection.close(1008, "Relay already connected")
            return
        if device["expires_at"] <= time.time():
            await connection.close(1008, "credential_expired")
            return
        loop = asyncio.get_running_loop()
        expiry_timer = loop.call_later(device["expires_at"] - time.time(),
                                      lambda: asyncio.create_task(self.disconnect_device(device, "credential_expired")))
        device["socket"] = connection
        device["origin"] = self.presenter_origin(request)
        ready = False
        try:
            await self.send(device, {"type": "connected", "device_id": device["id"], "name": device["name"],
                                     "protocol_version": 2,
                                     "discord_enabled": self.discord_bot is not None,
                                     "name_locked": bool(device.get("name_locked"))})
            async for raw in connection:
                request_id = None
                try:
                    self.presenter_auth.check(device)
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
                        if type(message.get("protocol_version")) is not int or message["protocol_version"] != 2:
                            raise ApiError(400, "unsupported_protocol", "Use presenter control version 2")
                        if "stream_password" in message:
                            await self.viewer_password(device, message["stream_password"])
                        if "name" in message and not device.get("name_locked"):
                            raw_name = message.get("name")
                            if not isinstance(raw_name, str) or not 1 <= len(raw_name.strip()) <= 80:
                                raise ApiError(400, "invalid_name", "Name this presenter (up to 80 characters)")
                            new_name = raw_name.strip()
                            if device["name"] != new_name:
                                device["name"] = new_name
                                self.persist()
                        ready = True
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
                                self.end_announcement(room)
                                await self.state(device, room)
                    elif kind == "action":
                        action = message.get("action")
                        if not ready:
                            raise ApiError(400, "unsupported_protocol", "Use presenter control version 2")
                        if action in ("list_announcement_channels", "set_announcement_channel"):
                            result = await self.announcement_action(device, action, message)
                        elif action == "stop":
                            result = await self.stop(device, request_id)
                        elif action in ("start", "settings"):
                            if "stream_password" in message:
                                await self.viewer_password(device, message["stream_password"])
                            if not device.get("viewer_password_hash"):
                                raise ApiError(409, "stream_password_required", "Set a stream password before starting")
                            result = await self.start(device, action, request_id)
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
            expiry_timer.cancel()
            if device.get("socket") is connection:
                device.pop("socket", None)
                room = self.remove_room(device)
                if room:
                    await room["broadcast"].close_connections()
