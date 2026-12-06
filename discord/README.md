# Gameroom Discord bot

A separately maintained Python 3.14 package bundled in the Gameroom server image. Set `DISCORD_ENABLED=true` on the server to enable it; no separate bot deployment is required. `/stream` starts the caller’s linked relay and posts a read-only watch link when video arrives. If the relay has a preset or saved settings, it starts immediately. Without an explicit preset name, the server chooses saved settings first, then a preset matching the client’s current settings, then the first saved preset. Otherwise the caller gets a private quality card, Configure form, Save settings toggle, and Go live button. `/stopstream` ends the stream and revokes the link.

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
Basic signed interactions do not require `DISCORD_BOT_TOKEN`. The embedded
Activity uses it to verify participants, and also requires
`DISCORD_CLIENT_SECRET` and `DISCORD_GUILD_ID`. See
[Watch in Discord](../README.md#watch-in-discord) for portal and URL mapping setup.
Activity support follows `DISCORD_ENABLED`; there is no separate feature flag.
Viewer authorization and the native client's Allow Discord preference
are checked by the shared control service.

The package exposes these embedding interfaces:

- `EmbeddedConfig.from_env()` in `config` validates the Discord application
  identity without requiring standalone-server settings.
- `GameroomBot(..., api_handler=callback)` calls an async
  `callback(path, body)` for controls. The callback returns
  `transport.Response(status, body)`; non-success responses retain the same
  error handling and settings form as the standalone HTTPS API.
- The embedded server supplies `activity_handler=callback` to add the
  **Watch in Discord** button and launch the Activity from signed interactions.
  Without that callback, standalone bot messages retain browser viewing only.
- `http.interaction_handler(public_key, bot)` returns an aiohttp route handler.
  The host mounts it at its chosen route. It validates signatures and JSON and
  enforces a 64 KiB request limit, including chunked requests, independently of
  the host application's other routes. A zero-argument bot provider can be
  supplied when the host creates the instance during application startup.

The server build copies this package from its `discord/` source directory.
No sibling checkout or named build context is required. The package remains independently
testable. Direct Python and standalone HTTP-service modes below are retained
for existing deployments and development.

## Local checks

`/startstream` starts an existing linked presenter, or offers a private enrollment
token when the caller has none. Automatic enrollment is restricted to the
server's configured `DISCORD_GUILD_ID`; DMs and other guilds cannot request it.
The user enters the ten-minute, one-use token in Gameroom, enrolls, and connects.
The server links that device to the Discord caller. The bot waits up to five
minutes, then continues stream setup. The administrator does not need to be
online. `/stream` remains an alias, and `/linkrelay` supports presenters enrolled
manually through the admin page. Re-run explicit command registration to add
`/startstream` after deployment.

Run the package checks with the existing Compose tooling service:

```sh
docker compose --profile tools run --build --rm check
```

The checks cover the signed HTTP boundary, ownership, replay handling, saved settings and presets, setup controls, private failures, API authentication, and posting a public watch link only after video becomes live. They use mocked HTTP clients and generated test signing keys; they never contact Discord.

The Docker build context is this directory alone. Building or checking the bot does not require the client/server source trees, a running server, or Discord credentials. Standalone runtime communicates with the server through HTTPS; embedded runtime uses the injected control-service callback.

The twelve local checks use Python's standard `unittest` runner. Runtime dependencies are pinned in `requirements.txt`: aiohttp 3.14.5 and cryptography 51.0.1. The image build also compiles the Python modules as a syntax check. Checks include embedded control dispatch, settings-required responses, identity-only configuration, the shared HTTP handler's request-size guard, and cleanup when background jobs have already completed.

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
4. Register the commands explicitly when ready. This replaces this application’s command list, so this is deliberately separate from startup. Set `DISCORD_BOT_TOKEN` and optionally `DISCORD_GUILD_ID`, then run:

   ```sh
   docker compose --profile tools run --rm register
   ```

5. In Gameroom, connect the relay and choose Link Discord. Enter its one-time code with `/linkrelay code:…`. The code expires after five minutes. Run `/stream`, optionally with the exact name of a saved client preset.

The equivalent direct Python registration command is `python -m gameroom_discord_bot.register`. It is only for the later manual setup step; the service never registers commands during startup. The Discord bot token is required only by that module, not by normal HTTP interactions.

### Local server connection

When running the server from the parent directory, start it first, keep `GAMEROOM_URL=https://server:18443`, and run these commands from `discord/`:

```sh
docker compose -f compose.yaml -f compose.local.yaml up --build -d bot
```

The overlay joins `gameroom-server_default` and mounts `../data/tls/localhost.crt`. Override `GAMEROOM_NETWORK` and `GAMEROOM_CA_FILE` when the server uses another network or certificate location. The mount requires an existing certificate file and never creates one or disables certificate verification.

The original workspace's root integration stack runs Discord inside the server. For a standalone bot connected to that stack, use `GAMEROOM_NETWORK=gamestream-over-http_default` and `GAMEROOM_CA_FILE=../../data/tls/localhost.crt` from `discord/` with the same overlay command. These paths are runtime configuration, not build dependencies.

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
| `POST /api/discord/stream` | `{user_id, preset?, settings?, save_settings?}` | `202 {room_id,status}` or `409 {error:"settings_required",settings}` |
| `GET /api/rooms/<room_id>` | `?user_id=...` | `{status,watch_url}` when live |
| `POST /api/discord/stop` | `{user_id}` | Stops the caller’s relay |

Settings use integer pixels, frames per second, integer kbps (`60000` = 60 Mbps), and `av1`, `hevc`, or `h264`. The source host is preserved from the server’s proposed settings. Failures use `{error,message}`. The bot waits up to 60 seconds for the first video frame before privately reporting a timeout.

Live setup requires the configured Discord application, server installation,
and a publicly reachable interaction endpoint. Registration remains an explicit
step rather than a startup side effect. Local checks do not replace testing
`/linkrelay`, `/stream`, and `/stopstream` with your own Discord account.

For this workspace's local test instance, connection results are recorded in
`build/discord-connection.json` after setup. That file contains public IDs and
the webhook address, never the bot token. The temporary tunnel must stay running;
recreating it can require updating the application's interaction endpoint.

Protocol reference: [Discord interaction verification and responses](https://github.com/discord/discord-api-docs/blob/main/developers/interactions/receiving-and-responding.mdx).
