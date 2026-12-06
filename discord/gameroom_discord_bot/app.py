"""Discord command flow; all relay ownership is also checked by the server."""
import asyncio
import logging
import time
from urllib.parse import quote, urlsplit
from weakref import WeakValueDictionary


LOG = logging.getLogger(__name__)


def ephemeral(content):
    return {"type": 4, "data": {"content": content, "flags": 64, "allowed_mentions": {"parse": []}}}


class ApiError(Exception):
    def __init__(self, status, body):
        self.status, self.body = status, body
        super().__init__(body.get("message") or body.get("error") or "Server request failed")


class GameroomBot:
    def __init__(self, server, token, application_id, transport, *, api_handler=None, pause=asyncio.sleep, now=time.time):
        self.server = server.rstrip("/")
        self.token, self.application_id, self.transport = token, application_id, transport
        self.pause, self.now = pause, now
        self.api_handler = api_handler
        self.recent, self.jobs = {}, set()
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

    async def discord(self, interaction, data, *, followup=False):
        token = quote(str(interaction.get("token", "")), safe="")
        base = f"https://discord.com/api/v10/webhooks/{self.application_id}/{token}"
        url = base + ("?wait=true" if followup else "/messages/@original")
        response = await self.transport.request("POST" if followup else "PATCH", url,
            headers={"Content-Type": "application/json"}, body={**data, "allowed_mentions": {"parse": []}})
        if not 200 <= response.status < 300:
            raise RuntimeError(f"Discord response failed ({response.status})")

    def background(self, interaction, operation):
        async def run():
            await asyncio.sleep(0)
            try:
                await operation()
            except Exception as error:
                try:
                    await self.discord(interaction, {"content": f"Could not complete the request: {str(error)[:1000]}", "embeds": [], "components": []})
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
        jobs = tuple(self.jobs)
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        self.jobs.difference_update(jobs)

    async def post_live(self, interaction, link):
        parsed = urlsplit(link)
        if parsed.scheme != "https" or not parsed.hostname:
            raise RuntimeError("The server returned a watch link without HTTPS.")
        # Complete the private response before sending a public follow-up.
        await self.discord(interaction, {"content": "Stream live. Use `/stopstream` to stop.",
                                         "components": [], "embeds": []})
        await self.discord(interaction, {"content": "Stream live.", "flags": 0,
            "components": [{"type": 1, "components": [{"type": 2, "style": 5,
                                                      "label": "Watch stream", "url": link}]}]}, followup=True)

    async def start(self, interaction, owner):
        job = asyncio.current_task()
        guild = {"guild_id": interaction["guild_id"]} if interaction.get("guild_id") else {}
        # Serialize starts so retries install their enrollment waiters in the
        # same order in which the server issues and revokes their tokens.
        async with self.start_locks.setdefault(owner, asyncio.Lock()):
            response = await self.api("/api/discord/stream", {"user_id": owner, **guild})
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
                instructions = (
                    f"In **Gameroom**, open **Stream → Relay**. {enrollment_action} the **Server URL**, **Token**, "
                    "and **Name**, then select **Connect**. "
                    "Set a stream password if prompted, then select **Start stream**.\n\n"
                    f'**Server URL**\n```\n{address}\n```\n'
                    f'**Token**\n```\n{response["enrollment_token"]}\n```\n'
                    f'The one-use token expires <t:{response["expires_at"]}:R>.'
                )
                await self.discord(interaction, {"content": instructions,
                                                 "components": [], "embeds": []})
                connected = False
                live_link = None
                enrollment = {"user_id": owner, **guild, "enrollment_id": response["enrollment_id"]}
                try:
                    async with asyncio.timeout(600):
                        for _ in range(600):
                            state = await self.api("/api/discord/enrollment-status", enrollment)
                            link = state.get("watch_url")
                            if state.get("status") == "live" and isinstance(link, str):
                                live_link = link
                                break
                            connected = connected or state.get("connected") is True
                            await self.pause(1)
                except TimeoutError:
                    pass
                if live_link is not None:
                    await self.post_live(interaction, live_link)
                    return
                message = ("No video arrived. Run `/stream` to start from Discord."
                           if connected else "Enrollment timed out. Run `/stream` again for a new token.")
                await self.discord(interaction, {"content": message})
            finally:
                if self.enrolling.get(owner) is job:
                    self.enrolling.pop(owner)
            return
        room = response.get("room_id")
        if not isinstance(room, str) or not room:
            raise RuntimeError("The server did not return a stream room.")
        try:
            async with asyncio.timeout(60):
                for _ in range(60):
                    state = await self.api(f"/api/rooms/{quote(room, safe='')}?user_id={quote(owner, safe='')}")
                    if state.get("status") == "live" and isinstance(state.get("watch_url"), str):
                        await self.post_live(interaction, state["watch_url"])
                        return
                    if state.get("status") in ("error", "stopped", "offline"):
                        raise RuntimeError(str(state.get("error") or "The relay stopped before video arrived."))
                    await self.pause(1)
        except TimeoutError:
            pass
        raise RuntimeError("The relay has not produced video after 60 seconds. Check the client, then run /stream again.")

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
        if interaction.get("type") == 2:
            if data.get("name") == "stream":
                self.background(interaction, lambda: self.start(interaction, owner))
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
                    await self.api("/api/discord/stop", {"user_id": owner})
                    await self.discord(interaction, {"content": "Stream stopped. Viewing link revoked."})
                self.background(interaction, stop)
            else:
                return ephemeral("Unknown command.")
            return {"type": 5, "data": {"flags": 64}}
        return ephemeral("Set stream settings in Gameroom.")
