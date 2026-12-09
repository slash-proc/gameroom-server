"""Local contracts and signed HTTP interactions; never contact Discord."""
import asyncio
import json
import time
import unittest
from unittest.mock import patch

from aiohttp import ClientSession, web
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from gameroom_discord_bot.app import GameroomBot
from gameroom_discord_bot.commands import COMMANDS
from gameroom_discord_bot.config import EmbeddedConfig
from gameroom_discord_bot.http import create_app, interaction_handler, valid_signature
from gameroom_discord_bot.transport import Response


def interaction(name="gameroom", identifier="1", user="42"):
    return {"id": identifier, "application_id": "123", "token": "test-interaction-token", "type": 2,
            "channel_id": "1234", "guild_id": "6789", "member": {"user": {"id": user}}, "data": {"name": name}}


class MockTransport:
    def __init__(self, handler):
        self.handler, self.calls = handler, []

    async def request(self, method, url, *, headers=None, body=None):
        call = {"method": method, "url": url, "headers": headers or {}, "body": body or {}}
        self.calls.append(call)
        result = self.handler(call)
        return result if isinstance(result, Response) else Response(200, result)


class BotTests(unittest.IsolatedAsyncioTestCase):
    def mock(self, handler):
        transport = MockTransport(handler)
        bot = GameroomBot("https://gameroom.test", "bot-secret", "123", transport)
        self.addAsyncCleanup(bot.close)
        return bot, transport.calls

    async def test_gameroom_only_uses_verified_context_and_never_starts_capture(self):
        def handler(call):
            if call["url"].endswith("/api/discord/pairing"):
                return {"status": "paired", "device_id": "e" * 32, "name": "Presenter",
                        "connected": False, "expires_at": 2000000000}
            return {}

        bot, calls = self.mock(handler)
        request = interaction()
        request["data"]["options"] = [{"name": "user_id", "value": "attacker"}]
        self.assertEqual(await bot.handle(request), {"type": 5, "data": {"flags": 64}})
        await bot.handle(request)
        await bot.idle()
        self.assertEqual([command["name"] for command in COMMANDS], ["gameroom"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["body"], {"user_id": "42", "guild_id": "6789", "channel_id": "1234", "username": None})
        self.assertTrue(calls[0]["url"].endswith("/api/discord/pairing"))
        self.assertEqual(calls[1]["method"], "PATCH")
        self.assertEqual(calls[1]["body"]["content"], "")
        row = calls[1]["body"]["components"][0]["components"]
        self.assertEqual(row[0]["label"], "Presenter")
        self.assertTrue(row[0]["disabled"])
        self.assertEqual(row[1]["label"], "Offline")
        self.assertTrue(row[1]["disabled"])
        self.assertEqual(row[2]["label"], "Pair again")
        self.assertEqual(row[2]["custom_id"], "pair:42:" + "e" * 32)
        self.assertEqual(row[3]["label"], "Remove pairing")
        self.assertEqual(row[3]["custom_id"], "unpair:42:" + "e" * 32)
        self.assertTrue(row[4]["label"].startswith("Expires 2033-"))
        self.assertTrue(row[4]["disabled"])
        add_row = calls[1]["body"]["components"][1]["components"]
        self.assertEqual(add_row[0]["label"], "Add computer")
        self.assertEqual(add_row[0]["custom_id"], "add:42")

    async def test_multiple_paired_devices_and_actions(self):
        def handler(call):
            if call["url"].endswith("/api/discord/pairing"):
                if call["body"].get("add"):
                    return {"status": "enrollment_required", "server_url": "https://gameroom.test",
                            "enrollment_token": "add-token", "enrollment_id": "c" * 32,
                            "expires_at": 2000000000}
                return {"status": "paired", "devices": [
                    {"device_id": "a" * 32, "name": "Desktop", "connected": True, "expires_at": 2000000000},
                    {"device_id": "b" * 32, "name": "Laptop", "connected": False, "expires_at": 2000000001},
                ]}
            if call["url"].endswith("/api/discord/unpair"):
                return {"status": "removed"}
            if call["url"].endswith("/api/discord/enrollment-status"):
                return {"status": "pending"}
            return {}

        bot, calls = self.mock(handler)
        await bot.handle(interaction(identifier="1"))
        await bot.idle()
        reply = calls[1]["body"]
        self.assertEqual(reply["content"], "")
        self.assertEqual(len(reply["components"]), 3)
        self.assertEqual(reply["components"][0]["components"][0]["label"], "Desktop")
        self.assertTrue(reply["components"][0]["components"][0]["disabled"])
        self.assertEqual(reply["components"][0]["components"][1]["label"], "Connected")
        self.assertEqual(reply["components"][0]["components"][2]["custom_id"], "pair:42:" + "a" * 32)
        self.assertEqual(reply["components"][0]["components"][3]["custom_id"], "unpair:42:" + "a" * 32)
        self.assertTrue(reply["components"][0]["components"][4]["label"].startswith("Expires "))
        self.assertEqual(reply["components"][1]["components"][0]["label"], "Laptop")
        self.assertTrue(reply["components"][1]["components"][0]["disabled"])
        self.assertEqual(reply["components"][1]["components"][1]["label"], "Offline")
        self.assertEqual(reply["components"][1]["components"][2]["custom_id"], "pair:42:" + "b" * 32)
        self.assertEqual(reply["components"][1]["components"][3]["custom_id"], "unpair:42:" + "b" * 32)
        self.assertTrue(reply["components"][1]["components"][4]["label"].startswith("Expires "))
        self.assertEqual(reply["components"][2]["components"][0]["custom_id"], "add:42")

        denied_add = {**interaction(identifier="2", user="43"), "type": 3, "data": {"custom_id": "add:42"}}
        self.assertEqual((await bot.handle(denied_add))["data"]["flags"], 64)
        denied_unpair = {**interaction(identifier="3", user="43"), "type": 3, "data": {"custom_id": "unpair:42:" + "a" * 32}}
        self.assertEqual((await bot.handle(denied_unpair))["data"]["flags"], 64)

        add_click = {**interaction(identifier="4"), "type": 3, "data": {"custom_id": "add:42"}}
        self.assertEqual(await bot.handle(add_click), {"type": 5, "data": {"flags": 64}})
        await bot.idle()
        self.assertTrue(calls[2]["body"]["add"])
        self.assertIn("add-token", calls[3]["body"]["content"])

        unpair_click = {**interaction(identifier="5"), "type": 3, "data": {"custom_id": "unpair:42:" + "b" * 32}}
        self.assertEqual(await bot.handle(unpair_click), {"type": 5, "data": {"flags": 64}})
        await bot.idle()
        unpair_call = next(c for c in calls if c["url"].endswith("/api/discord/unpair"))
        self.assertEqual(unpair_call["body"]["device_id"], "b" * 32)
        self.assertEqual(calls[-1]["body"]["content"], "Pairing removed.")

    async def test_pair_again_validates_owner_and_replaces_only_the_named_device(self):
        def handler(call):
            if call["url"].endswith("/api/discord/pairing"):
                return {"status": "enrollment_required", "server_url": "https://gameroom.test",
                        "enrollment_token": "fixture-pairing-token", "enrollment_id": "a" * 32,
                        "expires_at": 2000000000}
            if call["url"].endswith("/api/discord/enrollment-status"):
                return {"status": "pending"}
            return {}

        bot, calls = self.mock(handler)
        custom_id = "pair:42:" + "f" * 32
        denied = {**interaction(identifier="1", user="43"), "type": 3, "data": {"custom_id": custom_id}}
        self.assertEqual((await bot.handle(denied))["data"]["flags"], 64)
        self.assertEqual(calls, [])
        allowed = {**interaction(identifier="2"), "type": 3, "data": {"custom_id": custom_id}}
        self.assertEqual(await bot.handle(allowed), {"type": 5, "data": {"flags": 64}})
        await bot.idle()
        self.assertEqual(calls[0]["body"]["replace_device_id"], "f" * 32)
        self.assertIn("fixture-pairing-token", calls[1]["body"]["content"])
        self.assertEqual(calls[1]["method"], "PATCH")
        for idx, name in enumerate(("stream", "stopstream", "linkrelay"), start=3):
            self.assertEqual((await bot.handle(interaction(name, str(idx))))["data"]["flags"], 64)
        self.assertEqual(len([call for call in calls if not call["url"].endswith("/enrollment-status")]), 2)

    async def test_permission_failure_is_private(self):
        bot, calls = self.mock(lambda call: Response(403, {"error": "wrong_guild",
                                                          "message": "Enroll from an authorized Discord server"})
                               if "gameroom.test" in call["url"] else {})
        await bot.handle(interaction())
        await bot.idle()
        self.assertIn("authorized Discord server", calls[-1]["body"]["content"])
        self.assertEqual(calls[-1]["method"], "PATCH")

    async def test_embedded_control_flow_uses_host_service_and_keeps_discord_transport(self):
        api_calls = []

        async def local_api(path, body):
            api_calls.append((path, body))
            return Response(200, {"status": "paired", "device_id": "a" * 32, "name": "Presenter",
                                  "connected": True, "expires_at": 2000000000})

        def replies(call):
            self.assertTrue(call["url"].startswith("https://discord.com/api/"))
            self.assertNotIn("Authorization", call["headers"])
            return {}

        transport = MockTransport(replies)
        bot = GameroomBot("", "", "123", transport, api_handler=local_api)
        self.addAsyncCleanup(bot.close)
        self.assertEqual(await bot.handle(interaction()), {"type": 5, "data": {"flags": 64}})
        await bot.idle()
        self.assertEqual(api_calls, [("/api/discord/pairing", {
            "user_id": "42", "guild_id": "6789", "channel_id": "1234", "username": None,
        })])
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0]["method"], "PATCH")

    async def test_idle_and_close_clear_jobs_without_waiting_for_done_callbacks(self):
        bot, _ = self.mock(lambda call: {})
        completed = asyncio.create_task(asyncio.sleep(0))
        await completed
        # A job can finish before its removal callback gets an event-loop turn.
        bot.jobs.add(completed)
        delayed = asyncio.get_running_loop().call_later(0.1, bot.jobs.discard, completed)
        self.addCleanup(delayed.cancel)
        await asyncio.wait_for(bot.idle(), 1)
        self.assertEqual(bot.jobs, set())

        pending = asyncio.create_task(asyncio.Event().wait())
        bot.jobs.update((completed, pending))
        await asyncio.wait_for(bot.close(), 1)
        self.assertTrue(pending.cancelled())
        self.assertEqual(bot.jobs, set())
        await bot.close()

    def test_embedded_configuration_needs_only_discord_identity(self):
        with patch.dict("os.environ", {"DISCORD_APPLICATION_ID": "123", "DISCORD_PUBLIC_KEY": "a" * 64}, clear=True):
            config = EmbeddedConfig.from_env()
            self.assertEqual(config.application_id, "123")
            self.assertEqual(config.public_key, "a" * 64)
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(ValueError, "DISCORD_PUBLIC_KEY"):
                EmbeddedConfig.from_env()

    async def test_shared_handler_enforces_own_limit_on_larger_host_app(self):
        private = Ed25519PrivateKey.generate()
        key = private.public_key().public_bytes_raw().hex()
        bot, calls = self.mock(lambda call: {})
        host = web.Application(client_max_size=1024 * 1024)
        host.router.add_post("/discord/interactions", interaction_handler(key, bot))
        runner = web.AppRunner(host, access_log=None)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/discord/interactions"
        body, timestamp = b'{"type":1}', str(int(time.time()))
        headers = {"X-Signature-Ed25519": private.sign(timestamp.encode() + body).hex(),
                   "X-Signature-Timestamp": timestamp}
        async with ClientSession() as session:
            async with session.post(url, data=body, headers=headers) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(await response.json(), {"type": 1})
            async with session.post(url, data=body) as response:
                self.assertEqual(response.status, 401)
            async with session.post(url, data=b"x" * (64 * 1024 + 1)) as response:
                self.assertEqual(response.status, 413)

            async def chunked():
                for _ in range(9):
                    yield b"x" * 8192

            async with session.post(url, data=chunked()) as response:
                self.assertEqual(response.status, 413, "Chunked requests must obey the same limit")
        self.assertEqual(calls, [])

    def test_raw_body_signature_rejects_tampering_stale_and_malformed_requests(self):
        private = Ed25519PrivateKey.generate()
        key = private.public_key().public_bytes_raw().hex()
        body, timestamp = b'{"type":1}', str(int(time.time()))
        signature = private.sign(timestamp.encode() + body).hex()
        self.assertTrue(valid_signature(body, signature, timestamp, key))
        self.assertFalse(valid_signature(b'{"type":2}', signature, timestamp, key))
        self.assertFalse(valid_signature(body, signature, timestamp, key, now=int(timestamp) + 301))
        self.assertFalse(valid_signature(body, "bad", timestamp, key))
        self.assertFalse(valid_signature(body, signature, "not-a-time", key))

    async def test_http_verifies_signature_before_commands_and_supports_ping(self):
        private = Ed25519PrivateKey.generate()
        key = private.public_key().public_bytes_raw().hex()
        bot, calls = self.mock(lambda call: {})
        runner = web.AppRunner(create_app(key, bot), access_log=None)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        origin = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        body, timestamp = b'{"type":1}', str(int(time.time()))
        signature = private.sign(timestamp.encode() + body).hex()
        async with ClientSession() as session:
            async with session.get(origin + "/health") as health:
                self.assertEqual(health.status, 200)
            async with session.post(origin + "/interactions", data=body) as unsigned:
                self.assertEqual(unsigned.status, 401)
            async with session.post(origin + "/interactions", data=body, headers={
                "X-Signature-Ed25519": signature, "X-Signature-Timestamp": timestamp}) as signed:
                self.assertEqual(signed.status, 200)
                self.assertEqual(await signed.json(), {"type": 1})
            async with session.post(origin + "/interactions", data=b"x" * (64 * 1024 + 1)) as oversized:
                self.assertEqual(oversized.status, 413)
        self.assertEqual(calls, [])
