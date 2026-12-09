"""Server-hosted Discord uses the same room and ownership state as the API."""
import asyncio
import base64
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import ssl
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from aiohttp import ClientSession, ClientTimeout, TCPConnector
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PrivateKey
from cryptography.x509.oid import NameOID
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from server.app import Broadcast
from server.control import ApiError, ControlHub
from server.core import ROOT
from server.presenter_auth import PresenterAuth, b64url, certificate_expiry, configured_maximum
from tests.media import create_demo, packet, source_info


GUILD = "987654321"
SECOND_GUILD = "987654322"
CHANNEL = "888"
OTHER_CHANNEL = "889"
BOT = "555"
POST_PERMISSIONS = str((1 << 10) | (1 << 11))


class EnrollmentConfigTests(unittest.TestCase):
    def test_legacy_guild_and_invalid_guild_list(self):
        work = ROOT / "build/test-discord"
        work.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as directory:
            with patch.dict(os.environ, {"DISCORD_GUILD_ID": "123", "DISCORD_GUILD_IDS": ""}):
                self.assertEqual(ControlHub(directory, None).discord_guild_ids, {"123"})
            for value in ("123,", "123, abc", "123,,456"):
                with self.subTest(value=value), patch.dict(os.environ, {"DISCORD_GUILD_IDS": value}):
                    with self.assertRaisesRegex(ValueError, "DISCORD_GUILD_IDS"):
                        ControlHub(directory, None)

    def test_calendar_lifetime_caps_and_positive_integers(self):
        leap_day = datetime(2028, 2, 29, 12, tzinfo=timezone.utc)
        default = datetime(2033, 2, 28, 12, tzinfo=timezone.utc)
        self.assertEqual(certificate_expiry(leap_day, None), default)
        self.assertEqual(certificate_expiry(leap_day, {"value": 60, "unit": "months"}), default)
        self.assertEqual(certificate_expiry(leap_day, {"value": 6, "unit": "years"}), default)
        for value in (True, 0, 3.5):
            with self.subTest(value=value), self.assertRaises(ApiError):
                certificate_expiry(leap_day, {"value": value, "unit": "years"})

    def test_maximum_validity_setting_rejects_invalid_values(self):
        for value in ("0 days", "30 bananas", "9999999999 years"):
            with self.subTest(value=value), patch.dict(os.environ, {"PRESENTER_CERT_MAX_VALIDITY": value}):
                with self.assertRaisesRegex(ValueError, "PRESENTER_CERT_MAX_VALIDITY"):
                    configured_maximum()

    def test_default_and_requested_lifetime_can_differ_with_a_higher_cap(self):
        now = datetime(2026, 12, 8, tzinfo=timezone.utc)
        maximum = {"value": 20, "unit": "years"}
        self.assertEqual(certificate_expiry(now, None, maximum).year, 2031)
        self.assertEqual(certificate_expiry(now, {"value": 12, "unit": "years"}, maximum).year, 2038)

    def test_legacy_device_metadata_keeps_ownership_and_discards_bearer_hash(self):
        work = ROOT / "build/test-discord"
        work.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as directory:
            hub = ControlHub(directory, None)
            old = {"id": "old", "name": "Former device", "discord_user_id": "100", "token_hash": "unused"}
            hub.store.save(devices={"old": old})
            migrated = ControlHub(directory, None)
            self.assertEqual(migrated.devices["old"]["discord_user_id"], "100")
            self.assertNotIn("token_hash", migrated.devices["old"])


