# Gameroom Discord bot

A separately maintained Python 3.14 package bundled in the Gameroom server image. Set `DISCORD_ENABLED=true` on the server to enable it. `/stream` starts the caller’s linked presenter using its current settings and posts **Watch stream** when video arrives. `/stopstream` stops capture and keeps the viewing room open until the presenter disconnects.

This integration uses Discord’s HTTP interactions endpoint. It verifies Ed25519 signatures against the exact request body and rejects stale requests. The server checks relay ownership and the client’s Allow Discord setting through the same control service in both deployment modes. The standalone bot service token has no role in viewer URLs.

## Embedded server integration

The [Gameroom server image](../README.md) includes this package.
`DISCORD_ENABLED=false` is the default. Set it to `true` to receive interactions
at the server's existing HTTPS listener at `/discord/interactions`. The server
owns startup, HTTP sessions, and shutdown; no second bot service or loopback
API connection is needed.

From the server repository root:

```sh
DISCORD_ENABLED=true docker compose --env-file discord/.env up --build -d server
```

The flag can also be set in the server's `.env`. Set it to `false` and recreate
the server container to disable Discord. The server uses one `compose.yaml` and
one image for both settings.

Enabled runtime configuration requires `DISCORD_APPLICATION_ID` and
`DISCORD_PUBLIC_KEY`. The feature flag controls whether the module is
loaded. The server calls its own control service directly, so embedded operation
does not need `GAMEROOM_URL`, `BOT_CONTROL_TOKEN`, or a bot-specific trusted CA.
Set `DISCORD_BOT_TOKEN` to enable startup command sync for the configured
Discord servers. Viewer authorization and the native client's Allow Discord
preference are checked by the shared control service.

The package exposes these embedding interfaces:

- `EmbeddedConfig.from_env()` in `config` validates the Discord application
  identity without requiring standalone-server settings.
- `GameroomBot(..., api_handler=callback)` calls an async
  `callback(path, body)` for controls. The callback returns
  `transport.Response(status, body)`; non-success responses retain the same
  error handling and settings form as the standalone HTTPS API.
- `http.interaction_handler(public_key, bot)` returns an aiohttp route handler.
  The host mounts it at its chosen route. It validates signatures and JSON and
  enforces a 64 KiB request limit, including chunked requests, independently of
  the host application's other routes. A zero-argument bot provider can be
  supplied when the host creates the instance during application startup.

The server build copies this package from its `discord/` source directory.
No sibling checkout or named build context is required. The package remains independently
testable. Direct Python and standalone HTTP-service modes below are retained
for existing deployments and development.

## Register Discord commands

For the embedded bot, set the server's `DISCORD_BOT_TOKEN` and
`DISCORD_GUILD_IDS` to enable startup sync. Each instance fetches your
application's guild commands for those servers and replaces a guild's command
list when it differs from the running version. Startup logs report why sync
was skipped or whether each guild's commands matched, were updated, or failed.
Use a separate Discord application for each instance that needs its own
interaction endpoint and command version.

For manual registration or the standalone bot, run the script from the server
repository root. It uses Python 3.9 or later and reads
`DISCORD_APPLICATION_ID` and `DISCORD_BOT_TOKEN` from `discord/.env` or the
shell environment.

```sh
./discord/register SECOND_SERVER_ID
```

The script sends the command definitions directly to Discord and replaces the
application's command list for the selected server. Run `./discord/register`
to use the configured `DISCORD_GUILD_ID`, or `./discord/register --global` to
register globally. With no server ID configured or supplied, registration is
global.

The Compose alternative runs from `discord/`.

```sh
docker compose --profile tools run --rm -e DISCORD_GUILD_ID=SECOND_SERVER_ID register
```

## Local checks

