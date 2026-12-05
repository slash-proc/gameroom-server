"""Administrator sessions and one-use presenter enrollment invitations."""
import hmac
import secrets
import time

from aiohttp import web

from .control import ApiError, digest
from .viewers import PasswordAttempts, password_bytes, password_digest


class Admin:
    cookie = "gameroom_admin"
    lifetime = 3600

    def __init__(self, hub):
        self.hub = hub
        self.sessions = {}
        self.attempts = PasswordAttempts()
        self.token_hash = password_digest(digest(hub.admin_token))

    @staticmethod
    def response(value, status=200):
        return web.json_response(value, status=status, headers={"Cache-Control": "no-store"})

    def authenticated(self, request):
        self.sessions = {key: expiry for key, expiry in self.sessions.items() if expiry > time.time()}
        bearer = self.hub.bearer(request)
        if bearer and hmac.compare_digest(password_bytes(bearer), self.hub.admin_token.encode()):
            return True
        cookie = request.cookies.get(self.cookie, "")
        return cookie.isascii() and len(cookie) <= 128 and digest(cookie) in self.sessions

    def check_origin(self, request):
        origin = request.headers.get("Origin")
        allowed = {self.hub.public_url, f"{request.scheme}://{request.host}"}
        if (origin and origin not in allowed) or request.headers.get("Sec-Fetch-Site") == "cross-site":
            raise ApiError(403, "wrong_origin", "Use this server's admin page")
        if request.headers.get("X-Gameroom-Admin") != "1":
            raise ApiError(403, "admin_request_required", "Use this server's admin page")

    async def handle(self, request):
        path = request.path
        if request.method not in ("GET", "HEAD"):
            self.check_origin(request)
        if path == "/api/admin/session":
            if request.method == "GET":
                return self.response({"authenticated": self.authenticated(request)})
            if request.method == "POST":
                if request.content_type != "application/json":
                    raise ApiError(415, "json_required", "Use application/json")
                body = await self.hub.body(request)
                token = body.get("token")
                encoded = password_bytes(token)
                if not encoded or len(encoded) > 4096:
                    encoded = b""
                # Hash first so custom admin token lengths do not change the
                # bounded password-verification input size.
                import hashlib
                await self.attempts.verify(request.remote, hashlib.sha256(encoded).hexdigest(), self.token_hash)
                previous = request.cookies.get(self.cookie, "")
                if previous.isascii():
                    self.sessions.pop(digest(previous), None)
                self.authenticated(request)  # Prune expired sessions.
                while len(self.sessions) >= 64:
                    self.sessions.pop(next(iter(self.sessions)))
                session = secrets.token_urlsafe(32)
                self.sessions[digest(session)] = time.time() + self.lifetime
                response = self.response({"authenticated": True})
                response.set_cookie(self.cookie, session, max_age=self.lifetime, path="/api/admin",
                                    secure=True, httponly=True, samesite="Strict")
                return response
            if request.method == "DELETE":
                cookie = request.cookies.get(self.cookie, "")
                if cookie.isascii():
                    self.sessions.pop(digest(cookie), None)
                response = self.response({"authenticated": False})
                response.del_cookie(self.cookie, path="/api/admin", secure=True, httponly=True, samesite="Strict")
                return response
            raise ApiError(405, "method_not_allowed", "Use GET, POST, or DELETE")
        if not self.authenticated(request):
            raise ApiError(401, "admin_required", "Sign in with the admin token")
        if path == "/api/admin/enrollments":
            if request.method == "GET":
                now = time.time()
                records = []
                for record in reversed(list(self.hub.enrollments.values())):
                    status = ("Used" if record.get("used_at") else "Revoked" if record.get("revoked_at")
                              else "Expired" if record["expires_at"] <= now else "Pending")
                    records.append({key: value for key, value in record.items() if key != "token_hash"} | {"status": status})
                return self.response({"enrollments": records})
            if request.method == "POST":
                body = await self.hub.body(request)
                return self.response(self.hub.issue_enrollment(body.get("name"), body.get("expires_in", 86400)), 201)
        if path.startswith("/api/admin/enrollments/") and request.method == "DELETE":
            record = self.hub.enrollments.get(path.removeprefix("/api/admin/enrollments/"))
            if not record:
                raise ApiError(404, "enrollment_not_found", "Enrollment not found")
            record["revoked_at"] = int(time.time())
            self.hub.persist_enrollments()
            return self.response({"ok": True})
        if path == "/api/admin/devices" and request.method == "GET":
            return self.response({"devices": [{"id": device["id"], "name": device["name"],
                                              "connected": bool(device.get("socket")),
                                              "discord_user_id": device.get("discord_user_id")}
                                             for device in self.hub.devices.values()]})
        if path.startswith("/api/admin/devices/") and request.method == "DELETE":
            await self.hub.revoke_device(path.removeprefix("/api/admin/devices/"))
            return self.response({"ok": True})
        raise ApiError(404, "not_found", "Unknown admin endpoint")
