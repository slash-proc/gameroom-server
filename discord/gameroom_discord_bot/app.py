"""Discord command flow; all relay ownership is also checked by the server."""
import asyncio
from dataclasses import dataclass
from decimal import Decimal, DecimalException
import logging
import re
import secrets
import time
from urllib.parse import quote, urlsplit


DEFAULTS = {"width": 3840, "height": 2160, "fps": 120, "bitrate": 60000, "codec": "av1"}
COLOR = 0x8B7BFF
LOG = logging.getLogger(__name__)


def ephemeral(content):
    return {"type": 4, "data": {"content": content, "flags": 64, "allowed_mentions": {"parse": []}}}


def button(label, identifier, style=2):
    return {"type": 2, "style": style, "label": label, "custom_id": identifier}


@dataclass
class Setup:
    owner: str
    settings: dict
    expires: float
    save: bool = False


class ApiError(Exception):
    def __init__(self, status, body):
        self.status, self.body = status, body
        super().__init__(body.get("message") or body.get("error") or "Server request failed")


class GameroomBot:
    def __init__(self, server, token, application_id, transport, *, api_handler=None, activity_handler=None, pause=asyncio.sleep, now=time.time):
        self.server = server.rstrip("/")
        self.token, self.application_id, self.transport = token, application_id, transport
        self.pause, self.now = pause, now
        self.api_handler = api_handler
        self.activity_handler = activity_handler
        self.sessions, self.recent, self.jobs = {}, {}, set()
        self.enrolling = set()

    def cleanup(self):
        now = self.now()
        self.sessions = {key: value for key, value in self.sessions.items() if value.expires >= now}
        self.recent = {key: expires for key, expires in self.recent.items() if expires >= now}

    async def api(self, path, body=None):
        if self.api_handler is not None:
            # Embedded hosts supply their own control service; Discord replies
            # continue through the outgoing HTTPS transport below.
            response = await self.api_handler(path, body)
        else:
            response = await self.transport.request("GET" if body is None else "POST", self.server + path,
                headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}, body=body)
        if not 200 <= response.status < 300:
            raise ApiError(response.status, response.body)
        return response.body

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

    def setup_card(self, identifier, session):
        settings = session.settings
        return {"content": "", "embeds": [{"color": COLOR, "title": "Stream settings",
            "fields": [
                {"name": "Resolution", "value": f'{settings["width"]} × {settings["height"]}', "inline": True},
                {"name": "Frame rate", "value": f'{settings["fps"]} fps', "inline": True},
                {"name": "Bitrate", "value": f'{settings["bitrate"] / 1000:g} Mbps', "inline": True},
                {"name": "Codec", "value": settings["codec"].upper(), "inline": True},
                {"name": "Save settings", "value": "Yes" if session.save else "No", "inline": True}]}],
            "components": [{"type": 1, "components": [button("Configure", f"configure:{identifier}"),
                button("✓ Save settings" if session.save else "Save settings", f"save:{identifier}", 1 if session.save else 2),
                button("Start stream", f"start:{identifier}", 3)]}]}

    def modal(self, identifier, session):
        def field(name, label, value):
            return {"type": 1, "components": [{"type": 4, "custom_id": name, "label": label, "style": 1,
                                               "value": value, "required": True, "max_length": 40}]}
        settings = session.settings
        return {"type": 9, "data": {"custom_id": f"options:{identifier}", "title": "Stream settings", "components": [
            field("resolution", "Resolution (width x height)", f'{settings["width"]}x{settings["height"]}'),
            field("fps", "Frames per second (1–240)", str(settings["fps"])),
            field("bitrate", "Bitrate in Mbps (1–300)", f'{settings["bitrate"] / 1000:g}'),
            field("codec", "Codec: AV1, HEVC, or H264", settings["codec"].upper())]}}

    async def start(self, interaction, owner, options=None):
        if owner in self.enrolling:
            await self.discord(interaction, {"content": "Enrollment is in progress. Enter the token from the previous command in Gameroom, then connect."})
            return
        self.enrolling.add(owner)
        try:
            guild = {"guild_id": interaction["guild_id"]} if interaction.get("guild_id") else {}
            response = await self.api("/api/discord/stream", {"user_id": owner, **guild, **(options or {})})
        except ApiError as error:
            self.enrolling.discard(owner)
            if error.status == 409 and error.body.get("error") == "settings_required":
                identifier = secrets.token_hex(16)
                suggested = error.body.get("settings")
                session = Setup(owner, {**DEFAULTS, **(suggested if isinstance(suggested, dict) else {})}, self.now() + 600)
                self.sessions[identifier] = session
                await self.discord(interaction, self.setup_card(identifier, session))
                return
            raise
        except BaseException:
            self.enrolling.discard(owner)
            raise
        if response.get("status") == "enrollment_required":
            try:
                address = response.get("server_url") or self.server
                await self.discord(interaction, {"content": f'Presenter enrollment\nServer: {address}\nEnrollment token:\n```\n{response["enrollment_token"]}\n```\nOne use. Expires <t:{response["expires_at"]}:R>. Enter it in Gameroom, enroll, then connect. Stream setup will continue automatically.',
                                                  "components": [], "embeds": []})
                async with asyncio.timeout(300):
                    for _ in range(300):
                        state = await self.api("/api/discord/enrollment-status", {"user_id": owner, "guild_id": interaction.get("guild_id")})
                        if state.get("connected"):
                            self.enrolling.discard(owner)
                            await self.start(interaction, owner, options)
                            return
                        await self.pause(1)
                await self.discord(interaction, {"content": "Presenter not connected. Connect it, then run `/startstream`."})
            except TimeoutError:
                await self.discord(interaction, {"content": "Presenter not connected. Connect it, then run `/startstream`."})
            finally:
                self.enrolling.discard(owner)
            return
        self.enrolling.discard(owner)
        room = response.get("room_id")
        if not isinstance(room, str) or not room:
            raise RuntimeError("The server did not return a stream room.")
        await self.discord(interaction, {"content": "Stream starting", "components": [], "embeds": []})
        try:
            async with asyncio.timeout(60):
                for _ in range(60):
                    state = await self.api(f"/api/rooms/{quote(room, safe='')}?user_id={quote(owner, safe='')}")
                    if state.get("status") == "live" and isinstance(state.get("watch_url"), str):
                        link = state["watch_url"]
                        parsed = urlsplit(link)
                        if parsed.scheme != "https" or not parsed.hostname:
                            raise RuntimeError("The server returned a watch link without HTTPS.")
                        controls = [{"type": 2, "style": 5, "label": "Watch in browser", "url": link}]
                        if self.activity_handler is not None:
                            if interaction.get("guild_id") and interaction.get("channel_id"):
                                await self.activity_handler({"action": "publish", "room_id": room,
                                    "guild_id": interaction["guild_id"], "channel_id": interaction["channel_id"]})
                            controls.append(button("Watch in Discord", f"activity:{room}", 1))
                        await self.discord(interaction, {"content": "The stream is live.", "embeds": [{"color": COLOR,
                            "title": "Gameroom stream", "description": f"[Open player]({link})\nAnyone with this link can watch until the stream ends."}],
                            "components": [{"type": 1, "components": controls}]}, followup=True)
                        await self.discord(interaction, {"content": "Stream live. Use `/stopstream` to stop.", "components": [], "embeds": []})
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
            def value(name):
                return next((option.get("value") for option in data.get("options", []) if option.get("name") == name), None)
            if data.get("name") in ("stream", "startstream"):
                preset = value("preset")
                if preset is not None and (not isinstance(preset, str) or len(preset) > 100):
                    return ephemeral("Choose a preset name from your Gameroom client.")
                self.background(interaction, lambda: self.start(interaction, owner, {"preset": preset} if preset else {}))
            elif data.get("name") == "linkrelay":
                code = value("code")
                if not isinstance(code, str) or not code or len(code) > 128:
                    return ephemeral("Enter the one-time link code from your Gameroom client.")
                async def link():
                    await self.api("/api/discord/link", {"user_id": owner, "code": code})
                    await self.discord(interaction, {"content": "Presenter linked. Use `/startstream` to start."})
                self.background(interaction, link)
            elif data.get("name") == "stopstream":
                async def stop():
                    await self.api("/api/discord/stop", {"user_id": owner})
                    await self.discord(interaction, {"content": "Stream stopped. Viewing link revoked."})
                self.background(interaction, stop)
            else:
                return ephemeral("Unknown command.")
            return {"type": 5, "data": {"flags": 64}}
        action, _, identifier = str(data.get("custom_id", "")).partition(":")
        if interaction.get("type") == 3 and action == "activity":
            if self.activity_handler is None:
                return ephemeral("Discord Activity is unavailable on this server.")
            result = await self.activity_handler({"action": "launch", "room_id": identifier,
                                                "guild_id": interaction.get("guild_id"), "channel_id": interaction.get("channel_id")})
            if result.status != 200:
                return ephemeral(result.body.get("message", "Discord Activity is unavailable."))
            return {"type": 12}
        session = self.sessions.get(identifier)
        if session is None or session.expires < self.now():
            return ephemeral("This setup has expired. Run `/stream` again.")
        if session.owner != owner:
            return ephemeral("These controls belong to another account.")
        if interaction.get("type") == 3 and action == "configure":
            return self.modal(identifier, session)
        if interaction.get("type") == 3 and action == "save":
            session.save = not session.save
            return {"type": 7, "data": self.setup_card(identifier, session)}
        if interaction.get("type") == 3 and action == "start":
            del self.sessions[identifier]
            self.background(interaction, lambda: self.start(interaction, owner, {"settings": session.settings, "save_settings": session.save}))
            return {"type": 5, "data": {"flags": 64}}
        if interaction.get("type") == 5 and action == "options":
            fields = {field.get("custom_id"): field.get("value") for row in data.get("components", []) for field in row.get("components", [])}
            try:
                dimensions = re.fullmatch(r"\s*(\d{1,4})\s*[x×]\s*(\d{1,4})\s*", str(fields.get("resolution", "")), re.IGNORECASE)
                fps = Decimal(str(fields.get("fps", "")))
                bitrate = Decimal(str(fields.get("bitrate", ""))) * 1000
                codec = re.sub(r"[^a-z0-9]", "", str(fields.get("codec", "")).lower())
                valid = (dimensions is not None and 1 <= int(dimensions[1]) <= 8192 and 1 <= int(dimensions[2]) <= 8192
                         and fps.is_finite() and fps == fps.to_integral_value() and 1 <= fps <= 240
                         and bitrate.is_finite() and bitrate == bitrate.to_integral_value() and 1000 <= bitrate <= 300000
                         and codec in ("h264", "hevc", "av1"))
            except (DecimalException, ValueError):
                valid = False
            if not valid:
                return ephemeral("Use a resolution up to 8192×8192, 1–240 fps, 1–300 Mbps, and AV1, HEVC, or H264. Your previous setup is still available.")
            session.settings = {**session.settings, "width": int(dimensions[1]), "height": int(dimensions[2]), "fps": int(fps), "bitrate": int(bitrate), "codec": codec}
            return {"type": 7, "data": self.setup_card(identifier, session)}
        return ephemeral("Unknown control.")