`/stream` starts a connected linked presenter. If no linked presenter is ready,
its private reply includes **Server URL** and a one-use **Token** in authorized
servers. Select **Connect** to reuse a saved profile, or use the new token to
enroll a presenter again. The Gameroom server allows
automatic enrollment in the Discord servers listed in `DISCORD_GUILD_IDS`. It
accepts a comma-separated list and falls back to the legacy `DISCORD_GUILD_ID`.
The user enters **Server URL** and **Token** in Gameroom and selects **Connect**.
Redeeming the token fills and locks the presenter **Name** with their Discord
username.
Running `/stream` again during enrollment replaces the pending token immediately.
The server links that device to the Discord caller. After connecting, select
**Start stream** in Gameroom. The bot waits up to ten minutes for live video,
clears the private setup instructions, and posts **Watch stream** in the channel
where `/stream` was requested. `/linkrelay` supports presenters enrolled
manually through the admin page.
Click **Watch stream** to receive a private **Open player** link with your
Discord name attached. The link can be redeemed once within five minutes.
**Watch stream** is disabled in the private reply. Repeated clicks on the
channel button return the same pending link or report that you are already
watching.
The presenter's generic invite asks for the stream password and a nickname.
Both links use the same web player. See the [browser and codec compatibility table](../README.md#browser-and-codec-compatibility).

The bot deletes the public watch announcement when capture stops. When the
presenter disconnects, it also deletes private stream confirmations and watch
replies for that room while Discord's 15-minute interaction window is open.
Configure `DISCORD_BOT_TOKEN` and give the bot permission to post in the channel
to allow public announcement cleanup after that window.
[Discord interaction documentation](https://docs.discord.com/developers/interactions/receiving-and-responding#followup-messages)

Run the package checks with the existing Compose tooling service:

```sh
docker compose --profile tools run --build --rm check
```

The checks cover the signed HTTP boundary, ownership, replay handling, private failures, API authentication, and posting a public watch link only after video becomes live. They use mocked HTTP clients and generated test signing keys.

The Docker build context is this directory alone. Building or checking the bot does not require the client/server source trees, a running server, or Discord credentials. Standalone runtime communicates with the server through HTTPS; embedded runtime uses the injected control-service callback.

The local checks use Python's standard `unittest` runner. Runtime dependencies are pinned in `requirements.txt`: aiohttp 3.14.5 and cryptography 51.0.1. The image build also compiles the Python modules as a syntax check.

## Standalone compatibility mode

New deployments use the server's `DISCORD_ENABLED` switch. The following
commands are for the existing standalone HTTP-service mode.

### Run with Python

The service can run directly in a Python 3.14 environment:

```sh
python3.14 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m gameroom_discord_bot
```

Export the environment variables listed in `.env.example` before the final command; direct Python execution does not load `.env` automatically. Set `GAMEROOM_URL` to an HTTPS address reachable from the bot. For a self-signed local server, set `GAMEROOM_CA_FILE` to its PEM certificate on the local filesystem. The custom certificate is added to the normal trust roots, so Discord's public HTTPS certificate is still verified. `PORT` defaults to 8080.

### Configure the standalone service

1. Copy `.env.example` to `.env`. Set the Discord application ID and public key from the Developer Portal. Copy the server’s bot control token from its configured `data/control/bootstrap.env` (or use the explicit `BOT_CONTROL_TOKEN` configured on the server).
2. Set `GAMEROOM_URL` to the server’s HTTPS origin. For a publicly trusted remote server, the base Compose file requires no neighboring files or external Docker network. For a local self-signed server, use the optional local-server overlay described below; TLS verification stays enabled.
3. Start `docker compose up --build -d bot`. Put an HTTPS reverse proxy in front of this service, routing `/interactions` to port 18445. Set the public URL ending in `/interactions` as the application’s Interactions Endpoint URL. Discord’s signed PING is supported.
4. [Register the commands](#register-discord-commands) using `./register` from this directory.
5. In Gameroom, connect the relay and choose Link Discord. Enter its one-time code with `/linkrelay code:…`. The code expires after five minutes. Run `/stream`.

### Local server connection

When running the server from the parent directory, start it first, keep `GAMEROOM_URL=https://server:18443`, and run these commands from `discord/`:

```sh
docker compose -f compose.yaml -f compose.local.yaml up --build -d bot
```

The overlay joins `gameroom-server_default` and defaults to the certificate at
`../data/tls/localhost.crt` for bind-mounted server data. For a named volume,
export the public certificate with `docker compose cp server:/app/data/tls/localhost.crt build/server-ca.pem`
from the server checkout, then set `GAMEROOM_CA_FILE=../build/server-ca.pem`
in the bot configuration. Override `GAMEROOM_NETWORK` for another server network.

The host port binds to localhost by default. Interaction tokens exist only in process memory for replies. Setup cards expire after ten minutes and can be used only by the caller. Anyone with a posted viewing link can watch until the stream ends, so post in a channel appropriate for that audience. Relinking, new setup after a restart, or a retry after an expired interaction is done with a fresh command.

### Temporary HTTPS for a standalone Discord test

The optional `compose.tunnel.yaml` overlay uses a [Cloudflare Quick Tunnel](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/) to give the local bot a temporary public HTTPS URL. It needs no Cloudflare account or domain. The official image is pinned to [cloudflared 2026.12.0](https://github.com/cloudflare/cloudflared/releases/tag/2026.12.0).

After configuring and starting the bot, run:

```sh
docker compose -f compose.yaml -f compose.tunnel.yaml --profile tunnel up -d bot tunnel
docker compose -f compose.yaml -f compose.tunnel.yaml --profile tunnel logs -f tunnel
```

If the bot uses the local-server overlay, include `-f compose.local.yaml` before `-f compose.tunnel.yaml` in both commands. The tunnel waits for the bot's health check and forwards to `http://bot:8080` on the bot project's default network. The streaming server remains a separate service.

Copy the printed `https://…trycloudflare.com` address and append `/interactions` for the Discord application's Interactions Endpoint URL. Discord verifies it with a signed PING. Keep the tunnel running during the test: [its address changes when a new tunnel is created and stops working when the process stops](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/#limitations).

To end only the public tunnel:

```sh
docker compose -f compose.yaml -f compose.tunnel.yaml --profile tunnel stop tunnel
```

Use a stable HTTPS hostname for ongoing deployment; the quick URL is intended for testing.

## Server contract

Requests use `Authorization: Bearer BOT_CONTROL_TOKEN`:

| Endpoint | Body / query | Result |
| --- | --- | --- |
| `POST /api/discord/link` | `{user_id, code}` | Links the caller to the code’s relay |
| `POST /api/discord/stream` | `{user_id,guild_id?,username?}` | `202 {room_id,status,capture_epoch}` for a connected presenter |
| `POST /api/discord/enrollment-status` | `{user_id,guild_id,enrollment_id}` | Connection and live stream status for the invitation's presenter |
| `POST /api/discord/watch` | `{room_id,user_id,guild_id,channel_id,nickname,capture_epoch?}` | `{watch_url}` or `{status:"already_watching"}` |
| `POST /api/discord/room-status` | `{room_id}` | `{status}` for an open room or `404 room_not_found` once it closes |
| `GET /api/rooms/<room_id>` | `?user_id=...` | `{room_id,status,capture_epoch,error?}` |
| `POST /api/discord/stop` | `{user_id}` | Stops capture in the caller’s room |

The server uses the connected presenter's current capture settings. Failures use
`{error,message}`. For an already linked presenter, the bot waits up to 60
seconds for video before privately reporting a timeout.

Live setup requires the configured Discord application, server installation,
and a publicly reachable interaction endpoint. Local checks do not replace testing
`/linkrelay`, `/stream`, and `/stopstream` with your own Discord account.

For this workspace's local test instance, connection results are recorded in
`build/discord-connection.json` after setup. That file contains public IDs and
the webhook address, never the bot token. The temporary tunnel must stay running;
recreating it can require updating the application's interaction endpoint.

Protocol reference: [Discord interaction verification and responses](https://github.com/discord/discord-api-docs/blob/main/developers/interactions/receiving-and-responding.mdx).
