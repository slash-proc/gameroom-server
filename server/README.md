The HTTPS server serves the player, authenticated control API, and binary media
WebSockets on port 18443. Compressed media still passes through the existing
Wasmtime validator and browser WASM/WebCodecs player.

Administrator and presenter tokens
----------------------------------

On first start the server creates `data/control/bootstrap.env` with `ADMIN_TOKEN`
and a separate `BOT_CONTROL_TOKEN` (external service), with mode 0600. Their
environment variables override generated values. Sign in at `/admin` with the
admin token to generate one-use, expiring presenter enrollment tokens. Presenters
exchange these invitations for saved device credentials. Invitations and device
tokens are stored as SHA-256 hashes in `enrollments.json` and `devices.json`.
External bot deployments use the bot service token. The embedded Discord module
does not need either admin credentials or an external bot service token.

Mount `data/control` persistently along with `data/tls`. Set `PUBLIC_URL` to the
public HTTPS origin before sharing links, for example `https://watch.example.com`.
Without it, the server uses the host of the authenticated control connection.
Use a publicly trusted certificate in deployment, or explicitly import the
server certificate into the GUI/bot trust configuration for local testing.

`LEGACY_VIEWER_ENABLED=1` preserves shared-token `/ingest` only. Anonymous
`/watch` is disabled. `/watch/<room>` requires a viewing secret plus a password
grant, or a separate Discord-issued viewing secret. See [Access](../README.md#access).

Control contract
----------------

`POST /api/admin/session` with JSON `{token:ADMIN_TOKEN}` signs into the admin UI.
Admin mutations require the `X-Gameroom-Admin: 1` header and same-origin requests.
`POST /api/admin/enrollments` with `{name,expires_in?}` issues a one-use invitation;
`expires_in` defaults to 86400 seconds. The session cookie or admin bearer token
authorizes this operation. List/revoke invitations and devices through the same
admin API; see [PROTOCOL.md](../PROTOCOL.md).

`POST /api/devices` with `{enrollment_token}` consumes one invitation and returns
`{device_id,device_token}`. The compatibility field `password` accepts a generated
invitation only. Neither an admin token nor a shared password enrolls a device.
Device tokens authorize `/control` and only that device's `/ingest/<room>` path.

The device opens a WSS `/control` connection, then sends a `hello` message with
`device_id`, `settings`, `saved`, `presets`, `allow_discord`, and `stream_password`. Repeated `hello`
messages synchronize changes to local presets and preferences. Settings contain
`host`, optional `app_id`, `width`, `height`, `fps`, `bitrate` in kbps, and `codec`
(`h264`, `hevc`, or `av1`). Presets are `{name,settings}` objects.

Local actions are `{type:"action",request_id,action,settings,save_settings,stream_password}`;
`action` is `start`, `settings`, `stop`, or `link`. The server sends native capture
commands back as `{type:"command",request_id,action,room_id,settings}`. The device
reports failures with `{type:"result",request_id,ok:false,error}`. State messages
contain `{type:"state",room_id,status,watch_url?}`. A stream becomes `live` and its
viewing link becomes available only after valid video with a keyframe arrives.
Quality changes restart capture in the same room so the viewing link stays valid.

The `link` action returns a one-use code valid for five minutes. The separate bot
uses `Authorization: Bearer <BOT_CONTROL_TOKEN>` for these endpoints:

| Endpoint | JSON request / behavior |
| --- | --- |
| `POST /api/discord/link` | `{user_id,code}` binds the caller to the relay |
| `POST /api/discord/stream` | `{user_id,preset?,settings?,save_settings?}` starts only the caller's relay |
| `GET /api/rooms/<room>?user_id=<caller>` | Returns stream state and the link when live |
| `POST /api/discord/stop` | `{user_id}` stops only the caller's relay |

Without explicit settings, `/stream` uses previously saved settings, then a
preset matching the GUI's current settings, then the first preset in the saved
list. An explicit named preset overrides these defaults. If neither saved
settings nor a preset exists, it returns HTTP 409 with
`{error:"settings_required",settings}` so the bot can show its setup UI. The relay
must be connected and have Discord control enabled.

Viewing links have the form `/r/<room>#token=<secret>`. The secret remains in the
browser fragment; WebSocket authentication offers the protocols `gameroom`
and `token.<secret>`, and the server selects only `gameroom`. The previous
`screenroom` protocol name remains a compatibility alias for existing players.
HTMX status polling
uses a bearer header. Viewer sockets accept no application messages. Stopping a
stream or disconnecting its relay revokes the link and closes its viewers.

The canonical cross-project contract is [PROTOCOL.md](../PROTOCOL.md). This
directory contains the implementation; run project commands from its parent.

Verification is local: `docker compose --profile test run --build --rm tests`.
The control tests cover actual TLS/WSS fanout, ownership, token separation,
one-use linking, saved settings, presets, first-frame readiness, and revocation.
They do not require Discord credentials or contact Discord.

Optional in-process Discord
---------------------------

The server image includes Discord support. Set `DISCORD_ENABLED=true` to mount
the signed interaction endpoint at `/discord/interactions` on this listener. Only
`DISCORD_APPLICATION_ID` and `DISCORD_PUBLIC_KEY` are required for basic interactions.
It calls the same ownership/control service directly, so no HTTP loopback or
bot service token is needed internally. The module and its HTTP route are
not loaded when `DISCORD_ENABLED=false`, the default. No image change is needed.

The same flag enables `/activity` and the Activity authentication API. In-Discord
viewing additionally needs `DISCORD_CLIENT_SECRET`, `DISCORD_BOT_TOKEN`, and
`DISCORD_GUILD_ID`, plus the Developer Portal URL mapping described in the
[project README](../README.md#watch-in-discord). The bot token verifies Activity
membership; it is not an administrator or presenter credential.

`TLS_ENABLED=false` serves HTTP for an ingress that terminates public TLS.
Public client URLs and `PUBLIC_URL` remain HTTPS. Direct deployments use the
default TLS-enabled listener. See the project README and Kubernetes examples
for deployment options.
