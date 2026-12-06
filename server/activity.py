"""Discord Activity authentication and read-only access to channel streams."""
import asyncio
from collections import OrderedDict, deque
import os
import re
import secrets
import time
from urllib.parse import quote

from aiohttp import ClientError, web

from .control import ApiError, digest


class Activity:
    api_root = "https://discord.com/api/v10"

    def __init__(self, hub, application_id, session):
        self.hub, self.application_id, self.http = hub, application_id, session
        self.client_secret = os.environ.get("DISCORD_CLIENT_SECRET", "")
        self.bot_token = os.environ.get("DISCORD_BOT_TOKEN", "")
        self.sessions, self.bindings = {}, {}
        self.attempts = OrderedDict()
        self.auth_slots = asyncio.Semaphore(4)

    def missing(self):
        return [name for name, value in (("DISCORD_CLIENT_SECRET", self.client_secret),
                                         ("DISCORD_BOT_TOKEN", self.bot_token),
                                         ("DISCORD_GUILD_ID", self.hub.discord_guild_id)) if not value]

    def require_configuration(self):
        missing = self.missing()
        if missing:
            raise ApiError(503, "activity_configuration_required", "Set " + ", ".join(missing) + " for Discord Activities")

    @staticmethod
    def response(value):
        return web.json_response(value, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    def bind(self, room_id, guild_id, channel_id):
        self.hub.require_enrollment_guild(guild_id)
        if not isinstance(channel_id, str) or not re.fullmatch(r"[0-9]{1,32}", channel_id):
            raise ApiError(400, "invalid_channel", "Open the Activity from the stream message")
        room = self.hub.room(room_id)
        if room["status"] != "live":
            raise ApiError(409, "stream_not_live", "The stream is not live")
        self.bindings = {key: value for key, value in self.bindings.items() if value["room_id"] in self.hub.rooms}
        if len(self.bindings) >= 1000 and (guild_id, channel_id) not in self.bindings:
            raise ApiError(409, "activity_limit", "Activity limit reached")
        self.bindings[guild_id, channel_id] = {"room_id": room_id}

    def throttle(self, remote):
        now = time.monotonic()
        attempts = self.attempts.pop(remote, deque())
        self.attempts[remote] = attempts
        while attempts and attempts[0] <= now - 60:
            attempts.popleft()
        if len(attempts) >= 20:
            raise ApiError(429, "activity_rate_limited", "Too many requests. Try again in one minute")
        attempts.append(now)
        while len(self.attempts) > 1024:
            self.attempts.popitem(last=False)

    async def discord(self, method, path, *, token=None, form=None):
        headers = {"Authorization": token} if token else {}
        try:
            async with asyncio.timeout(10):
                async with self.http.request(method, self.api_root + path, headers=headers, data=form) as response:
                    if response.status >= 400:
                        status = 401 if response.status in (400, 401, 403, 404) else 502
                        raise ApiError(status, "discord_activity_rejected", "Discord could not verify this Activity session")
                    return await response.json()
        except ApiError:
            raise
        except (TimeoutError, ValueError, OSError, ClientError) as error:
            raise ApiError(502, "discord_activity_unavailable", "Discord Activity verification is unavailable") from error

    def authenticated(self, request):
        self.sessions = {key: value for key, value in self.sessions.items() if value["expires_at"] > time.time()}
        token = self.hub.bearer(request)
        if not token or len(token) > 128 or not token.isascii():
            raise ApiError(401, "activity_session_required", "Open Gameroom from Discord")
        session = self.sessions.get(digest(token))
        if not session:
            raise ApiError(401, "activity_session_expired", "Activity session expired. Reopen the Activity")
        return session

    def view(self, session):
        location = session.get("location")
        if location is None:
            raise ApiError(403, "activity_not_joined", "Join the Discord Activity first")
        binding = self.bindings.get(location)
        if not binding:
            raise ApiError(404, "activity_stream_missing", "Open Watch in Discord on a live stream message")
        room = self.hub.room(binding["room_id"])
        return {"room_id": room["id"], "token": room["discord_watch_url"].split("#token=", 1)[1],
                "watch_url": room["discord_watch_url"]}

    async def handle(self, request):
        path = request.path
        if path == "/api/discord/activity/config" and request.method == "GET":
            return self.response({"application_id": self.application_id, "missing": self.missing()})
        self.require_configuration()
        if path == "/api/discord/activity/auth" and request.method == "POST":
            self.throttle(request.remote)
            body = await self.hub.body(request)
            code, verifier = body.get("code"), body.get("code_verifier")
            if not isinstance(code, str) or not 1 <= len(code) <= 2048 or not code.isascii():
                raise ApiError(400, "invalid_code", "Invalid Discord authorization code")
            if not isinstance(verifier, str) or not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier):
                raise ApiError(400, "invalid_verifier", "Invalid authorization verifier")
            async with self.auth_slots:
                oauth = await self.discord("POST", "/oauth2/token", form={
                    "client_id": self.application_id, "client_secret": self.client_secret,
                    "grant_type": "authorization_code", "code": code, "code_verifier": verifier})
                access_token = oauth.get("access_token")
                if not isinstance(access_token, str) or not access_token or len(access_token) > 4096:
                    raise ApiError(502, "invalid_discord_response", "Discord returned an invalid authorization response")
                identity = await self.discord("GET", "/oauth2/@me", token=f"Bearer {access_token}")
            if (identity.get("application", {}).get("id") != self.application_id or
                    "identify" not in identity.get("scopes", [])):
                raise ApiError(403, "wrong_application", "Authorization belongs to another application")
            user_id = identity.get("user", {}).get("id")
            if not isinstance(user_id, str) or not re.fullmatch(r"[0-9]{1,32}", user_id):
                raise ApiError(403, "invalid_discord_user", "Discord user verification failed")
            expires = oauth.get("expires_in", 3600)
            if type(expires) is not int or expires <= 0:
                raise ApiError(502, "invalid_discord_response", "Discord returned an invalid authorization response")
            self.sessions = {key: value for key, value in self.sessions.items() if value["expires_at"] > time.time()}
            if len(self.sessions) >= 1024:
                raise ApiError(503, "activity_session_limit", "Activity session limit reached")
            token = secrets.token_urlsafe(32)
            self.sessions[digest(token)] = {"user_id": user_id, "expires_at": time.time() + min(expires, 21600)}
            return self.response({"access_token": access_token, "session_token": token})
        session = self.authenticated(request)
        if path == "/api/discord/activity/join" and request.method == "POST":
            self.throttle(request.remote)
            body = await self.hub.body(request)
            instance_id = body.get("instance_id")
            if not isinstance(instance_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", instance_id):
                raise ApiError(400, "invalid_instance", "Invalid Discord Activity instance")
            async with self.auth_slots:
                instance = await self.discord("GET", f"/applications/{self.application_id}/activity-instances/{quote(instance_id, safe='')}",
                                              token=f"Bot {self.bot_token}")
            if (instance.get("application_id") != self.application_id or instance.get("instance_id") != instance_id
                    or session["user_id"] not in instance.get("users", [])):
                raise ApiError(403, "activity_membership_required", "Join this Activity in Discord")
            location = instance.get("location", {})
            self.hub.require_enrollment_guild(location.get("guild_id"))
            channel = location.get("channel_id")
            if not isinstance(channel, str) or not re.fullmatch(r"[0-9]{1,32}", channel):
                raise ApiError(403, "invalid_activity_location", "Activity channel verification failed")
            session["location"] = (location["guild_id"], channel)
            return self.response(self.view(session))
        if path == "/api/discord/activity/view" and request.method == "GET":
            return self.response(self.view(session))
        raise ApiError(404, "not_found", "Activity endpoint not found")
