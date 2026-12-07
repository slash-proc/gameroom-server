from dataclasses import dataclass
import os
import re
import ssl
from urllib.parse import urlsplit


def bot_token_from_env():
    token = os.environ.get("DISCORD_BOT_TOKEN", "")
    if token and not re.fullmatch(r"[!-~]+", token):
        raise ValueError("DISCORD_BOT_TOKEN must contain only printable ASCII without spaces")
    return token


@dataclass(frozen=True)
class EmbeddedConfig:
    public_key: str
    application_id: str

    @classmethod
    def from_env(cls):
        public_key = os.environ.get("DISCORD_PUBLIC_KEY", "")
        application_id = os.environ.get("DISCORD_APPLICATION_ID", "")
        if not re.fullmatch(r"[a-fA-F0-9]{64}", public_key) or not re.fullmatch(r"[0-9]+", application_id):
            raise ValueError("Set DISCORD_PUBLIC_KEY and DISCORD_APPLICATION_ID before enabling Discord.")
        return cls(public_key, application_id)


@dataclass(frozen=True)
class Config(EmbeddedConfig):
    control_token: str
    server_url: str
    ca_file: str = ""
    port: int = 8080

    @classmethod
    def from_env(cls):
        identity = EmbeddedConfig.from_env()
        control_token = os.environ.get("BOT_CONTROL_TOKEN", "")
        address = os.environ.get("GAMEROOM_URL") or os.environ.get("SCREENROOM_URL", "")
        if not control_token or not address:
            raise ValueError("Set DISCORD_PUBLIC_KEY, DISCORD_APPLICATION_ID, BOT_CONTROL_TOKEN, and GAMEROOM_URL before starting.")
        url = urlsplit(address)
        if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError("GAMEROOM_URL must be an HTTPS origin without credentials, query, or fragment.")
        port = int(os.environ.get("PORT", "8080"))
        if not 1 <= port <= 65535:
            raise ValueError("PORT must be 1–65535.")
        return cls(identity.public_key, identity.application_id, control_token, address.rstrip("/"),
                   os.environ.get("GAMEROOM_CA_FILE") or os.environ.get("SCREENROOM_CA_FILE", ""), port)

    def tls(self):
        context = ssl.create_default_context()
        if self.ca_file:
            # Merge the local server CA with normal public roots used by Discord.
            context.load_verify_locations(cafile=self.ca_file)
        return context
