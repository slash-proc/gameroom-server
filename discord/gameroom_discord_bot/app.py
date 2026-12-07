"""Discord command flow; all relay ownership is also checked by the server."""
import asyncio
import logging
import re
import time
from urllib.parse import quote, urlsplit
from weakref import WeakValueDictionary

from . import __version__


LOG = logging.getLogger(__name__)
DISCORD_API = "https://discord.com/api/v10"
ANNOUNCEMENT_POLL_SECONDS = 2


def ephemeral(content):
    return {"type": 4, "data": {"content": content, "flags": 64, "allowed_mentions": {"parse": []}}}


class ApiError(Exception):
    def __init__(self, status, body):
        self.status, self.body = status, body
        super().__init__(body.get("message") or body.get("error") or "Server request failed")


class GameroomBot:
    def __init__(self, server, token, application_id, transport, *, api_handler=None, bot_token="",
                 pause=asyncio.sleep, now=time.time):
        self.server = server.rstrip("/")
        self.token, self.application_id, self.transport = token, application_id, transport
        self.pause, self.now = pause, now
        self.api_handler = api_handler
        self.bot_token = bot_token
        self.recent, self.jobs = {}, set()
        self.announcements = set()
        self.room_replies, self.reply_watchers = {}, set()
        self.enrolling = {}
        self.start_locks = WeakValueDictionary()

    def cleanup(self):
        now = self.now()
        self.recent = {key: expires for key, expires in self.recent.items() if expires >= now}

    async def api(self, path, body=None):
        if self.api_handler is not None:
            # Embedded hosts supply their own control service; Discord replies
            # continue through the outgoing HTTPS transport below.
            response = await self.api_handler(path, body)
        else:
            response = await self.transport.request("GET" if body is None else "POST", self.server + path,
                headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}, body=body)
        payload = response.body if isinstance(response.body, dict) else {}
        if not 200 <= response.status < 300:
            raise ApiError(response.status, payload)
        return payload

    def interaction_webhook(self, interaction):
        token = quote(str(interaction.get("token", "")), safe="")
        return f"{DISCORD_API}/webhooks/{self.application_id}/{token}"

    async def discord(self, interaction, data, *, followup=False, room_id=None):
        base = self.interaction_webhook(interaction)
        url = base + ("?wait=true" if followup else "/messages/@original")
        response = await self.transport.request("POST" if followup else "PATCH", url,
            headers={"Content-Type": "application/json"}, body={**data, "allowed_mentions": {"parse": []}})
        if not 200 <= response.status < 300:
            raise RuntimeError(f"Discord response failed ({response.status})")
        if room_id and not followup:
            self.track_room_reply(room_id, interaction)
        return response.body

    async def report_error(self, interaction, error, room_id=None):
        if isinstance(error, ApiError) and error.status == 404 and error.body.get("error") == "room_not_found":
            await self.delete_message(self.interaction_webhook(interaction) + "/messages/@original")
            return
        await self.discord(interaction, {"content": f"Could not complete the request: {str(error)[:1000]}",
                                         "embeds": [], "components": []}, room_id=room_id)

    def background(self, interaction, operation):
        async def run():
            await asyncio.sleep(0)
            try:
                await operation()
            except Exception as error:
                try:
                    await self.report_error(interaction, error)
                except Exception:
                    LOG.error("Unable to deliver the interaction result.")
        job = asyncio.create_task(run())
        self.jobs.add(job)
        job.add_done_callback(self.jobs.discard)

    async def idle(self):
        while self.jobs:
            jobs = tuple(self.jobs)
            await asyncio.gather(*jobs)
            # An already-completed gather may not yield to task done callbacks.
            # Remove our completed snapshot explicitly before checking again.
            self.jobs.difference_update(jobs)

    async def close(self):
        jobs = (*self.jobs, *self.announcements, *self.reply_watchers)
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        self.jobs.difference_update(jobs)
        self.announcements.difference_update(jobs)
        self.reply_watchers.difference_update(jobs)
        self.room_replies.clear()

    async def delete_message(self, url, headers=None):
        for attempt in range(3):
            try:
                response = await self.transport.request("DELETE", url, headers=headers)
                if response.status in (204, 404):
                    return
                if response.status != 429 and response.status < 500:
                    LOG.warning("Could not delete the Discord session message. HTTP %d", response.status)
                    return
                delay = response.body.get("retry_after", 1) if isinstance(response.body, dict) else 1
            except RuntimeError:
                delay = 1
            if attempt < 2:
                await asyncio.sleep(min(5, max(0.25, delay)) if isinstance(delay, (int, float)) else 1)
        LOG.warning("Could not delete the Discord session message after retrying")

    def track_room_reply(self, room_id, interaction):
        expires_at = self.recent.get(interaction.get("id"), self.now() + 900)
        if expires_at <= self.now():
            return
        if room_id not in self.room_replies:
            replies = self.room_replies[room_id] = {}
            task = asyncio.create_task(self.watch_room_replies(room_id, replies))
            self.reply_watchers.add(task)
            task.add_done_callback(self.reply_watchers.discard)
        self.room_replies[room_id][self.interaction_webhook(interaction) + "/messages/@original"] = expires_at

    async def watch_room_replies(self, room_id, replies):
        try:
            while True:
                await asyncio.sleep(ANNOUNCEMENT_POLL_SECONDS)
                now = self.now()
                for url, expiry in tuple(replies.items()):
                    if expiry <= now:
                        del replies[url]
                if not replies:
                    return
                try:
                    await self.api("/api/discord/room-status", {"room_id": room_id})
                except ApiError as error:
                    if error.status == 404 and error.body.get("error") == "room_not_found":
                        break
                    if error.status not in (408, 429) and error.status < 500:
                        LOG.warning("Could not check the Discord session's room. HTTP %d", error.status)
                        return
                except RuntimeError:
                    continue
        except asyncio.CancelledError:
            # The embedded server closes all its rooms on shutdown.
            if self.api_handler is None:
                raise
        finally:
            self.room_replies.pop(room_id, None)

        # Detach the list before deleting. Any reply delivered during cleanup
        # gets a new watcher and will observe the same closed room.
        for url, expiry in replies.items():
            if expiry > self.now():
                await self.delete_message(url)

    async def watch_announcement(self, room_path, url, headers, expires_at, capture_epoch=None):
        try:
            while expires_at is None or self.now() < expires_at:
                await asyncio.sleep(ANNOUNCEMENT_POLL_SECONDS)
                try:
                    state = await self.api(room_path)
                except ApiError as error:
                    if error.status in (403, 404, 410):
                        break
                    if error.status not in (408, 429) and error.status < 500:
                        LOG.warning("Could not check the Discord watch message's stream. HTTP %d", error.status)
                        return
                except RuntimeError:
                    continue
                else:
                    if state.get("status") in ("stopped", "error", "offline"):
                        break
                    if capture_epoch is not None and state.get("capture_epoch") != capture_epoch:
                        break
            else:
                LOG.info("Discord watch message cleanup expired. Set DISCORD_BOT_TOKEN for longer streams")
                return
            await self.delete_message(url, headers)
        except asyncio.CancelledError:
            if self.api_handler is None:
                raise
            # Stopping the embedded server also ends its streams.
            await self.delete_message(url, headers)

    @staticmethod
    def watch_context(interaction):
        guild = interaction.get("guild_id") or "0"
        channel = interaction.get("channel_id") or (interaction.get("channel") or {}).get("id")
        if not all(isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value) for value in (guild, channel)):
            raise RuntimeError("Discord channel unavailable.")
        return guild, channel

    async def post_live(self, interaction, room, room_path, capture_epoch=None):
        guild, channel = self.watch_context(interaction)
        # Complete the private response before sending a public follow-up.
        await self.discord(interaction, {"content": "Stream live. Use `/stopstream` to stop.",
                                         "components": [], "embeds": []}, room_id=room)
        watch_id = f"watch:{room}:{guild}:{channel}"
        if capture_epoch is not None:
            watch_id += f":{capture_epoch}"
        announcement = {"content": "Stream live.", "flags": 0,
            "components": [{"type": 1, "components": [{"type": 2, "style": 1,
                "label": "Watch stream", "custom_id": watch_id}]}]}
        headers = None
        expires_at = None
        if self.bot_token and guild != "0":
            url = f"{DISCORD_API}/channels/{channel}/messages"
            headers = {"Authorization": f"Bot {self.bot_token}",
                       "User-Agent": f"DiscordBot (https://github.com/slash-proc/gameroom-server, {__version__})"}
            response = await self.transport.request("POST", url, headers=headers,
                                                    body={**announcement, "allowed_mentions": {"parse": []}})
            if 200 <= response.status < 300:
                message = response.body
            elif response.status in (401, 403, 404):
                LOG.warning("Discord channel post failed. HTTP %d. Using the interaction webhook", response.status)
                headers = None
            else:
                raise RuntimeError(f"Discord response failed ({response.status})")
        if headers is None:
            url = self.interaction_webhook(interaction) + "/messages"
            message = await self.discord(interaction, announcement, followup=True)
            expires_at = self.recent.get(interaction.get("id"), self.now() + 900)
        message_id = message.get("id") if isinstance(message, dict) else None
        if isinstance(message_id, str) and re.fullmatch(r"[0-9]+", message_id):
            task = asyncio.create_task(self.watch_announcement(room_path, f"{url}/{message_id}", headers, expires_at, capture_epoch))
            self.announcements.add(task)
            task.add_done_callback(self.announcements.discard)
        else:
            LOG.warning("Discord returned no watch message ID for cleanup")

    async def open_player(self, interaction, room, user_id, member, user, capture_epoch):
        guild, channel = self.watch_context(interaction)
        nickname = member.get("nick") or user.get("global_name") or user.get("username")
        request = {"room_id": room, "user_id": user_id, "guild_id": guild, "channel_id": channel, "nickname": nickname}
        if capture_epoch is not None:
            request["capture_epoch"] = int(capture_epoch)
        result = await self.api("/api/discord/watch", request)
        buttons = [{"type": 2, "style": 2, "label": "Watch stream", "custom_id": "watch_link_sent", "disabled": True}]
        if result.get("status") == "already_watching":
            content = "Already watching."
        else:
            content = ""
            link = result.get("watch_url", "")
            parsed = urlsplit(link)
            if parsed.scheme != "https" or not parsed.hostname:
                raise RuntimeError("The server returned a watch link without HTTPS.")
            buttons.append({"type": 2, "style": 5, "label": "Open player", "url": link})
        await self.discord(interaction, {"content": content, "components": [{"type": 1, "components": buttons}]}, room_id=room)

    async def start(self, interaction, owner, username=None):
        job = asyncio.current_task()
        guild = {"guild_id": interaction["guild_id"]} if interaction.get("guild_id") else {}
        request = {"user_id": owner, **guild}
        if isinstance(username, str) and username:
            request["username"] = username
        # Serialize starts so retries install their enrollment waiters in the
        # same order in which the server issues and revokes their tokens.
        async with self.start_locks.setdefault(owner, asyncio.Lock()):
            response = await self.api("/api/discord/stream", request)
            previous = self.enrolling.pop(owner, None)
            if previous is not None and previous is not job:
                previous.cancel()
            if response.get("status") == "enrollment_required":
                self.enrolling[owner] = job

        if response.get("status") == "enrollment_required":
            try:
                address = response.get("server_url")
                parsed = urlsplit(address if isinstance(address, str) else "")
                if parsed.scheme != "https" or not parsed.hostname:
                    raise RuntimeError("Presenter server URL is unavailable.")
                enrollment_action = "Enter"
                if response.get("can_reconnect"):
                    enrollment_action = "Select **Connect** to use your saved profile. To enroll again, enter"
                fields = "**Server URL** and **Token**" if response.get("name_locked") else "**Server URL**, **Token**, and **Name**"
                instructions = (
                    f"In **Gameroom**, open **Stream → Relay**. {enrollment_action} the {fields}, then select **Connect**. "
                    "Set a stream password if prompted, then select **Start stream**.\n\n"
                    f'**Server URL**\n```\n{address}\n```\n'
                    f'**Token**\n```\n{response["enrollment_token"]}\n```\n'
                    f'The one-use token expires <t:{response["expires_at"]}:R>.'
                )
                await self.discord(interaction, {"content": instructions,
                                                 "components": [], "embeds": []})
                connected = False
                room = None
                live = None
                enrollment = {"user_id": owner, **guild, "enrollment_id": response["enrollment_id"]}
                try:
                    async with asyncio.timeout(600):
                        for _ in range(600):
                            state = await self.api("/api/discord/enrollment-status", enrollment)
                            if room is not None and state.get("room_id") != room:
                                return
                            if state.get("status") == "live" and isinstance(state.get("room_id"), str):
                                live = state
                                break
                            if connected and state.get("connected") is False:
                                if room is None:
                                    await self.delete_message(self.interaction_webhook(interaction) + "/messages/@original")
                                return
                            connected = connected or state.get("connected") is True
                            if room is None and isinstance(state.get("room_id"), str):
                                room = state["room_id"]
                                self.track_room_reply(room, interaction)
                            await self.pause(1)
                except TimeoutError:
                    pass
                if live is not None:
                    room = live["room_id"]
                    await self.post_live(interaction, room, self.room_path(room, owner), live.get("capture_epoch"))
                    return
                message = ("No video arrived. Run `/stream` to start from Discord."
                           if connected else "Enrollment timed out. Run `/stream` again for a new token.")
                await self.discord(interaction, {"content": message}, room_id=room)
            finally:
                if self.enrolling.get(owner) is job:
                    self.enrolling.pop(owner)
            return
        room = response.get("room_id")
        if not isinstance(room, str) or not room:
            raise RuntimeError("The server did not return a stream room.")
        room_path = self.room_path(room, owner)
        capture_epoch = response.get("capture_epoch")
        try:
            async with asyncio.timeout(60):
                for _ in range(60):
                    state = await self.api(room_path)
                    if capture_epoch is not None and state.get("capture_epoch") != capture_epoch:
                        raise RuntimeError("The stream stopped before video arrived.")
                    if state.get("status") == "live":
                        await self.post_live(interaction, room, room_path, state.get("capture_epoch"))
                        return
                    if state.get("status") in ("error", "stopped", "offline"):
                        raise RuntimeError(str(state.get("error") or "The relay stopped before video arrived."))
                    await self.pause(1)
        except TimeoutError:
            pass
        except (ApiError, RuntimeError) as error:
            await self.report_error(interaction, error, room)
            return
        await self.report_error(interaction,
                                RuntimeError("The relay has not produced video after 60 seconds. Check the client, then run /stream again."),
                                room)

    @staticmethod
    def room_path(room, owner):
        return f"/api/rooms/{quote(room, safe='')}?user_id={quote(owner, safe='')}"

    async def handle(self, interaction):
        self.cleanup()
        if interaction.get("type") == 1:
            return {"type": 1}
        if interaction.get("application_id") != self.application_id:
            return ephemeral("This interaction belongs to another application.")
        member = interaction.get("member") or {}
        user = member.get("user") or interaction.get("user") or {}
        owner = user.get("id")
        if not isinstance(owner, str) or not owner:
            return ephemeral("A Discord account is required.")
        identifier = interaction.get("id")
        if not isinstance(identifier, str) or not identifier:
            return ephemeral("A Discord interaction ID is required.")
        if identifier in self.recent:
            return ephemeral("This request has already been handled.")
        self.recent[identifier] = self.now() + 900
        data = interaction.get("data") or {}
        if interaction.get("type") == 3:
            watch = re.fullmatch(r"watch:([A-Za-z0-9_-]{1,32}):([0-9]{1,20}):([0-9]{1,20})(?::([0-9]{1,10}))?",
                                 str(data.get("custom_id", "")))
            if watch:
                room, guild, channel, capture_epoch = watch.groups()
                try:
                    context = self.watch_context(interaction)
                except RuntimeError:
                    return ephemeral("Discord channel unavailable.")
                if context != (guild, channel):
                    return ephemeral("Open the watch button in its original channel.")
                self.background(interaction, lambda: self.open_player(interaction, room, owner, member, user, capture_epoch))
                return {"type": 5, "data": {"flags": 64}}
        if interaction.get("type") == 2:
            if data.get("name") == "stream":
                self.background(interaction, lambda: self.start(interaction, owner, user.get("username")))
            elif data.get("name") == "linkrelay":
                code = next((option.get("value") for option in data.get("options", []) if option.get("name") == "code"), None)
                if not isinstance(code, str) or not code or len(code) > 128:
                    return ephemeral("Enter the one-time link code from your Gameroom client.")
                async def link():
                    await self.api("/api/discord/link", {"user_id": owner, "code": code})
                    await self.discord(interaction, {"content": "Presenter linked. Use `/stream` to start."})
                self.background(interaction, link)
            elif data.get("name") == "stopstream":
                async def stop():
                    result = await self.api("/api/discord/stop", {"user_id": owner})
                    await self.discord(interaction, {"content": "Stream stopped."}, room_id=result.get("room_id"))
                self.background(interaction, stop)
            else:
                return ephemeral("Unknown command.")
            return {"type": 5, "data": {"flags": 64}}
        return ephemeral("Set stream settings in Gameroom.")