class PlainHttpTests(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_discord_and_ingress_terminated_tls(self):
        work = ROOT / "build/test-http"
        work.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as directory:
            data = Path(directory)
            with patch.dict(os.environ, {"TLS_ENABLED": "0", "DISCORD_ENABLED": "0",
                                         "DISCORD_PUBLIC_KEY": "invalid", "DISCORD_APPLICATION_ID": "invalid",
                                         "CONTROL_DIRECTORY": str(data / "control")}):
                # Disabled Discord must work even when its package is absent.
                original_import = __import__
                def import_without_discord(name, *args, **kwargs):
                    if name.startswith("gameroom_discord_bot"):
                        raise AssertionError("Disabled feature imported Discord")
                    return original_import(name, *args, **kwargs)
                with patch("builtins.__import__", side_effect=import_without_discord), self.assertLogs("server.http") as logs:
                    server = await Broadcast().start("127.0.0.1", 0, data / "tls")
                try:
                    self.assertIsNone(server.discord)
                    self.assertIn("Discord command sync skipped. DISCORD_ENABLED is off", logs.output[0])
                    self.assertFalse((data / "tls").exists(), "HTTP mode should not create a development certificate")
                    url = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}'
                    async with ClientSession() as client:
                        async with client.get(url + "/health") as response:
                            self.assertEqual(response.status, 200)
                            self.assertTrue((await response.json())["ok"])
                        async with client.get(url + "/") as response:
                            self.assertIn("Gameroom", await response.text())
                        async with client.post(url + "/discord/interactions", json={"type": 1}) as response:
                            self.assertEqual(response.status, 404)
                finally:
                    server.close()
                    await server.wait_closed()

    async def test_forwarded_tls_uses_configured_origin_for_certificate_proof(self):
        work = ROOT / "build/test-http"
        work.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as directory:
            data = Path(directory)
            with patch.dict(os.environ, {"TLS_ENABLED": "0", "DISCORD_ENABLED": "0",
                                         "PUBLIC_URL": "https://watch.example.com", "DISCORD_GUILD_IDS": GUILD,
                                         "CONTROL_DIRECTORY": str(data / "control")}):
                async with await Broadcast().start("127.0.0.1", 0, data / "tls") as server:
                    port = server.sockets[0].getsockname()[1]
                    hub = server.hub
                    invitation = await hub.discord_pairing("100", GUILD, CHANNEL, "Presenter", None)
                    key = MLDSA87PrivateKey.generate()
                    csr = (x509.CertificateSigningRequestBuilder()
                           .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Presenter")]))
                           .sign(key, None))
                    device = hub.enroll(invitation["enrollment_token"],
                                        csr.public_bytes(serialization.Encoding.PEM).decode(),
                                        name="Test PC")
                    fingerprint = hub.devices[device["device_id"]]["certificate_fingerprint"]
                    origin = f"http://127.0.0.1:{port}"
                    async with ClientSession() as client:
                        async with client.get(origin + "/") as response:
                            self.assertIn("connect-src 'self' wss://watch.example.com",
                                          response.headers["Content-Security-Policy"])
                        async with client.post(origin + "/api/presenter/auth/challenge", json={
                            "device_id": device["device_id"], "certificate_fingerprint": fingerprint, "path": "/control",
                        }, headers={"X-Forwarded-Host": "untrusted.test", "X-Forwarded-Proto": "https"}) as response:
                            self.assertEqual(response.status, 200)
                            challenge = await response.json()
                        encoded = challenge["signing_input"]
                        signing_input = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
                        self.assertIn(b"https://watch.example.com", signing_input)
                        self.assertNotIn(b"untrusted.test", signing_input)
                        async with client.post(origin + "/api/presenter/auth/prove", json={
                            "challenge_id": challenge["challenge_id"], "signature": b64url(key.sign(signing_input)),
                        }) as response:
                            self.assertEqual(response.status, 200)
                            grant = await response.json()
                    async with connect(f"ws://127.0.0.1:{port}/control", proxy=None, additional_headers={
                        "Authorization": "GameroomGrantV1 " + grant["upgrade_token"],
                    }) as socket:
                        connected = json.loads(await socket.recv())
                        self.assertEqual(connected["type"], "connected")
                        self.assertIs(connected["discord_enabled"], False)


class DiscordCommandSyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_updates_only_stale_commands_in_configured_guilds(self):
        from gameroom_discord_bot.commands import COMMANDS

        base = "https://discord.com/api/v10/applications/123456789/guilds/"
        current_url = base + "111/commands"
        unavailable_url = base + "222/commands"
        stale_url = base + "333/commands"
        query = "?with_localizations=true"
        current = deepcopy(COMMANDS)[::-1]
        for command in current:
            command.update(id="444", application_id="123456789", guild_id="111", version="555",
                           nsfw=False, default_member_permissions=None)
            command.setdefault("options", [])
        stale = deepcopy(COMMANDS)
        stale[0]["options"] = [{"name": "preset", "description": "Presenter preset", "type": 3}]
        responses = {
            ("GET", current_url + query): (200, current),
            ("GET", unavailable_url + query): (403, {"message": "Missing Access"}),
            ("GET", stale_url + query): (200, stale),
            ("PUT", stale_url): (200, COMMANDS),
        }
        calls = []
        synced = asyncio.Event()

        def request(method, url, *, headers, json):
            self.assertEqual(headers["Authorization"], "Bot fixture-discord-token")
            calls.append((method, url, json))
            status, body = responses[method, url]
            response = MagicMock(status=status, json=AsyncMock(return_value=body))
            context = MagicMock()
            context.__aenter__.return_value = response
            if method == "PUT":
                context.__aexit__.side_effect = lambda *_: synced.set()
            return context

        work = ROOT / "build/test-discord"
        work.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as directory:
            data = Path(directory)
            with patch.dict(os.environ, {
                "DISCORD_ENABLED": "1", "TLS_ENABLED": "0", "DISCORD_APPLICATION_ID": "123456789",
                "DISCORD_PUBLIC_KEY": "ab" * 32, "DISCORD_BOT_TOKEN": "fixture-discord-token",
                "DISCORD_GUILD_IDS": "333,111,222", "DISCORD_GUILD_ID": "999",
                "CONTROL_DIRECTORY": str(data / "control"),
            }), patch.object(ClientSession, "request", side_effect=request), self.assertLogs(
                "gameroom_discord_bot.registration", level="INFO"
            ) as logs:
                async with await Broadcast().start("127.0.0.1", 0, data / "tls"):
                    await asyncio.wait_for(synced.wait(), 5)
        self.assertEqual(calls, [
            ("GET", current_url + query, None),
            ("GET", unavailable_url + query, None),
            ("GET", stale_url + query, None),
            ("PUT", stale_url, COMMANDS),
        ])
        self.assertEqual([(record.levelname, record.getMessage()) for record in logs.records], [
            ("INFO", "Checking Discord commands for application 123456789 across 3 configured servers"),
            ("INFO", "Discord commands already current for server 111"),
            ("WARNING", "Discord command sync failed for server 222. reading commands returned HTTP 403"),
            ("INFO", "Discord commands updated for server 333"),
        ])

    async def test_startup_logs_missing_sync_settings_without_contacting_discord(self):
        work = ROOT / "build/test-discord"
        work.mkdir(parents=True, exist_ok=True)
        for token, guilds, missing in (
            ("", "111", "DISCORD_BOT_TOKEN"),
            ("fixture-discord-token", "", "DISCORD_GUILD_IDS"),
            ("", "", "DISCORD_BOT_TOKEN and DISCORD_GUILD_IDS"),
        ):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory(dir=work) as directory:
                data = Path(directory)
                with patch.dict(os.environ, {
                    "DISCORD_ENABLED": "1", "TLS_ENABLED": "0", "DISCORD_APPLICATION_ID": "123456789",
                    "DISCORD_PUBLIC_KEY": "ab" * 32, "DISCORD_BOT_TOKEN": token,
                    "DISCORD_GUILD_IDS": guilds, "DISCORD_GUILD_ID": "",
                    "CONTROL_DIRECTORY": str(data / "control"),
                }), patch.object(ClientSession, "request") as request, self.assertLogs("server.discord") as logs:
                    async with await Broadcast().start("127.0.0.1", 0, data / "tls") as server:
                        self.assertIsNotNone(server.discord.bot)
                request.assert_not_called()
                self.assertEqual([record.getMessage() for record in logs.records], [
                    f"Discord command sync skipped. Missing {missing}",
                ])


