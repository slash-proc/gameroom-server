"""Discord command flow; all relay ownership is also checked by the server."""
import asyncio
from datetime import datetime, timezone
import logging
import re
import time
from urllib.parse import quote, urlsplit

from . import __version__
from .channels import eligible_guild


LOG = logging.getLogger(__name__)
DISCORD_API = "https://discord.com/api/v10"
ANNOUNCEMENT_POLL_SECONDS = 2
PAIRING_REPLY_POLL_SECONDS = 5
PAIRING_REPLY_STATUS = {
    "paired": "Presenter paired.",
    "expired": "Pairing token expired. Run `/gameroom` for a new token.",
    "invalidated": "Pairing token invalidated. Run `/gameroom` for a new token.",
}


def ephemeral(content):
    return {"type": 4, "data": {"content": content, "flags": 64, "allowed_mentions": {"parse": []}}}


class ApiError(Exception):
    def __init__(self, status, body):
        self.status, self.body = status, body
        super().__init__(body.get("message") or body.get("error") or "Server request failed")


class GameroomBot:
    def __init__(self, server, token, application_id, transport, *, api_handler=None, bot_token="", now=time.time):
        self.server = server.rstrip("/")
        self.token, self.application_id, self.transport = token, application_id, transport
        self.now = now
        self.api_handler = api_handler
        self.bot_token = bot_token
        self.recent, self.jobs = {}, set()
        self.announcements = set()
        self.room_replies, self.reply_watchers = {}, set()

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

    async def discord(self, interaction, data, *, room_id=None, invite_id=None, watch_custom_id=None):
        url = self.interaction_webhook(interaction) + "/messages/@original"
        response = await self.transport.request("PATCH", url,
            headers={"Content-Type": "application/json"}, body={**data, "allowed_mentions": {"parse": []}})
        if not 200 <= response.status < 300:
            raise RuntimeError(f"Discord response failed ({response.status})")
        if room_id:
            self.track_room_reply(room_id, interaction, invite_id=invite_id, watch_custom_id=watch_custom_id)
        return response.body

    async def report_error(self, interaction, error, room_id=None):
        if isinstance(error, ApiError) and error.status == 404 and error.body.get("error") == "room_not_found":
            await self.delete_message(self.interaction_webhook(interaction) + "/messages/@original")
            return
        await self.discord(interaction, {"content": str(error)[:1000],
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

    def track_room_reply(self, room_id, interaction, *, invite_id=None, watch_custom_id=None):
        expires_at = self.recent.get(interaction.get("id"), self.now() + 900)
        if expires_at <= self.now():
            return
        if room_id not in self.room_replies:
            replies = self.room_replies[room_id] = {}
            task = asyncio.create_task(self.watch_room_replies(room_id, replies))
            self.reply_watchers.add(task)
            task.add_done_callback(self.reply_watchers.discard)
        url = self.interaction_webhook(interaction) + "/messages/@original"
        self.room_replies[room_id][url] = {
            "expires_at": expires_at,
            "invite_id": invite_id,
            "watch_custom_id": watch_custom_id,
        }

    async def watch_room_replies(self, room_id, replies):
        try:
            while True:
                await asyncio.sleep(ANNOUNCEMENT_POLL_SECONDS)
                now = self.now()
                for url, entry in tuple(replies.items()):
                    if entry["expires_at"] <= now:
                        del replies[url]
                if not replies:
                    return
                try:
                    invite_ids = [entry["invite_id"] for entry in replies.values() if entry["invite_id"]]
                    status = await self.api("/api/discord/room-status", {
                        "room_id": room_id, "invite_ids": invite_ids,
                    })
                    if isinstance(status.get("pending_invites"), list):
                        pending = set(status["pending_invites"])
                        for url, entry in tuple(replies.items()):
                            if entry["invite_id"] and entry["invite_id"] not in pending:
                                entry["invite_id"] = None
                                if entry["watch_custom_id"]:
                                    await self.transport.request("PATCH", url,
                                        headers={"Content-Type": "application/json"},
                                        body={
                                            "content": "",
                                            "components": [{"type": 1, "components": [{
                                                "type": 2, "style": 1, "label": "Watch stream",
                                                "custom_id": entry["watch_custom_id"],
                                            }]}],
                                            "allowed_mentions": {"parse": []},
                                        })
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
        for url, entry in replies.items():
            if entry["expires_at"] > self.now():
                await self.delete_message(url)

    @staticmethod
    def watch_context(interaction):
        guild = interaction.get("guild_id") or "0"
        channel = interaction.get("channel_id") or (interaction.get("channel") or {}).get("id")
        if not all(isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value) for value in (guild, channel)):
            raise RuntimeError("Discord channel unavailable.")
        return guild, channel

    def bot_headers(self):
        return {"Authorization": f"Bot {self.bot_token}",
                "User-Agent": f"DiscordBot (https://github.com/slash-proc/gameroom-server, {__version__})"}

    async def eligible_channels(self, user_id, guild_ids, destination_guild=None):
        if not self.bot_token or (destination_guild and destination_guild not in guild_ids):
            return []
        headers = self.bot_headers()

        async def fetch(path):
            response = await self.transport.request("GET", DISCORD_API + path, headers=headers)
            if response.status in (403, 404):
                return None
            if response.status != 200:
                raise RuntimeError(f"Unable to check Discord channel permissions ({response.status})")
            return response.body

        bot = await fetch("/users/@me")
        if not isinstance(bot, dict) or not re.fullmatch(r"[0-9]{1,20}", str(bot.get("id", ""))):
            return []
        selected = [destination_guild] if destination_guild else sorted(guild_ids)
        guilds = await asyncio.gather(*(eligible_guild(fetch, guild, user_id, bot["id"]) for guild in selected))
        return sorted((guild for guild in guilds if guild is not None), key=lambda guild: guild["name"].casefold())

    def track_announcement(self, operation):
        task = asyncio.create_task(operation)
        self.announcements.add(task)
        task.add_done_callback(self.announcements.discard)

    async def announce(self, room_id, capture_epoch, destination, end):
        guild, channel = destination["guild_id"], destination["channel_id"]
        url, headers = f"{DISCORD_API}/channels/{channel}/messages", self.bot_headers()
        response = await self.transport.request("POST", url, headers=headers, body={
            "content": "Stream live.",
            "allowed_mentions": {"parse": []},
            "components": [{"type": 1, "components": [{
                "type": 2, "style": 1, "label": "Watch stream",
                "custom_id": f"watch:{room_id}:{guild}:{channel}:{capture_epoch}",
            }]}],
        })
        result = response.body
        message_id = result.get("id") if isinstance(result, dict) else None
        if not 200 <= response.status < 300 or not isinstance(message_id, str) or not message_id.isdecimal():
            LOG.warning("Could not post the Discord watch message. HTTP %d", response.status)
            raise RuntimeError("Announcement channel unavailable")
        try:
            await end.wait()
        finally:
            await self.delete_message(f"{url}/{message_id}", headers)

    async def open_player(self, interaction, room, user_id, member, user, capture_epoch):
        guild, channel = self.watch_context(interaction)
        nickname = member.get("nick") or user.get("global_name") or user.get("username")
        request = {"room_id": room, "user_id": user_id, "guild_id": guild, "channel_id": channel, "nickname": nickname}
        if capture_epoch is not None:
            request["capture_epoch"] = int(capture_epoch)
        result = await self.api("/api/discord/watch", request)
        buttons = [{"type": 2, "style": 2, "label": "Watch stream", "custom_id": "watch_link_sent", "disabled": True}]
        invite_id = None
        if result.get("status") == "already_watching":
            content = "Already watching."
        else:
            content = ""
            link = result.get("watch_url", "")
            parsed = urlsplit(link)
            if parsed.scheme != "https" or not parsed.hostname:
                raise RuntimeError("The server returned a watch link without HTTPS.")
            buttons.append({"type": 2, "style": 5, "label": "Open player", "url": link})
            invite_id = result.get("invite_id")
        watch_custom_id = f"watch:{room}:{guild}:{channel}:{capture_epoch}"
        await self.discord(
            interaction,
            {"content": content, "components": [{"type": 1, "components": buttons}]},
            room_id=room,
            invite_id=invite_id,
            watch_custom_id=watch_custom_id if invite_id else None,
        )

    async def pairing(self, interaction, owner, username, replace=None, *, add=False):
        guild, channel = self.watch_context(interaction)
        request = {"user_id": owner, "guild_id": guild, "channel_id": channel, "username": username}
        if replace is not None:
            request["replace_device_id"] = replace
        if add:
            request["add"] = True
        response = await self.api("/api/discord/pairing", request)
        if response["status"] == "paired":
            devices = response.get("devices")
            if devices is None:
                devices = [response]
            components = []
            for device in devices[:4]:
                state = "Connected" if device["connected"] else "Offline"
                expires = datetime.fromtimestamp(device["expires_at"], tz=timezone.utc).strftime("%Y-%m-%d")
                components.append({"type": 1, "components": [
                    {"type": 2, "style": 2, "label": device["name"][:80],
                     "custom_id": f'name:{device["device_id"]}', "disabled": True},
                    {"type": 2, "style": 2, "label": state,
                     "custom_id": f'status:{device["device_id"]}', "disabled": True},
                    {"type": 2, "style": 2, "label": "Pair again",
                     "custom_id": f'pair:{owner}:{device["device_id"]}'},
                    {"type": 2, "style": 4, "label": "Remove pairing",
                     "custom_id": f'unpair:{owner}:{device["device_id"]}'},
                    {"type": 2, "style": 2, "label": f"Expires {expires}",
                     "custom_id": f'expires:{device["device_id"]}', "disabled": True},
                ]})
            if len(components) < 5:
                components.append({"type": 1, "components": [
                    {"type": 2, "style": 1, "label": "Add computer",
                     "custom_id": f"add:{owner}"},
                ]})
            await self.discord(interaction, {
                "content": "",
                "components": components,
                "embeds": [],
            })
            return
        address = response["server_url"]
        parsed = urlsplit(address)
        if parsed.scheme != "https" or not parsed.hostname:
            raise RuntimeError("Presenter server URL is unavailable.")
        await self.discord(interaction, {
            "content": (
                "In **Gameroom**, select **Add server**. Enter the **Server URL** and **Token**, then select **Connect**.\n\n"
                f'**Server URL**\n```\n{address}\n```\n'
                f'**Token**\n```\n{response["enrollment_token"]}\n```\n'
                f'The one-use token expires <t:{response["expires_at"]}:R>.'
            ),
            "components": [], "embeds": [],
        })
        enrollment = {"user_id": owner, "guild_id": guild, "enrollment_id": response["enrollment_id"]}
        task = asyncio.create_task(self.watch_pairing_reply(interaction, enrollment, response["expires_at"]))
        self.reply_watchers.add(task)
        task.add_done_callback(self.reply_watchers.discard)

    async def remove_pairing(self, interaction, owner, device_id):
        guild, channel = self.watch_context(interaction)
        await self.api("/api/discord/unpair", {
            "user_id": owner,
            "guild_id": guild,
            "channel_id": channel,
            "device_id": device_id,
        })
        await self.discord(interaction, {
            "content": "Pairing removed.",
            "components": [],
            "embeds": [],
        })

    async def watch_pairing_reply(self, interaction, enrollment, expires_at):
        deadline = self.recent.get(interaction["id"], 0)
        content = None
        while self.now() < deadline:
            try:
                if content is None:
                    state = await self.api("/api/discord/enrollment-status", enrollment)
                    content = PAIRING_REPLY_STATUS.get(state.get("status"))
                if content is not None:
                    await self.discord(interaction, {"content": content, "components": [], "embeds": []})
                    return
            except (ApiError, RuntimeError):
                # Retry temporary server and Discord failures while the reply is editable.
                pass
            now = self.now()
            next_check = min(deadline, now + PAIRING_REPLY_POLL_SECONDS)
            if content is None and now < expires_at:
                next_check = min(next_check, expires_at)
            await asyncio.sleep(max(0, next_check - now))
        LOG.warning("Discord pairing reply could not be updated before its interaction expired")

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
            custom_id = str(data.get("custom_id", ""))
            pair = re.fullmatch(r"pair:([0-9]{1,20}):([a-f0-9]{32})", custom_id)
            if pair:
                original_owner, replace = pair.groups()
                if original_owner != owner:
                    return ephemeral("Run /gameroom to manage your presenter.")
                self.background(interaction, lambda: self.pairing(interaction, owner, user.get("username"), replace))
                return {"type": 5, "data": {"flags": 64}}
            unpair = re.fullmatch(r"unpair:([0-9]{1,20}):([a-f0-9]{32})", custom_id)
            if unpair:
                original_owner, device_id = unpair.groups()
                if original_owner != owner:
                    return ephemeral("Run /gameroom to manage your presenter.")
                self.background(interaction, lambda: self.remove_pairing(interaction, owner, device_id))
                return {"type": 5, "data": {"flags": 64}}
            add = re.fullmatch(r"add:([0-9]{1,20})", custom_id)
            if add:
                (original_owner,) = add.groups()
                if original_owner != owner:
                    return ephemeral("Run /gameroom to manage your presenter.")
                self.background(interaction, lambda: self.pairing(interaction, owner, user.get("username"), add=True))
                return {"type": 5, "data": {"flags": 64}}
            watch = re.fullmatch(r"watch:([A-Za-z0-9_-]{1,32}):([0-9]{1,20}):([0-9]{1,20}):([0-9]{1,10})",
                                 custom_id)
            if watch:
                room, guild, channel, capture_epoch = watch.groups()
                try:
                    context = self.watch_context(interaction)
                except RuntimeError:
                    return ephemeral("Discord channel unavailable.")
                if context != (guild, channel):
                    return ephemeral("Open the watch button in its original channel.")
                self.background(interaction, lambda: self.open_player(interaction, room, owner, member, user, capture_epoch))
                if (interaction.get("message") or {}).get("flags", 0) & 64:
                    return {"type": 6}
                return {"type": 5, "data": {"flags": 64}}
        if interaction.get("type") == 2 and data.get("name") == "gameroom":
            self.background(interaction, lambda: self.pairing(interaction, owner, user.get("username")))
            return {"type": 5, "data": {"flags": 64}}
        return ephemeral("Use /gameroom to pair your presenter.")
