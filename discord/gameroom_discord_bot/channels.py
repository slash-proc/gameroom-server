"""Find ordinary announcement channels that both a member and the bot can use."""
import asyncio
from datetime import datetime, timezone


ADMINISTRATOR = 1 << 3
VIEW_CHANNEL = 1 << 10
SEND_MESSAGES = 1 << 11
POST = VIEW_CHANNEL | SEND_MESSAGES


def can_post(guild, member, user_id, channel):
    if user_id == guild.get("owner_id"):
        return True
    member_roles = set(member.get("roles", ()))
    everyone = guild["id"]
    allowed = 0
    for role in guild.get("roles", ()):
        if role["id"] == everyone or role["id"] in member_roles:
            allowed |= int(role["permissions"])
    if allowed & ADMINISTRATOR:
        return True
    if member.get("pending"):
        return False
    timeout = member.get("communication_disabled_until")
    if timeout and datetime.fromisoformat(timeout) > datetime.now(timezone.utc):
        return False
    role_allow, role_deny = 0, 0
    member_overwrite = None
    for overwrite in channel.get("permission_overwrites", ()):
        target = overwrite["id"]
        added, removed = int(overwrite["allow"]), int(overwrite["deny"])
        if overwrite["type"] == 0:
            if target == everyone:
                allowed = (allowed & ~removed) | added
            elif target in member_roles:
                role_allow |= added
                role_deny |= removed
        elif overwrite["type"] == 1 and target == user_id:
            member_overwrite = (added, removed)
    allowed = (allowed & ~role_deny) | role_allow
    if member_overwrite:
        added, removed = member_overwrite
        allowed = (allowed & ~removed) | added
    return (allowed & POST) == POST


async def eligible_guild(fetch, guild_id, user_id, bot_id):
    # Resolve membership before fetching channels, including private channels
    # visible to the bot but unavailable to this account.
    member = await fetch(f"/guilds/{guild_id}/members/{user_id}")
    if member is None:
        return None
    guild, bot, channels = await asyncio.gather(
        fetch(f"/guilds/{guild_id}"),
        fetch(f"/guilds/{guild_id}/members/{bot_id}"),
        fetch(f"/guilds/{guild_id}/channels"),
    )
    if guild is None or bot is None or channels is None:
        return None
    try:
        eligible = [
            {"id": channel["id"], "name": channel["name"]} for channel in channels
            if channel["type"] in (0, 5)
            and can_post(guild, member, user_id, channel)
            and can_post(guild, bot, bot_id, channel)
        ]
        if eligible:
            return {"id": guild_id, "name": guild["name"], "channels": eligible}
    except (AttributeError, KeyError, TypeError, ValueError):
        raise RuntimeError("Unexpected Discord channel response") from None
    return None