class RecordingDiscord:
    def __init__(self):
        self.calls = []
        self.members = {(GUILD, "100"), (GUILD, BOT), (SECOND_GUILD, "200"), (SECOND_GUILD, BOT)}
        self.channels = [
            {"type": 0, "id": CHANNEL, "name": "gameroom", "permission_overwrites": []},
            {"type": 5, "id": OTHER_CHANNEL, "name": "streams", "permission_overwrites": []},
            {"type": 0, "id": "890", "name": "bot-only", "permission_overwrites": [
                {"type": 1, "id": "100", "allow": "0", "deny": str(1 << 10)}
            ]},
            {"type": 0, "id": "891", "name": "no-bot", "permission_overwrites": [
                {"type": 1, "id": BOT, "allow": "0", "deny": str(1 << 11)}
            ]},
        ]

    async def request(self, method, url, *, headers=None, body=None):
        from gameroom_discord_bot.transport import Response

        self.calls.append((method, url, body))
        path = url.removeprefix("https://discord.com/api/v10")
        if path.startswith("/webhooks/"):
            return Response(204 if method == "DELETE" else 200, {})
        if headers.get("Authorization") != "Bot fixture-discord-token":
            raise AssertionError("Discord REST requests require the bot token")
        if method == "POST":
            if not path.startswith("/channels/"):
                raise AssertionError("Expected a channel message")
            return Response(200, {"id": "777"})
        if method == "DELETE":
            return Response(204, {})
        if path == "/users/@me":
            return Response(200, {"id": BOT})
        parts = path.split("/")
        if len(parts) == 5 and parts[3] == "members":
            return (Response(200, {"roles": []}) if (parts[2], parts[4]) in self.members
                    else Response(404, {"message": "Unknown Member"}))
        if len(parts) == 4 and parts[3] == "channels":
            return Response(200, self.channels)
        if len(parts) == 3 and parts[1] == "guilds":
            return Response(200, {"id": parts[2], "name": f"Guild {parts[2]}", "owner_id": "999",
                                  "roles": [{"id": parts[2], "permissions": POST_PERMISSIONS}]})
        raise AssertionError(f"Unexpected Discord route {path}")

    def calls_for(self, method, prefix):
        return [(url, body) for verb, url, body in self.calls
                if verb == method and url.startswith("https://discord.com/api/v10/" + prefix)]


class EmbeddedDiscordTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.video, _ = create_demo(ROOT / "build/test-discord-media", 320, 180, 30, 1)

    async def asyncSetUp(self):
        work = ROOT / "build/test-discord"
        work.mkdir(parents=True, exist_ok=True)
        self.directory = tempfile.TemporaryDirectory(dir=work)
        data = Path(self.directory.name)
        self.key = Ed25519PrivateKey.generate()
        public = self.key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
        self.environment = patch.dict(os.environ, {"DISCORD_ENABLED": "true", "TLS_ENABLED": "1",
            "DISCORD_APPLICATION_ID": "123456789", "DISCORD_PUBLIC_KEY": public,
            "DISCORD_GUILD_IDS": "987654321, 987654322", "DISCORD_GUILD_ID": "987654323",
            "CONTROL_DIRECTORY": str(data / "control"), "PUBLIC_URL": "https://watch.example.com"})
        self.environment.start()
        for field in ("GAMEROOM_URL", "DISCORD_BOT_TOKEN", "BOT_CONTROL_TOKEN"):
            os.environ.pop(field, None)
        self.broadcast = Broadcast()
        self.server = await self.broadcast.start("127.0.0.1", 0, data / "tls")
        self.hub = self.broadcast.control
        self.integration = self.server.discord
        self.bot = self.integration.bot
        self.transport = RecordingDiscord()
        self.bot.transport = self.transport
        self.bot.bot_token = "fixture-discord-token"
        self.tls = ssl.create_default_context(cafile=str(data / "tls/localhost.crt"))
        self.port = self.server.sockets[0].getsockname()[1]
        self.url = f"https://localhost:{self.port}"
        self.ws_url = f"wss://localhost:{self.port}"
        self.http = ClientSession(connector=TCPConnector(ssl=self.tls), timeout=ClientTimeout(total=5))
        self.clients = []
        self.sequence = 0

    async def asyncTearDown(self):
        for client in self.clients:
            await client.close()
        await self.http.close()
        self.server.close()
        await self.server.wait_closed()
        self.environment.stop()
        self.directory.cleanup()

    async def interaction(self, data, owner="100", interaction_type=2, guild_id=None, channel_id="888", nickname=None):
        self.sequence += 1
        payload = {"type": interaction_type, "id": str(self.sequence), "token": f"test-interaction-{self.sequence}",
                   "application_id": "123456789", "member": {"user": {"id": owner, "username": f"streamer-{owner}"}},
                   "data": data}
        if guild_id is not None:
            payload["guild_id"] = guild_id
        if channel_id is not None:
            payload["channel_id"] = channel_id
        if nickname:
            payload["member"]["nick"] = nickname
        body = json.dumps(payload).encode()
        timestamp = str(int(time.time()))
        headers = {"Content-Type": "application/json", "X-Signature-Timestamp": timestamp,
                   "X-Signature-Ed25519": self.key.sign(timestamp.encode() + body).hex()}
        async with self.http.post(self.url + "/discord/interactions", data=body, headers=headers) as response:
            self.assertEqual(response.status, 200)
            return await response.json()

    async def message(self, client, kind):
        for _ in range(25):
            item = json.loads(await asyncio.wait_for(client.recv(), 3))
            if item["type"] == kind:
                return item
        self.fail(f"No {kind} message")

    async def request_enrollment(self, owner="100", guild_id=GUILD, data=None, interaction_type=2):
        data = data or {"name": "gameroom"}
        reply = await self.interaction(data, owner=owner, interaction_type=interaction_type, guild_id=guild_id)
        self.assertEqual(reply, {"type": 5, "data": {"flags": 64}})
        await self.bot.idle()
        webhook = f"webhooks/123456789/test-interaction-{self.sequence}/"
        return self.transport.calls_for("PATCH", webhook)[0][1]

    async def post(self, path, body):
        async with self.http.post(self.url + path, json=body) as response:
            return response.status, await response.json()

    async def enroll(self, token, validity=None, name="Test PC"):
        key = MLDSA87PrivateKey.generate()
        csr = (x509.CertificateSigningRequestBuilder()
               .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Presenter")]))
               .sign(key, None))
        payload = {
            "enrollment_token": token, "csr_pem": csr.public_bytes(serialization.Encoding.PEM).decode(),
            "validity": validity,
        }
        if name is not None:
            payload["name"] = name
        status, device = await self.post("/api/devices", payload)
        self.assertEqual(status, 201, device)
        return device, key

    async def pair(self):
        reply = await self.request_enrollment()
        fields = reply["content"].split("```")
        self.assertEqual(fields[1].strip(), "https://watch.example.com")
        self.assertIn("**Token**", fields[2])
        return await self.enroll(fields[3].strip())

    @staticmethod
    def fingerprint(device):
        return x509.load_pem_x509_certificate(device["certificate_pem"].encode()).fingerprint(hashes.SHA256()).hex()

    async def challenge(self, path, device):
        return await self.post("/api/presenter/auth/challenge", {
            "device_id": device["device_id"], "certificate_fingerprint": self.fingerprint(device), "path": path,
        })

    async def prove(self, challenge, key):
        data = challenge["signing_input"]
        signing_input = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
        self.assertIn(b"https://watch.example.com", signing_input)
        return await self.post("/api/presenter/auth/prove", {
            "challenge_id": challenge["challenge_id"], "signature": b64url(key.sign(signing_input)),
        })

    async def grant(self, path, device, key):
        status, challenge = await self.challenge(path, device)
        self.assertEqual(status, 200, challenge)
        status, grant = await self.prove(challenge, key)
        self.assertEqual(status, 200, grant)
        return grant["upgrade_token"]

    async def socket(self, path, token, scheme="GameroomGrantV1"):
        client = await connect(self.ws_url + path, ssl=self.tls, proxy=None,
                               additional_headers={"Authorization": f"{scheme} {token}"})
        self.clients.append(client)
        return client

    async def connected(self, device, key):
        control = await self.socket("/control", await self.grant("/control", device, key))
        connected = await self.message(control, "connected")
        self.assertEqual(connected["protocol_version"], 2)
        self.assertIs(connected["discord_enabled"], True)
        self.assertFalse(connected["name_locked"])
        await control.send(json.dumps({"type": "hello", "device_id": device["device_id"],
                                       "protocol_version": 2, "stream_password": "owner-test-password"}))
        self.assertEqual((await self.message(control, "state"))["status"], "connected")
        return control

    async def act(self, control, action, result="result", **data):
        request_id = str(uuid4())
        await control.send(json.dumps({"type": "action", "request_id": request_id, "action": action, **data}))
        for _ in range(10):
            message = await self.message(control, result)
            if message["request_id"] == request_id:
                return message
        self.fail(f"No {result} for {action}")

    async def publish(self, control, device, key, *, restart=None):
        started = await self.act(control, "settings" if restart else "start", result="command")
        if restart:
            await restart.close()
        self.assertNotIn("settings", started)
        room_id = started["room_id"]
        publisher = await self.socket(f"/ingest/{room_id}", await self.grant(f"/ingest/{room_id}", device, key))
        await publisher.send(source_info("Presenter", 320, 180, 30))
        await publisher.send(packet(1, self.video[0], 0, 33333, key=True))
        while (await self.message(control, "state"))["status"] != "live":
            pass
        return room_id, publisher

    async def wait_for_calls(self, method, prefix, count=1):
        async with asyncio.timeout(4):
            while len(self.transport.calls_for(method, prefix)) < count:
                await asyncio.sleep(.01)
        return self.transport.calls_for(method, prefix)

    async def test_pairing_reply_clears_expired_replaced_and_redeemed_tokens(self):
        async def token_notice(sequence, content):
            webhook = f"webhooks/123456789/test-interaction-{sequence}/"
            original, updated = await self.wait_for_calls("PATCH", webhook, count=2)
            self.assertIn("**Token**", original[1]["content"])
            self.assertEqual(updated[1]["content"], content)
            self.assertEqual(updated[1]["components"], [])
            self.assertEqual(updated[1]["embeds"], [])

        with patch("gameroom_discord_bot.app.PAIRING_REPLY_POLL_SECONDS", .01):
            await self.request_enrollment()
            expired = self.sequence
            invitation, = self.hub.enrollments.values()
            invitation["expires_at"] = int(time.time()) - 1
            await token_notice(expired, "Pairing token expired. Run `/gameroom` for a new token.")

            await self.request_enrollment()
            replaced = self.sequence
            reply = await self.request_enrollment()
            paired = self.sequence
            await token_notice(replaced, "Pairing token invalidated. Run `/gameroom` for a new token.")

            await self.enroll(reply["content"].split("```")[3].strip())
            await token_notice(paired, "Presenter paired.")
        self.assertEqual(self.transport.calls_for("POST", "channels/"), [])

    async def test_token_replacement_offline_status_and_immediate_pair_again(self):
        first = await self.request_enrollment()
        second = await self.request_enrollment()
        token = first["content"].split("```")[3].strip()
        status, _ = await self.post("/api/devices", {"enrollment_token": token})
        self.assertEqual(status, 401)
        token = second["content"].split("```")[3].strip()
        device, key = await self.enroll(token, {"value": 2, "unit": "hours"})
        self.assertEqual(device["name"], "Test PC")
        self.assertFalse(device["name_locked"])
        self.assertNotIn("device_token", device)
        self.assertLessEqual(abs(device["expires_at"] - time.time() - 7200), 2)
        self.assertEqual((await self.post("/api/devices", {"enrollment_token": token}))[0], 401)
        paired = await self.request_enrollment()
        self.assertEqual(paired["content"], "")
        self.assertEqual(paired["components"][0]["components"][1]["label"], "Offline")
        self.assertNotIn("**Token**", paired["content"])
        button = paired["components"][0]["components"][2]["custom_id"]
        control = await self.connected(device, key)
        stale_grant = await self.grant("/control", device, key)
        reply = await self.request_enrollment(data={"custom_id": button}, interaction_type=3)
        self.assertIn("**Token**", reply["content"])
        await asyncio.wait_for(control.wait_closed(), 3)
        self.assertEqual(control.close_reason, "credential_revoked")
        self.assertEqual((await self.challenge("/control", device))[1]["error"], "credential_revoked")
        with self.assertRaises(InvalidStatus):
            await self.socket("/control", stale_grant)
        replacement, _ = await self.enroll(reply["content"].split("```")[3].strip())
        self.assertNotEqual(replacement["device_id"], device["device_id"])
        stale = await self.request_enrollment(data={"custom_id": button}, interaction_type=3)
        self.assertIn("current pairing", stale["content"])
        self.assertNotIn("**Token**", stale["content"])
        self.assertEqual(self.transport.calls_for("POST", "channels/"), [])

    async def test_multiple_devices_add_computer_and_remove_pairing(self):
        first_reply = await self.request_enrollment()
        first_device, first_key = await self.enroll(first_reply["content"].split("```")[3].strip())
        first_control = await self.connected(first_device, first_key)

        paired = await self.request_enrollment()
        self.assertEqual(paired["components"][0]["components"][0]["label"], "Test PC")
        self.assertTrue(paired["components"][0]["components"][0]["disabled"])
        self.assertEqual(paired["components"][0]["components"][1]["label"], "Connected")
        self.assertEqual(paired["components"][0]["components"][2]["label"], "Pair again")
        self.assertEqual(paired["components"][0]["components"][3]["label"], "Remove pairing")
        self.assertTrue(paired["components"][0]["components"][4]["label"].startswith("Expires "))
        self.assertEqual(paired["components"][1]["components"][0]["label"], "Add computer")

        add_reply = await self.request_enrollment(
            data={"custom_id": paired["components"][1]["components"][0]["custom_id"]},
            interaction_type=3,
        )
        self.assertIn("**Token**", add_reply["content"])
        second_device, _ = await self.enroll(add_reply["content"].split("```")[3].strip())
        self.assertNotEqual(second_device["device_id"], first_device["device_id"])
        self.assertIsNone(first_control.close_code)

        both = await self.request_enrollment()
        self.assertEqual(both["components"][0]["components"][0]["label"], "Test PC")
        self.assertEqual(both["components"][1]["components"][0]["label"], "Test PC")
        self.assertEqual(len(both["components"]), 3)
        self.assertEqual(both["components"][2]["components"][0]["label"], "Add computer")

        unpair_second = both["components"][1]["components"][3]["custom_id"]
        removed = await self.request_enrollment(data={"custom_id": unpair_second}, interaction_type=3)
        self.assertEqual(removed["content"], "Pairing removed.")
        self.assertNotIn(second_device["device_id"], self.hub.devices)
        self.assertIn(first_device["device_id"], self.hub.devices)

        stale = await self.request_enrollment(data={"custom_id": unpair_second}, interaction_type=3)
        self.assertIn("current pairing", stale["content"])

        unpair_first = both["components"][0]["components"][3]["custom_id"]
        await self.request_enrollment(data={"custom_id": unpair_first}, interaction_type=3)
        await asyncio.wait_for(first_control.wait_closed(), 3)
        self.assertEqual(first_control.close_reason, "credential_revoked")
        self.assertNotIn(first_device["device_id"], self.hub.devices)

        fresh = await self.request_enrollment()
        self.assertIn("**Token**", fresh["content"])

    async def test_add_computer_enforces_four_device_limit(self):
        for _ in range(4):
            reply = await self.request_enrollment(
                data={"custom_id": "add:100"} if self.hub.devices else None,
                interaction_type=3 if self.hub.devices else 2,
            )
            await self.enroll(reply["content"].split("```")[3].strip())

        listed = await self.request_enrollment()
        self.assertEqual(len(listed["components"]), 5)
        limited = await self.request_enrollment(
            data={"custom_id": listed["components"][4]["components"][0]["custom_id"]},
            interaction_type=3,
        )
        self.assertIn("Maximum of 4 paired computers reached", limited["content"])

    async def test_discord_pairing_without_computer_name_requires_repairing_and_hello_updates_name(self):
        first = await self.request_enrollment()
        token = first["content"].split("```")[3].strip()
        key = MLDSA87PrivateKey.generate()
        csr = (x509.CertificateSigningRequestBuilder()
               .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Presenter")]))
               .sign(key, None))
        status, rejected = await self.post("/api/devices", {
            "enrollment_token": token, "csr_pem": csr.public_bytes(serialization.Encoding.PEM).decode(),
        })
        self.assertEqual((status, rejected["error"]), (400, "invalid_name"))

        named, key = await self.enroll(token, name="Desktop")
        self.assertEqual(named["name"], "Desktop")
        self.assertFalse(named["name_locked"])

        legacy_id = "f" * 32
        self.hub.devices[legacy_id] = {
            "id": legacy_id, "name": "streamer-100", "name_locked": True, "discord_user_id": "100",
            "expires_at": int(time.time()) + 3600, "certificate_pem": named["certificate_pem"],
            "certificate_fingerprint": self.fingerprint(named),
        }
        status, error = await self.challenge("/control", {
            "device_id": legacy_id, "certificate_pem": named["certificate_pem"],
        })
        self.assertEqual((status, error["error"]), (401, "pairing_required"))

        control = await self.socket("/control", await self.grant("/control", named, key))
        await self.message(control, "connected")
        await control.send(json.dumps({
            "type": "hello", "device_id": named["device_id"], "protocol_version": 2, "name": "Living Room PC",
        }))
        self.assertEqual((await self.message(control, "state"))["status"], "connected")
        self.assertEqual(self.hub.devices[named["device_id"]]["name"], "Living Room PC")

        listed = await self.request_enrollment()
        self.assertEqual(listed["components"][0]["components"][0]["label"], "Living Room PC")

    async def test_configurable_cap_applies_to_admin_and_discord_invitations(self):
        with patch.dict(os.environ, {"PRESENTER_CERT_MAX_VALIDITY": "90 days"}):
            self.hub.presenter_auth = PresenterAuth(self.hub)
        maximum = {"value": 90, "unit": "days"}
        async with self.http.get(self.url + "/api/presenter/enrollment-policy") as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(await response.json(), {"default_validity": maximum, "max_validity": maximum})
        issued_at = int(time.time())
        admin = self.hub.issue_enrollment("Admin presenter")
        presenter, _ = await self.enroll(admin["enrollment_token"], {"value": 5, "unit": "years"})
        discord, _ = await self.pair()
        for result in (presenter, discord):
            self.assertLessEqual(abs(result["expires_at"] - issued_at - 90 * 86400), 2)

    async def test_issuer_covers_extended_configured_certificate_lifetime(self):
        with patch.dict(os.environ, {"PRESENTER_CERT_MAX_VALIDITY": "20 years"}):
            self.hub.presenter_auth = PresenterAuth(self.hub)
        invitation = self.hub.issue_enrollment("Admin presenter")
        device, _ = await self.enroll(invitation["enrollment_token"], {"value": 15, "unit": "years"})
        leaf = x509.load_pem_x509_certificate(device["certificate_pem"].encode())
        issuer = x509.load_pem_x509_certificate(device["issuer_certificate_pem"].encode())
        self.assertGreaterEqual(issuer.not_valid_after_utc, leaf.not_valid_after_utc)
        issuer.public_key().verify(leaf.signature, leaf.tbs_certificate_bytes)

    async def test_proof_and_upgrade_grant_are_single_use_and_route_bound(self):
        device, key = await self.pair()
        status, challenge = await self.challenge("/control", device)
        self.assertEqual(status, 200)
        status, grant = await self.prove(challenge, key)
        self.assertEqual(status, 200)
        self.assertEqual((await self.prove(challenge, key))[1]["error"], "invalid_challenge")
        with self.assertRaises(InvalidStatus):
            await self.socket("/control?wrong=route", grant["upgrade_token"])
        with self.assertRaises(InvalidStatus):
            await self.socket("/control", grant["upgrade_token"])
        grant = await self.grant("/control", device, key)
        with self.assertRaises(InvalidStatus):
            await self.socket("/contr%6fl", grant)
        status, challenge = await self.challenge("/control", device)
        self.assertEqual(status, 200)
        self.assertEqual((await self.prove(challenge, MLDSA87PrivateKey.generate()))[0], 401)
        self.assertEqual((await self.prove(challenge, key))[0], 401)
        control = await self.connected(device, key)
        await control.close()
        await self.connected(device, key)

    async def test_all_legacy_presenter_tokens_require_pairing(self):
        for owner in (None, "100"):
            device_id = f"{owner or 0:0>32}"
            record = {"id": device_id, "name": "Old presenter"}
            if owner:
                record["discord_user_id"] = owner
            self.hub.devices[device_id] = record
            with self.assertRaises(InvalidStatus) as rejected:
                await self.socket("/control", "old-device-token", "Bearer")
            self.assertIn(b"pairing_required", rejected.exception.response.body)
        self.assertIn("**Token**", (await self.request_enrollment())["content"])
        self.assertFalse(any(record.get("discord_user_id") == "100" for record in self.hub.devices.values()))

    async def test_expiry_closes_active_control_and_survives_reload(self):
        device, key = await self.pair()
        stored = self.hub.devices[device["device_id"]]
        stored["expires_at"] = int(time.time()) + 2
        self.hub.persist()
        control = await self.connected(device, key)
        await asyncio.wait_for(control.wait_closed(), 4)
        self.assertEqual(control.close_reason, "credential_expired")
        status, error = await self.challenge("/control", device)
        self.assertEqual((status, error["error"]), (401, "credential_expired"))
        reload = ControlHub(self.hub.directory, None)
        self.assertEqual(reload.devices[device["device_id"]]["expires_at"], stored["expires_at"])
        self.assertTrue((reload.directory / "presenter-ca.pem").is_file())

    async def test_channel_permissions_destination_and_watch_message_lifecycle(self):
        device, key = await self.pair()
        control = await self.connected(device, key)
        channels = await self.act(control, "list_announcement_channels")
        self.assertEqual(channels["guilds"], [{"id": GUILD, "name": f"Guild {GUILD}", "channels": [
            {"id": CHANNEL, "name": "gameroom"}, {"id": OTHER_CHANNEL, "name": "streams"},
        ]}])
        self.assertEqual(channels["destination"], {"guild_id": GUILD, "channel_id": CHANNEL})
        refused = await self.act(control, "set_announcement_channel",
                                 destination={"guild_id": SECOND_GUILD, "channel_id": CHANNEL})
        self.assertEqual(refused["error"], "invalid_destination")
        destination = {"guild_id": GUILD, "channel_id": OTHER_CHANNEL}
        self.assertEqual((await self.act(control, "set_announcement_channel", destination=destination))["destination"],
                         destination)
        self.assertEqual(self.transport.calls_for("POST", "channels/"), [])
        room, publisher = await self.publish(control, device, key)
        posts = await self.wait_for_calls("POST", f"channels/{OTHER_CHANNEL}/")
        button = posts[0][1]["components"][0]["components"][0]["custom_id"]
        self.assertIn(room, button)
        self.assertEqual(len(self.transport.calls_for("POST", "channels/")), 1)
        wrong = await self.interaction({"custom_id": button}, owner="300", interaction_type=3,
                                       guild_id=GUILD, channel_id=CHANNEL)
        self.assertIn("original channel", wrong["data"]["content"])
        watcher = await self.interaction({"custom_id": button}, owner="300", interaction_type=3,
                                         guild_id=GUILD, channel_id=OTHER_CHANNEL, nickname="Discord viewer")
        self.assertEqual(watcher["data"]["flags"], 64)
        await self.bot.idle()
        player = self.transport.calls_for("PATCH", "webhooks/")[-1][1]
        link = player["components"][0]["components"][1]["url"]
        self.assertIn("#invite=", link)
        code = parse_qs(urlsplit(link).fragment)["invite"][0]
        before_patches = len(self.transport.calls_for("PATCH", "webhooks/"))
        with patch("gameroom_discord_bot.app.ANNOUNCEMENT_POLL_SECONDS", .01):
            async with self.http.post(self.url + f"/api/viewer/{room}/invite", json={"code": code}) as reply:
                self.assertEqual(reply.status, 204)
            patches = await self.wait_for_calls("PATCH", "webhooks/", count=before_patches + 1)
            reset_buttons = patches[-1][1]["components"][0]["components"]
            self.assertEqual(len(reset_buttons), 1)
            self.assertEqual(reset_buttons[0]["label"], "Watch stream")
            self.assertEqual(reset_buttons[0]["custom_id"], button)
            self.assertFalse(reset_buttons[0].get("disabled", False))

        reopened = await self.interaction(
            {"custom_id": reset_buttons[0]["custom_id"]},
            owner="300",
            interaction_type=3,
            guild_id=GUILD,
            channel_id=OTHER_CHANNEL,
            nickname="Discord viewer",
        )
        self.assertEqual(reopened["data"]["flags"], 64)
        await self.bot.idle()
        new_link = self.transport.calls_for("PATCH", "webhooks/")[-1][1]["components"][0]["components"][1]["url"]
        new_code = parse_qs(urlsplit(new_link).fragment)["invite"][0]
        self.assertNotEqual(new_code, code)
        async with self.http.post(self.url + f"/api/viewer/{room}/invite", json={"code": new_code}) as reply:
            self.assertEqual(reply.status, 204)
        same_room, _ = await self.publish(control, device, key, restart=publisher)
        self.assertEqual(same_room, room)
        self.assertEqual(len(self.transport.calls_for("POST", "channels/")), 1)
        self.assertEqual(self.transport.calls_for("DELETE", "channels/"), [])
        stopped = await self.act(control, "stop", result="command")
        self.assertEqual(stopped["action"], "stop")
        await self.wait_for_calls("DELETE", f"channels/{OTHER_CHANNEL}/messages/777")
        self.assertIn(room, self.hub.rooms)
        await self.publish(control, device, key)
        await self.wait_for_calls("POST", f"channels/{OTHER_CHANNEL}/", count=2)
        await control.close()
        await self.wait_for_calls("DELETE", f"channels/{OTHER_CHANNEL}/messages/777", count=2)
        self.assertNotIn(room, self.hub.rooms)
        await self.wait_for_calls("DELETE", "webhooks/")

    async def test_none_and_lost_channel_access_keep_stream_available(self):
        device, key = await self.pair()
        control = await self.connected(device, key)
        self.assertIsNone((await self.act(control, "set_announcement_channel", destination=None))["destination"])
        await self.publish(control, device, key)
        await self.act(control, "stop", result="command")
        self.assertEqual(self.transport.calls_for("POST", "channels/"), [])
        destination = {"guild_id": GUILD, "channel_id": CHANNEL}
        await self.act(control, "set_announcement_channel", destination=destination)
        self.transport.members.remove((GUILD, "100"))
        await self.publish(control, device, key)
        self.assertEqual((await self.message(control, "announcement"))["status"], "unavailable")
        self.assertEqual(self.transport.calls_for("POST", "channels/"), [])
