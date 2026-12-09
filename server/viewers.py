"""Password verification and room-scoped browser grants."""
import asyncio
import base64
from collections import OrderedDict, deque
import hashlib
import hmac
import secrets
import time
import unicodedata

from .control import ApiError, digest


def password_bytes(password):
    try:
        return password.encode() if isinstance(password, str) else b""
    except UnicodeEncodeError:
        return b""


def password_digest(password, salt=None):
    value = password_bytes(password)
    if not 1 <= len(value) <= 256:
        raise ApiError(400, "invalid_password", "Use a password of 1 to 256 UTF-8 bytes")
    salt = salt or secrets.token_bytes(16)
    value = hashlib.scrypt(value, salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"{salt.hex()}:{value.hex()}"


def password_matches(password, stored):
    if not stored or not 1 <= len(password_bytes(password)) <= 256:
        return False
    salt, _ = stored.split(":", 1)
    return hmac.compare_digest(password_digest(password, bytes.fromhex(salt)), stored)


def viewer_name(value):
    if not isinstance(value, str):
        return "Guest"
    name = "".join(char for char in value.strip() if unicodedata.category(char) not in ("Cc", "Cs", "Cf"))
    return name[:64].strip() or "Guest"


def nickname_from_protocol(offered):
    value = next((item[5:] for item in offered if item.startswith("name.")), "")
    if not value.isascii() or len(value) > 344:
        return "Guest"
    try:
        decoded = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
        return viewer_name(decoded.decode())
    except ValueError:
        return "Guest"


class PasswordAttempts:
    def __init__(self):
        self.peers = OrderedDict()
        self.global_attempts = deque()
        self.lock = asyncio.Semaphore(2)

    async def verify(self, peer, password, stored):
        now = time.monotonic()
        attempts = self.peers.pop(peer, deque())
        self.peers[peer] = attempts
        while len(self.peers) > 4096:
            self.peers.popitem(last=False)
        for queue in (attempts, self.global_attempts):
            while queue and queue[0] <= now - 60:
                queue.popleft()
        if len(attempts) >= 10 or len(self.global_attempts) >= 100:
            raise ApiError(429, "password_rate_limited", "Too many attempts. Try again in one minute")
        # Count before yielding so parallel requests cannot evade the limit.
        attempts.append(now)
        self.global_attempts.append(now)
        async with self.lock:
            valid = await asyncio.to_thread(password_matches, password, stored)
        if not valid:
            raise ApiError(401, "incorrect_password", "Incorrect password")


class ViewerAccess:
    lifetime = 12 * 60 * 60
    invite_lifetime = 5 * 60

    def __init__(self):
        self.key = secrets.token_bytes(32)
        self.attempts = PasswordAttempts()

    @staticmethod
    def cookie_name(room):
        return "gameroom_view_" + room["id"]

    def signature(self, room, expires):
        message = f'{room["id"]}:{room.get("password_hash", "")}:{expires}'
        return hmac.new(self.key, message.encode(), hashlib.sha256).hexdigest()

    def authenticated(self, request, room):
        if not room.get("password_hash"):
            return False
        cookie = request.cookies.get(self.cookie_name(room), "")
        expires, separator, supplied = cookie.partition(".")
        if not separator or not expires.isascii() or not expires.isdecimal() or len(expires) > 12:
            return False
        if not time.time() < int(expires) <= time.time() + self.lifetime:
            return False
        return hmac.compare_digest(self.signature(room, expires).encode(), supplied.encode())

    def grant(self, response, room):
        expires = str(int(time.time()) + self.lifetime)
        response.set_cookie(self.cookie_name(room), f"{expires}.{self.signature(room, expires)}",
                            max_age=self.lifetime, secure=True, httponly=True, samesite="Strict", path="/")

    @staticmethod
    def discord_cookie_name(room):
        return "gameroom_discord_view_" + room["id"]

    @classmethod
    def discord_invite(cls, room, identity):
        now = time.monotonic()
        invites = room["discord_invites"]
        for hashed, invite in tuple(invites.items()):
            if invite["expires"] <= now:
                invites.pop(hashed)
            elif invite["identity"]["user_id"] == identity["user_id"]:
                return invite["code"]
        code = secrets.token_urlsafe(32)
        invites[digest(code)] = {"id": secrets.token_hex(16), "code": code,
                                 "identity": identity, "expires": now + cls.invite_lifetime}
        return code

    @classmethod
    def redeem_discord_invite(cls, response, room, code):
        key = digest(code) if isinstance(code, str) and code.isascii() and len(code) == 43 else ""
        invites = room["discord_invites"]
        invite = invites.get(key)
        now = time.monotonic()
        if not invite or invite["expires"] <= now:
            invites.pop(key, None)
            raise ApiError(401, "invalid_viewer_invite", "Open a new watch link in Discord")
        identity = invite["identity"]
        if room["broadcast"].has_discord_viewer(identity["user_id"]):
            raise ApiError(409, "already_watching", "Already watching")
        del invites[key]
        token = secrets.token_urlsafe(32)
        sessions = room["discord_sessions"]
        for hashed, session in tuple(sessions.items()):
            if session["expires"] <= now:
                sessions.pop(hashed)
        sessions[digest(token)] = {**identity, "expires": now + cls.lifetime}
        response.set_cookie(cls.discord_cookie_name(room), token, max_age=cls.lifetime,
                            secure=True, httponly=True, samesite="Strict", path="/")

    @classmethod
    def discord_identity(cls, request, room):
        token = request.cookies.get(cls.discord_cookie_name(room), "")
        if not token.isascii() or len(token) != 43:
            return None
        identity = room["discord_sessions"].get(digest(token))
        if identity and identity["expires"] > time.monotonic():
            return identity
        return None
