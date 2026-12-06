"""Publish the command definitions shipped with this Gameroom instance."""
import logging

from . import __version__
from .commands import COMMANDS


LOG = logging.getLogger(__name__)
DISCORD_METADATA = {"id", "application_id", "guild_id", "version", "name_localized", "description_localized"}
COMMAND_DEFAULTS = {
    "options": [],
    "choices": [],
    "required": False,
    "autocomplete": False,
    "default_member_permissions": None,
    "default_permission": True,
    "dm_permission": True,
    "nsfw": False,
    "integration_types": [0],
    "contexts": None,
    "name_localizations": None,
    "description_localizations": None,
}


def command_request(application, token, guild):
    base = f"https://discord.com/api/v10/applications/{application}"
    if guild:
        base += f"/guilds/{guild}"
    return base + "/commands", {
        "Authorization": f"Bot {token}",
        "Content-Type": "application/json",
        "User-Agent": f"DiscordBot (https://github.com/slash-proc/gameroom-server, {__version__})",
    }


def command_fields(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("name"), str):
        raise ValueError("Invalid Discord command list")
    result = {}
    for key, value in payload.items():
        if key in DISCORD_METADATA or (key in COMMAND_DEFAULTS and value == COMMAND_DEFAULTS[key]):
            continue
        if key in ("options", "choices"):
            if not isinstance(value, list):
                raise ValueError("Invalid Discord command options")
            value = [command_fields(item) for item in value]
        result[key] = value
    return result


def command_schema(commands):
    if not isinstance(commands, list):
        raise ValueError("Invalid Discord command list")
    definitions = [{"type": 1, **command_fields(command)} for command in commands]
    return sorted(definitions, key=lambda command: command["name"])


async def sync_guild_commands(transport, application, token, guilds):
    expected = command_schema(COMMANDS)
    LOG.info("Checking Discord commands for application %s across %d configured servers", application, len(guilds))
    for guild in sorted(guilds):
        url, headers = command_request(application, token, guild)
        try:
            current = await transport.request("GET", url + "?with_localizations=true", headers=headers)
            if current.status != 200:
                raise RuntimeError(f"reading commands returned HTTP {current.status}")
            if command_schema(current.body) == expected:
                LOG.info("Discord commands already current for server %s", guild)
                continue
            result = await transport.request("PUT", url, headers=headers, body=COMMANDS)
            if result.status != 200:
                raise RuntimeError(f"updating commands returned HTTP {result.status}")
            LOG.info("Discord commands updated for server %s", guild)
        except (RuntimeError, ValueError) as error:
            LOG.warning("Discord command sync failed for server %s. %s", guild, error)
