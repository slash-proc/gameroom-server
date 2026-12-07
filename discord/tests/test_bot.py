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
            "channel_id": "1234", "member": {"user": {"id": user}}, "data": {"name": name}}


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

    async def test_stream_stays_quiet_then_posts_a_public_watch_link(self):
        polls = 0
        def handler(call):
            nonlocal polls
            if call["url"].endswith("/api/discord/stream"):
                return {"room_id": "room-1", "status": "starting"}
            if "/api/rooms/" in call["url"]:
                polls += 1
                return {"status": "starting"} if polls == 1 else {"status": "live"}
            if "discord.com" in call["url"]:
                self.assertEqual(polls, 2, "Stay quiet until the stream is live")
            return {}
        bot, calls = self.mock(handler)
        self.assertEqual(await bot.handle(interaction()), {"type": 5, "data": {"flags": 64}})
        await bot.idle()
        start = next(call for call in calls if call["url"].endswith("/api/discord/stream"))
        self.assertEqual(start["body"], {"user_id": "42"})
        self.assertEqual(start["headers"]["Authorization"], "Bearer bot-secret")
        public = next(call for call in calls if "discord.com" in call["url"] and call["method"] == "POST")
        self.assertEqual(public["body"]["flags"], 0)
        self.assertEqual(public["body"]["components"], [{"type": 1, "components": [{
            "type": 2, "style": 1, "label": "Watch stream", "custom_id": "watch:room-1:0:1234"
        }]}])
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
                return {"status": "live"}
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

    async def test_announcement_is_removed_after_capture_restarts_in_same_room(self):
        bot, calls = self.mock(lambda call: Response(204, {}) if call["method"] == "DELETE"
                               else {"status": "live", "capture_epoch": 1})
        url = "https://discord.com/api/v10/channels/1234/messages/5678"
        with patch("gameroom_discord_bot.app.ANNOUNCEMENT_POLL_SECONDS", 0):
            await asyncio.wait_for(bot.watch_announcement("/api/rooms/room-1?user_id=42", url, None, None, 0), 1)
        self.assertEqual([(call["method"], call["url"]) for call in calls],
                         [("GET", "https://gameroom.test/api/rooms/room-1?user_id=42"), ("DELETE", url)])

    async def test_enrollment_timeout_clears_the_private_token(self):
        def handler(call):
            if call["url"].endswith("/api/discord/stream"):
                return {"status": "enrollment_required", "server_url": "https://watch.test", "enrollment_id": "invitation-1",
                        "enrollment_token": "fixture-token", "expires_at": 123456}
            if call["url"].endswith("/api/discord/enrollment-status"):
                self.assertEqual(call["body"]["enrollment_id"], "invitation-1")
                raise TimeoutError
            return {}

        bot, calls = self.mock(handler)
        self.assertEqual(await bot.handle(interaction()), {"type": 5, "data": {"flags": 64}})
        await bot.idle()
        replies = [call for call in calls if "discord.com" in call["url"]]
        self.assertEqual([call["method"] for call in replies], ["PATCH", "PATCH"])
        for reply in replies:
            self.assertTrue(reply["url"].endswith("/messages/@original"))
        instructions = replies[0]["body"]["content"]
        self.assertIn("**Server URL**\n```\nhttps://watch.test\n```\n", instructions)
        self.assertIn("**Token**\n```\nfixture-token\n```\n", instructions)
        self.assertIn("select **Connect**.", instructions)
        self.assertIn("select **Start stream**.", instructions)
        self.assertIn("Run `/stream` again for a new token.", replies[1]["body"]["content"])
        self.assertNotIn("fixture-token", replies[1]["body"]["content"])

    async def test_enrollment_reply_is_removed_if_presenter_disconnects_before_capture(self):
        connections = iter((False, True, False))

        def handler(call):
            if call["url"].endswith("/api/discord/stream"):
                return {"status": "enrollment_required", "server_url": "https://watch.test", "enrollment_id": "invitation-1",
                        "enrollment_token": "fixture-token", "expires_at": 123456}
            if call["url"].endswith("/api/discord/enrollment-status"):
                return {"connected": next(connections)}
            return Response(204, {}) if call["method"] == "DELETE" else {}

        bot, calls = self.mock(handler)
        await bot.handle(interaction())
        await bot.idle()
        replies = [call for call in calls if "discord.com" in call["url"]]
        self.assertEqual([call["method"] for call in replies], ["PATCH", "DELETE"])
        self.assertEqual(replies[0]["url"], replies[1]["url"])

    async def test_link_and_stop_use_verified_owner_and_old_controls_are_inactive(self):
        bot, calls = self.mock(lambda call: {})
        link = interaction("linkrelay")
        link["data"]["options"] = [{"name": "code", "value": "ABCDEF"}, {"name": "user_id", "value": "attacker"}]
        await bot.handle(link)
        await bot.handle(interaction("stopstream", "2"))
        await bot.idle()
        self.assertEqual(next(call["body"] for call in calls if call["url"].endswith("/api/discord/link")), {"user_id": "42", "code": "ABCDEF"})
        self.assertEqual(next(call["body"] for call in calls if call["url"].endswith("/api/discord/stop")), {"user_id": "42"})
        expired = {**interaction("ignored", "3"), "type": 3, "data": {"custom_id": "start:missing"}}
        self.assertIn("Set stream settings in Gameroom.", (await bot.handle(expired))["data"]["content"])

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
            return Response(200, {"status": "live"})

        def replies(call):
            self.assertTrue(call["url"].startswith("https://discord.com/api/"), "No loopback HTTP request is needed for embedded controls")
            self.assertNotIn("Authorization", call["headers"])
            return Response(204, {}) if call["method"] == "DELETE" else {}

        transport = MockTransport(replies)
        bot = GameroomBot("", "", "123", transport, api_handler=local_api)
        self.addAsyncCleanup(bot.close)
        self.assertEqual(await bot.handle(interaction()), {"type": 5, "data": {"flags": 64}})
        await bot.idle()
        self.assertEqual(api_calls, [("/api/discord/stream", {"user_id": "42"}),
                                     ("/api/rooms/embedded-room?user_id=42", None)])
        self.assertTrue(any(call["method"] == "POST" for call in transport.calls), "A live room still produces its Discord followup")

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
