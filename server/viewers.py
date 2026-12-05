"""Password verification and room-scoped browser grants."""
import asyncio
from collections import OrderedDict, deque
import hashlib
import hmac
import secrets
import time

from .control import ApiError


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
