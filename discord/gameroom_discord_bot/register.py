"""Register the Gameroom application commands with Discord."""
import argparse
import json
import os
import re
import shlex
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .commands import COMMANDS
from .registration import command_request

SETTINGS = ("DISCORD_APPLICATION_ID", "DISCORD_BOT_TOKEN", "DISCORD_GUILD_ID")


def read_settings(path):
    settings = {}
    if path and path.is_file():
        for line in path.read_text().splitlines():
            key, assignment, value = line.strip().removeprefix("export ").partition("=")
            key = key.strip()
            if not assignment or key not in SETTINGS:
                continue
            try:
                words = shlex.split(value, comments=True)
            except ValueError:
                raise ValueError(f"Invalid value for {key} in {path}") from None
            if len(words) > 1:
                raise ValueError(f"Invalid value for {key} in {path}")
            settings[key] = words[0] if words else ""
    return settings | {key: os.environ[key] for key in SETTINGS if key in os.environ}


def register(application, token, guild):
    url, headers = command_request(application, token, guild)
    request = Request(url, method="PUT", data=json.dumps(COMMANDS).encode(), headers=headers)
    with urlopen(request, timeout=30):
        pass
    print(f"Registered {len(COMMANDS)} commands " + (f"in Discord server {guild}." if guild else "globally."))


def main(env_file=None):
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("guild_id", nargs="?", help="Discord server ID. Defaults to DISCORD_GUILD_ID")
    scope.add_argument("--global", dest="global_scope", action="store_true", help="Register global commands")
    args = parser.parse_args()
    try:
        settings = read_settings(env_file)
        application = settings.get("DISCORD_APPLICATION_ID", "")
        token = settings.get("DISCORD_BOT_TOKEN", "")
        guild = "" if args.global_scope else args.guild_id or settings.get("DISCORD_GUILD_ID", "")
        if not re.fullmatch(r"[0-9]+", application) or not token:
            parser.error("Set DISCORD_APPLICATION_ID and DISCORD_BOT_TOKEN")
        if not re.fullmatch(r"[!-~]+", token):
            parser.error("DISCORD_BOT_TOKEN must contain only printable ASCII without spaces")
        if guild and not re.fullmatch(r"[0-9]+", guild):
            parser.error("Discord server ID must contain only digits")
        register(application, token, guild)
    except HTTPError as error:
        parser.exit(1, f"Command registration failed (HTTP {error.code})\n")
    except (OSError, ValueError) as error:
        parser.exit(1, f"Command registration failed. {error}\n")


if __name__ == "__main__":
    main()
