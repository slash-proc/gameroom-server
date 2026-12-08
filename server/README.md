The HTTPS server serves the player, authenticated control API, and binary media
WebSockets on port 18443. Compressed media still passes through the existing
Wasmtime validator and browser WASM parser. The viewer's browser decodes the
presenter's stream through WebCodecs or Media Source Extensions.
[Browser and codec compatibility](../README.md#browser-and-codec-compatibility)

Administrator and presenter tokens
----------------------------------

On first start the server creates `data/control/bootstrap.env` with `ADMIN_TOKEN`
and a separate `BOT_CONTROL_TOKEN` (external service), with mode 0600. Their
environment variables override generated values. Sign in at `/admin` with the
admin token to generate one-use, expiring presenter enrollment tokens. Presenters
exchange these invitations for saved device credentials. Invitations and device
tokens are stored as SHA-256 hashes in `data/control/identity.sqlite3`.
The server imports legacy `devices.json` and `enrollments.json` once. SQLite
commits device creation and invitation redemption together. Keep the complete
control directory for backup and restoration.
External bot deployments use the bot service token. The embedded Discord module
does not need either admin credentials or an external bot service token.

Mount `data/control` persistently along with `data/tls`. Set `PUBLIC_URL` to the
public HTTPS origin before sharing links, for example `https://watch.example.com`.
Without it, a direct TLS connection uses the HTTPS origin from enrollment.
Use a publicly trusted certificate in deployment, or explicitly import the
server certificate into the GUI/bot trust configuration for local testing.

Viewer sockets use room-scoped paths. `/watch/<room>` requires a viewing secret
and a password grant, or a Discord-issued viewing grant. See [Access](../README.md#access).

Control contract
----------------

`POST /api/admin/session` with JSON `{token:ADMIN_TOKEN}` signs into the admin UI.
Admin mutations require the `X-Gameroom-Admin: 1` header and same-origin requests.
`POST /api/admin/enrollments` with `{name,expires_in?}` issues a one-use invitation;
`expires_in` defaults to 86400 seconds. The session cookie or admin bearer token
authorizes this operation. List/revoke invitations and devices through the same
admin API; see [PROTOCOL.md](../PROTOCOL.md).

Admin enrollment and Discord's `/gameroom` use one-use tokens to issue
presenter certificates. The presenter generates an ML-DSA-87 key and sends
its signed CSR with the token to `POST /api/devices`. The server returns the
leaf and issuer certificates. Keep the presenter certificate issuer alongside
the identity database in `data/control`. Existing token-only presenter
profiles must pair again. The administrative sign-in token remains separate.

Set `PRESENTER_CERT_MAX_VALIDITY` to a positive duration such as `90 days` or
`5 years`. The built-in maximum is five years. Minutes, hours, days, weeks,
months, and years are supported. The setting governs new certificates and is
read at startup.

Certificate-authenticated control and ingest connections each use a fresh,
single-use grant obtained by proving possession of the paired private key.
This authentication works through an HTTPS-terminating reverse proxy. The
public TLS configuration governs transport encryption. The direct listener can
negotiate TLS 1.3 with `X25519MLKEM768` when the client supports it. For an
Ingress deployment, verify the negotiated group at the public TLS endpoint.

Version 2 control exchanges carry room actions, viewer status, and the
announcement destination. Capture source and encoder settings stay in the
presenter. The bot checks permissions and posts only in the selected channel
after live video arrives. Restarting capture to apply settings keeps the current
announcement. Stopping capture removes the announcement and keeps
the room open. The [protocol](../PROTOCOL.md) defines the HTTP and WSS messages.

Viewing links have the form `/r/<room>#token=<secret>`. The secret remains in the
browser fragment; WebSocket authentication offers the protocols `gameroom`
and `token.<secret>`, and the server selects only `gameroom`. The previous
`screenroom` protocol name remains a compatibility alias for existing players.
HTMX status polling
uses a bearer header. Viewer sockets accept no application messages. Stopping
capture keeps the room, its link, and its viewer connections. Disconnecting the
presenter closes the room.

The canonical cross-project contract is [PROTOCOL.md](../PROTOCOL.md). This
directory contains the implementation; run project commands from its parent.

Verification is local: `docker compose --profile test run --build --rm tests`.
The control tests cover actual TLS/WSS fanout, ownership, token separation,
certificate pairing, proof replay protection, announcement permissions, first-frame readiness, and revocation.
They do not require Discord credentials or contact Discord.

Browser and runtime security
----------------------------

The player and admin page send an enforced Content Security Policy and block
framing. The player policy permits its local WebAssembly, clip worker, and
media blobs. The player uses `PUBLIC_URL` for the WebSocket origin in the
policy when an ingress terminates TLS.

The Docker build installs Wasmtime's upstream 51.0.1 C runtime under the
51.0.0 Python bindings until PyPI ships the patched wheel. It checks the
runtime archive against a pinned SHA-256 checksum. A direct Python install
on glibc-based Linux for x86_64 or aarch64 can apply the same patch with
`python scripts/install-wasmtime-runtime.py` after installing the requirements.

Gameroom icon
-------------

The original artwork is in `images/icon.webp`. After editing it, regenerate
the PNG used by the browser and available for Discord uploads.

```sh
magick images/icon.webp -resize 256x256 -strip -define png:compression-level=9 web/icon.png
```

Optional in-process Discord
---------------------------

The server image includes Discord support. Set `DISCORD_ENABLED=true` to mount
the signed interaction endpoint at `/discord/interactions` on this listener. Only
`DISCORD_APPLICATION_ID` and `DISCORD_PUBLIC_KEY` are required for its runtime.
It calls the same ownership/control service directly, so no HTTP loopback or
bot service token is needed internally. The module and its HTTP route are
not loaded when `DISCORD_ENABLED=false`, the default. No image change is needed.

`TLS_ENABLED=false` serves HTTP for an ingress that terminates public TLS.
Public client URLs and `PUBLIC_URL` remain HTTPS. Direct deployments use the
default TLS-enabled listener. See the project README and Kubernetes examples
for deployment options.
