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


def interaction(name="stream", identifier="1", user="42"):
    return {"id": identifier, "application_id": "123", "token": "test-interaction-token", "type": 2,
            "member": {"user": {"id": user}}, "data": {"name": name}}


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
        async def pause(seconds):
            await asyncio.sleep(0)
        bot = GameroomBot("https://gameroom.test", "bot-secret", "123", transport, pause=pause)
        self.addAsyncCleanup(bot.close)
        return bot, transport.calls

    async def test_saved_settings_start_authenticate_and_publish_only_after_ready(self):
        polls = 0
        def handler(call):
            nonlocal polls
            if call["url"].endswith("/api/discord/stream"):
                return {"room_id": "room-1", "status": "starting"}
            if "/api/rooms/" in call["url"]:
                polls += 1
                return {"status": "starting"} if polls == 1 else {"status": "live", "watch_url": "https://watch.test/r/room-1#token=viewer-secret"}
            if call["method"] == "POST" and "discord.com" in call["url"]:
                self.assertEqual(polls, 2, "Never publish a viewing link before live video")
            return {}
        bot, calls = self.mock(handler)
        self.assertEqual(await bot.handle(interaction()), {"type": 5, "data": {"flags": 64}})
        await bot.idle()
        start = next(call for call in calls if call["url"].endswith("/api/discord/stream"))
        self.assertEqual(start["body"], {"user_id": "42"})
        self.assertEqual(start["headers"]["Authorization"], "Bearer bot-secret")
        public = next(call for call in calls if "discord.com" in call["url"] and call["method"] == "POST")
        self.assertNotIn("flags", public["body"])
        self.assertEqual(public["body"]["components"][0]["components"][0]["url"], "https://watch.test/r/room-1#token=viewer-secret")
        self.assertEqual(public["body"]["allowed_mentions"], {"parse": []})
        self.assertNotIn("Authorization", public["headers"], "Never send the service token to Discord")
        self.assertTrue(any(call["method"] == "PATCH" for call in calls[:calls.index(public)]))

    async def test_stream_ignores_old_preset_options_and_replays_cannot_start_twice(self):
        stream = next(command for command in COMMANDS if command["name"] == "stream")
        self.assertNotIn("options", stream)
        def handler(call):
            if "/api/discord/stream" in call["url"]:
                return {"room_id": "room-1"}
            if "/api/rooms/" in call["url"]:
                return {"status": "live", "watch_url": "https://watch.test/r/room-1#token=x"}
            return {}
        bot, calls = self.mock(handler)
        request = interaction()
        request["data"]["options"] = [{"name": "preset", "value": "Movie night"}]
        await bot.handle(request)
        repeat = await bot.handle(request)
        await bot.idle()
        self.assertEqual(repeat["type"], 4)
        starts = [call for call in calls if "/api/discord/stream" in call["url"]]
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0]["body"], {"user_id": "42"})

    async def test_enrollment_keeps_public_server_and_token_after_polling_times_out(self):
        def handler(call):
            if call["url"].endswith("/api/discord/stream"):
                return {"status": "enrollment_required", "server_url": "https://watch.test",
                        "enrollment_token": "fixture-token", "expires_at": 123456}
            if call["url"].endswith("/api/discord/enrollment-status"):
                raise TimeoutError
            return {}

        bot, calls = self.mock(handler)
        self.assertEqual(await bot.handle(interaction()), {"type": 5, "data": {"flags": 64}})
        await bot.idle()
        replies = [call for call in calls if "discord.com" in call["url"]]
        self.assertEqual([call["method"] for call in replies], ["PATCH", "PATCH"])
        for reply in replies:
            self.assertTrue(reply["url"].endswith("/messages/@original"))
            content = reply["body"]["content"]
            self.assertIn("**Server URL**\n```\nhttps://watch.test\n```\n", content)
            self.assertIn("**Enrollment token**\n```\nfixture-token\n```\n", content)
        self.assertIn("Run `/stream` after connecting.", replies[-1]["body"]["content"])

    async def test_private_setup_owner_modal_save_and_single_use_start(self):
        attempts = 0
        def handler(call):
            nonlocal attempts
            if call["url"].endswith("/api/discord/stream"):
                attempts += 1
                if attempts == 1:
                    return Response(409, {"error": "settings_required", "settings": {"host": "10.2.3.4", "width": 1920, "height": 1080, "fps": 60, "bitrate": 30000, "codec": "hevc"}})
                return {"room_id": "room-1"}
            if "/api/rooms/" in call["url"]:
                return {"status": "live", "watch_url": "https://watch.test/r/room-1#token=x"}
            return {}
        bot, calls = self.mock(handler)
        await bot.handle(interaction())
        await bot.idle()
        card = next(call["body"] for call in calls if call["body"].get("components"))
        setup_id = card["components"][0]["components"][0]["custom_id"].split(":")[1]
        def component(action, identifier, owner="42"):
            return {**interaction("ignored", identifier, owner), "type": 3, "data": {"custom_id": f"{action}:{setup_id}"}}
        unauthorized = await bot.handle(component("configure", "2", "77"))
        self.assertIn("another account", unauthorized["data"]["content"])
        modal = await bot.handle(component("configure", "3"))
        self.assertEqual(modal["type"], 9)
        self.assertEqual(modal["data"]["components"][0]["components"][0]["value"], "1920x1080")
        fields = {"resolution": "3840×2160", "fps": "120", "bitrate": "60", "codec": "AV1"}
        def submit(identifier, values):
            return {**interaction("ignored", identifier), "type": 5, "data": {"custom_id": f"options:{setup_id}",
                "components": [{"type": 1, "components": [{"custom_id": name, "value": value}]} for name, value in values.items()]}}
        invalid = await bot.handle(submit("overflow", {**fields, "bitrate": "1e999999999"}))
        self.assertEqual(invalid["type"], 4, "Numeric overflow must be a private validation error")
        self.assertEqual((await bot.handle(submit("4", fields)))["type"], 7)
        self.assertEqual((await bot.handle(component("save", "5")))["type"], 7)
        await bot.handle(component("start", "6"))
        await bot.idle()
        starts = [call for call in calls if call["url"].endswith("/api/discord/stream")]
        self.assertEqual(starts[1]["body"], {"user_id": "42", "settings": {"host": "10.2.3.4", "width": 3840,
            "height": 2160, "fps": 120, "bitrate": 60000, "codec": "av1"}, "save_settings": True})
        self.assertIn("expired", (await bot.handle(component("start", "7")))["data"]["content"])

    async def test_link_stop_and_setup_expiry_use_verified_owner(self):
        bot, calls = self.mock(lambda call: {})
        link = interaction("linkrelay")
        link["data"]["options"] = [{"name": "code", "value": "ABCDEF"}, {"name": "user_id", "value": "attacker"}]
        await bot.handle(link)
        await bot.handle(interaction("stopstream", "2"))
        await bot.idle()
        self.assertEqual(next(call["body"] for call in calls if call["url"].endswith("/api/discord/link")), {"user_id": "42", "code": "ABCDEF"})
        self.assertEqual(next(call["body"] for call in calls if call["url"].endswith("/api/discord/stop")), {"user_id": "42"})
        expired = {**interaction("ignored", "3"), "type": 3, "data": {"custom_id": "start:missing"}}
        self.assertIn("expired", (await bot.handle(expired))["data"]["content"])

    async def test_permission_failure_is_private_and_never_publishes(self):
        bot, calls = self.mock(lambda call: Response(409, {"error": "relay_offline", "message": "Your relay is offline."})
                               if "gameroom.test" in call["url"] else {})
        await bot.handle(interaction())
        await bot.idle()
        self.assertTrue(any(call["method"] == "PATCH" and "offline" in call["body"].get("content", "") for call in calls))
        self.assertFalse(any(call["method"] == "POST" and "discord.com" in call["url"] for call in calls))

    async def test_embedded_control_flow_uses_host_service_and_keeps_discord_transport(self):
        api_calls = []

        async def local_api(path, body):
            api_calls.append((path, body))
            if path == "/api/discord/stream":
                return Response(202, {"room_id": "embedded-room", "status": "starting"})
            return Response(200, {"status": "live", "watch_url": "https://watch.test/r/embedded-room#token=viewer"})

        def replies(call):
            self.assertTrue(call["url"].startswith("https://discord.com/api/"), "No loopback HTTP request is needed for embedded controls")
            self.assertNotIn("Authorization", call["headers"])
            return {}

        transport = MockTransport(replies)
        bot = GameroomBot("", "", "123", transport, api_handler=local_api)
        self.addAsyncCleanup(bot.close)
        self.assertEqual(await bot.handle(interaction()), {"type": 5, "data": {"flags": 64}})
        await bot.idle()
        self.assertEqual(api_calls, [("/api/discord/stream", {"user_id": "42"}),
                                     ("/api/rooms/embedded-room?user_id=42", None)])
        self.assertTrue(any(call["method"] == "POST" for call in transport.calls), "A live room still produces its Discord followup")

    async def test_embedded_settings_required_preserves_setup_flow(self):
        async def local_api(path, body):
            return Response(409, {"error": "settings_required", "settings": {"host": "10.2.3.4"}})

        transport = MockTransport(lambda call: {})
        bot = GameroomBot("", "", "123", transport, api_handler=local_api)
        self.addAsyncCleanup(bot.close)
        await bot.handle(interaction())
        await bot.idle()
        self.assertEqual(len(bot.sessions), 1)
        self.assertEqual(next(iter(bot.sessions.values())).settings["host"], "10.2.3.4")
        self.assertTrue(any(call["body"].get("components") for call in transport.calls))
        self.assertFalse(any(call["method"] == "POST" for call in transport.calls), "Setup must remain private until a room becomes live")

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
