"""Explicit, manual command registration. Never imported by service startup."""
import asyncio
import os
import re

import aiohttp

from .commands import COMMANDS


async def register():
    application = os.environ.get("DISCORD_APPLICATION_ID", "")
    token = os.environ.get("DISCORD_BOT_TOKEN", "")
    guild = os.environ.get("DISCORD_GUILD_ID", "")
    if not re.fullmatch(r"[0-9]+", application) or not token or (guild and not re.fullmatch(r"[0-9]+", guild)):
        raise ValueError("DISCORD_APPLICATION_ID and DISCORD_BOT_TOKEN are required; guild ID must be numeric when set.")
    path = f"/applications/{application}" + (f"/guilds/{guild}" if guild else "") + "/commands"
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
        async with session.put("https://discord.com/api/v10" + path, headers={"Authorization": f"Bot {token}"}, json=COMMANDS) as response:
            if not 200 <= response.status < 300:
                raise RuntimeError(f"Command registration failed ({response.status})")
    print(f"Registered {len(COMMANDS)} commands " + ("in the development guild." if guild else "globally."))


if __name__ == "__main__":
    asyncio.run(register())
