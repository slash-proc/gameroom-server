# Gameroom relay protocol

GSW1 means **GameStream wrapper v1**: Gameroom's framing for assembled,
compressed media, rather than a new video codec or the full GameStream session.

The source relay pairs with Sunshine as one Moonlight client. `moonlight-common-c`
handles GameStream control, RTSP, UDP reception, FEC, decryption and frame assembly.
It emits compressed H.264, HEVC or AV1 with Opus; the server does not decode or
re-encode video. Codec, resolution, frame rate, and bitrate are selected by the
publishing client and advertised in its source description. All viewers of a
room receive that same upstream format.

This document is the canonical contract between independently built Gameroom
clients, servers, and bots. The media format remains version 1. Presenter control
uses version 2 as specified below.

The presenter opens `/control` and publishes media to `/ingest/<room>` over TLS
WebSockets. Only the owning device can publish to its room. All presenters use
one-time grants derived from certificate proof. Viewers open `/watch/<room>`
with subprotocols `gameroom` and `token.<viewing-secret>`; the server selects
`gameroom`, never the secret-bearing protocol. The older `screenroom` protocol
is retained as a compatibility alias. Viewer sockets accept no application
messages, including keyboard, mouse, and gamepad messages.

A viewing URL is `/r/<room>#token=<viewing-secret>`. The fragment stays in the
browser and is not included in the HTTP request. HTMX status polling uses
`Authorization: Bearer <viewing-secret>` on `/status/<room>`. Ordinary links also
require a stream password grant. Stopping capture keeps the room, its viewing
link, and its viewer connections. The viewer receives `{type:"offline"}` until
capture resumes. Presenter disconnect or access revocation closes the room.

Publishing and viewing both use room-scoped WebSocket paths.

## Viewing passwords

The owner supplies `stream_password` in `hello` and local `start`/`settings`
actions over the device-authenticated WSS control channel. It is separate from
codec settings/presets. The server persists a salted scrypt hash per device and
copies it into new rooms. Empty passwords block ordinary viewing; local starts
require a stream password.

`GET /api/viewer/<room>` with the viewing bearer token returns
`{authenticated,password_configured}`. `POST` to the same endpoint with JSON
`{password}` checks the password and grants a Secure, HttpOnly, SameSite=Strict
cookie scoped to that room's identity. Ordinary status and WSS requests require
both the viewing token and this cookie. Grants expire after 12 hours and become
invalid after a password change, presenter disconnect, or server restart.
Password changes also close existing viewers. Public HTTPS is required.

The generic link in device state opens the nickname and password flow. Direct
viewers offer their self-chosen nickname as the optional WebSocket subprotocol
`name.<base64url-utf8>`. The server shows `Guest` when the nickname is absent.

Discord's public **Watch stream** button sends a signed interaction. The bot
confirms the channel and issues a private **Open player** link using the
viewer's server nickname, Discord display name, or username. The player redeems
the `#invite` fragment at `POST /api/viewer/<room>/invite` with `{code}`. The
code is room-scoped, expires after five minutes, and can be redeemed once. The
same Discord account receives the same pending link until it is redeemed or
expires. While that account is watching, the bot reports that it is already
watching. The resulting Secure, HttpOnly cookie permits room status and
viewing without a password. The server supplies this viewer's name from the
redeemed grant.

## Identity and controls

The server owner signs into `/admin` with `ADMIN_TOKEN` and creates a named,
one-use invitation. The presenter redeems it with a signed CSR and receives a
certificate. Admin invitations expire in 24 hours by default. An administrator
can choose 300 to 604800 seconds. Only the invitation hash is stored.

Admin endpoints use a one-hour Secure, HttpOnly, SameSite=Strict session cookie
under `/api/admin`, or an admin bearer token for operator tools. Mutating requests
require `X-Gameroom-Admin: 1`; cross-origin requests are rejected.

| Request | Body / response |
| --- | --- |
| `GET /api/admin/session` | `{authenticated}` |
| `POST /api/admin/session` | `{token}` signs in |
| `DELETE /api/admin/session` | Revokes the browser session |
| `GET /api/admin/enrollments` | Lists metadata, without raw tokens or hashes |
| `POST /api/admin/enrollments` | `{name,expires_in?}` returns `{id,name,created_at,expires_at,enrollment_token}` once |
| `DELETE /api/admin/enrollments/<id>` | Revokes an invitation |
| `GET /api/admin/devices` | Lists presenter metadata |
| `DELETE /api/admin/devices/<id>` | Revokes the device and closes its stream and control sockets |

The admin token is only for the server owner. Bot service and viewing tokens do
not authorize admin operations. Admin credentials never enter the presenter.

### Room state and viewer roster

State messages are `{type:"state",room_id?,status,watch_url?,error?}`. A stream
becomes `live` after the first valid video keyframe. Its viewing link is then
included in state. Applying new settings restarts capture in the same room and
retains the viewing link, viewer connections, and Discord watch announcement.
An explicit stop returns the
presenter to `stopped` and keeps the room available for the next start.

The server sends roster snapshots to the presenter as
`{type:"viewers",room_id,viewers:["Nickname","Discord name"]}` after room state
and as viewers join or leave. Each connection contributes one entry. The player
shows the same roster through authenticated room status.

### Discord service

The optional embedded bot receives signed interactions at
`/discord/interactions`. It calls the control service directly. An external
interaction handler can use the same API with `BOT_CONTROL_TOKEN`.

| Request | JSON body |
| --- | --- |
| `POST /api/discord/pairing` | `{user_id,guild_id,channel_id,username,replace_device_id?}` |
| `POST /api/discord/enrollment-status` | `{user_id,guild_id,enrollment_id}` |
| `POST /api/discord/watch` | `{room_id,user_id,guild_id,channel_id,nickname,capture_epoch}` |
| `POST /api/discord/room-status` | `{room_id}` |

Pairing requires an authorized guild from `DISCORD_GUILD_IDS` (or its legacy
singular equivalent) and a configured HTTPS `PUBLIC_URL`. First use issues
`{status:"enrollment_required",enrollment_id,enrollment_token,expires_at,server_url}`.
The invitation expires in ten minutes. An existing credential returns
`{status:"paired",device_id,name,expires_at,connected}`. The command supplies
`replace_device_id` only from **Pair again**; the server checks it against the
account's current device. Discord owns the locked presenter name. When the
user runs `/gameroom`, a connected presenter can receive a name refresh as
`{type:"presenter_name",name,name_locked:true}`.

The enrollment-status endpoint returns `{status}` for the user and guild that
requested the invitation. The bot edits the private pairing reply to clear the
token when the status changes from `pending` to `paired`, `expired`, or
`invalidated`.

The bot posts in the validated destination when video first arrives. The watch
endpoint returns `{watch_url}` or `{status:"already_watching"}`. Capture stop
increments `capture_epoch` and deletes the old announcement. Room-status
requests let the bot delete private watch replies when the presenter disconnects
and the room closes. Failures use `{error,message}`.

## Presenter control version 2

The version 2 exchange keeps capture source, encoder settings, and presets in
the presenter. It uses the same media records and viewer protocol as version 1.
Existing presenters with saved bearer credentials must pair again.

### Certificate enrollment and authentication

`/gameroom` issues a private one-use enrollment token or reports the account's
existing pairing. **Pair again** revokes the existing device and closes its room
before the bot presents the replacement token.

For both admin and Discord enrollment, `POST /api/devices` accepts
`{enrollment_token,csr_pem,validity?}`. The presenter generates an ML-DSA-87 key
locally and signs its PEM CSR. The optional `validity` object has an integer
`value` greater than zero and a lowercase plural `unit` of `minutes`, `hours`,
`days`, `weeks`, `months`, or `years`. A week is seven days. Months and years
use UTC calendar arithmetic, clamping the day to the last day of the destination
month if necessary. The default is five calendar years, subject to the server's
`PRESENTER_CERT_MAX_VALIDITY` setting. A valid requested duration above the
maximum is shortened to that maximum. The response includes `device_id`,
the leaf `certificate_pem`, the `issuer_certificate_pem`, `expires_at` (UTC Unix seconds), `name`, and
`name_locked`. The client retains its private key. The `password` field
remains a compatibility alias for an enrollment token. Both field names
require a CSR.

`GET /api/presenter/enrollment-policy` returns
`{default_validity,max_validity}` using the same `{value,unit}` format. This
endpoint is available before enrollment. Use `expires_at` on the enrollment
response for the actual certificate expiry.

The server binds the credential to `PUBLIC_URL` where configured. Direct TLS
deployments without `PUBLIC_URL` use the HTTPS origin used to redeem the
invitation. HTTPS-terminating reverse proxies set `PUBLIC_URL`.

Each presenter WebSocket connection, including reconnections, uses a new
challenge and a one-use upgrade grant:

1. `POST /api/presenter/auth/challenge` takes
   `{device_id,certificate_fingerprint,path}`. The fingerprint is lowercase
   SHA-256 hex of the leaf DER. The path is exactly `/control` or
   `/ingest/<room>` without a query. The reply is
   `{challenge_id,signing_input,expires_at}`. The input is unpadded base64url
   of the exact bytes to sign and binds the challenge to the credential’s HTTPS
   origin and the GET route.
2. The presenter signs the decoded input with pure ML-DSA-87.
   `POST /api/presenter/auth/prove` takes `{challenge_id,signature}` with the
   raw signature encoded as unpadded base64url. Its reply is
   `{upgrade_token,expires_at}`.
3. Use `Authorization: GameroomGrantV1 <upgrade_token>` on the WebSocket
   upgrade. Both the challenge and the upgrade grant expire after 30 seconds.
   Each can be redeemed once. The server rechecks credential status when
   consuming the grant.

The HTTP errors `credential_expired`, `credential_revoked`, and
`pairing_required` require user action. The WebSocket closes with code 1008 and
the same reason for terminal credential failures on an active connection.
`invalid_challenge` or `invalid_grant` requires a fresh handshake.

### Local capture and announcement destination

The server sends the usual `connected` frame with `protocol_version:2` and
`discord_enabled`. This boolean describes whether the server is running its
Discord integration, independent of how the current presenter enrolled.
Presenters can hide Discord settings when the field is absent or false.
The presenter identifies the
exchange with `{type:"hello",protocol_version:2,device_id,stream_password?}`.
The server replies with the current `state` as in version 1.

The presenter sends `{type:"action",request_id,action,stream_password?}` with
action `start`, `stop`, or `settings`. The server sends a `command` with that
action and the same `request_id`. The command includes `room_id` for `start`
and `settings`. The presenter uses its pending local configuration for that
request. The server still returns `result`, `state`, and `viewers` frames.

The same socket also accepts:

| Action | Request fields after `type:"action"`, `request_id`, and `action` | Successful `result` fields |
| --- | --- | --- |
| `list_announcement_channels` | None | `guilds:[{id,name,channels:[{id,name}]}]`, `destination` |
| `set_announcement_channel` | `destination` | `destination` |

A destination is `{guild_id,channel_id}` or `null` for **None**. IDs are
strings. Without a saved selection, the initial Discord pairing channel is
selected if eligible. The server checks the paired user's membership and both
the user and bot's channel permissions. The bot checks access again when
capture goes live. If an announcement cannot be posted, the server can send
`{type:"announcement",room_id,status:"unavailable"}` while local streaming
and copying the viewer link continue.

## Media records

The publisher's first message is UTF-8 JSON:

```json
{"type":"source","source":"Sunshine · laptop","width":3840,"height":2160,"fps":120,"codec":"hevc","bitrate":60000}
```

The server forwards normalized source metadata to viewers, adding
`audio: "opus"`, `sampleRate: 48000`, and `channels: 2`. A disconnected source is
announced as `{"type":"offline"}`. Viewers may remain connected while the source
changes. New viewers begin at a keyframe with the codec's in-band headers. The
server requests a fresh keyframe from the publisher when a viewer joins. This is a
server-to-publisher `{"type":"request_idr"}` control message; it cannot carry
keyboard, mouse or gamepad input. The publisher signals its native client to
request the frame. When clip capture is enabled, the viewer can request a
keyframe through an authenticated `POST /api/viewer/<room>/keyframe` so the
clip buffer can start and stay seekable even if the encoder sends keyframes
only on demand. The endpoint coalesces requests within one second per room.

Each viewer has its own outgoing queue and sender task. The immutable media
payload is shared between queues; it is not decoded or re-encoded per viewer.
Queues hold at most 256 records and 16 MiB of payload each, excluding one
in-flight record. A send may take at most two seconds; queued records older
than half a second are not sent. Overflow, stale backlog, or a stalled send
closes only that viewer with WebSocket code 1013. The player offers reconnection
through Watch, which starts a fresh decoder at a new keyframe. The publisher
and other viewers continue independently. These bounds apply to application
queues, not to total browser/network buffering or end-to-end latency.

Every subsequent publisher message is one binary media record. Header integers
are unsigned little endian:

| Offset | Bytes | Meaning |
| --- | --- | --- |
| 0 | 4 | ASCII `GSW1` |
| 4 | 1 | Version `1` |
| 5 | 1 | Kind: `1` video access/temporal unit, `2` Opus packet |
| 6 | 1 | Flags: bit 0 means video random-access keyframe; otherwise zero |
| 7 | 1 | Video codec: `1` H.264, `2` HEVC, `3` AV1. Audio uses zero; legacy video zero means H.264. |
| 8 | 4 | Sequence number |
| 12 | 4 | Payload byte count |
| 16 | 8 | Presentation timestamp in microseconds on the shared source clock |
| 24 | 4 | Duration in microseconds |
| 28 | 4 | Reserved, zero |
| 32 | variable | Compressed media payload |

H.264 and HEVC payloads are complete Annex B access units. AV1 payloads are
low-overhead OBU temporal units. Only SDR 8-bit 4:2:0 profiles are negotiated.
Audio is standard stereo Opus,
48 kHz, one packet per record. Both tracks share a source monotonic clock.

`core/lib.rs` compiles to a standalone WASM module. The server runs it through
Wasmtime to validate records and codec state. The browser runs the same module to
validate records, parse codec headers, derive codec strings and identify keyframes.
H.264 is converted to AVCC with an AVC decoder description. HEVC stays in Annex B
with VPS/SPS/PPS in-band. AV1 stays in low-overhead OBU format with sequence headers
in-band. Browser WebCodecs perform video and audio decoding and Web Audio
plays decoded audio. A browser without WebCodecs can play supported codecs
through Media Source Extensions. The player repackages the same encoded packets
as fragmented MP4, feeds a native video element, and keeps a bounded playback
buffer. Browsers choose the native playback cadence. WASM parses media packets.

For WebCodecs playback, the local **Playback FPS** selector defaults to Auto. Auto estimates
the display cadence from foreground animation frames. If the estimate is
unavailable, desktop uses Source and mobile uses 60 fps. Mobile uses a cap
above 60 fps when it observes a stable higher cadence. If the renderer
repeatedly drops frames above 60 fps, Auto caps playback at 60 fps for the
current viewing session. Source and manual caps of 120, 60 and 30 fps are also
available. The player skips decoded video outputs using their source timestamps.
Audio, incoming bitrate, and decoder input remain unchanged. The browser
stores its own preference. The player bounds pending render frames and
releases discarded frames immediately.

The WASM ABI exports input/output/configuration buffer pointers and lengths,
`process_packet(length)`, packet type/flags/timestamp/duration, and the codec
configuration revision. It imports no host APIs. The protocol is independent of
Python and can be hosted by a future standalone executable.

Decoded Opus is routed through one Web Audio GainNode per viewer. The player's
0–100% slider updates that gain, affecting scheduled as well as future audio;
mute sets gain to zero without changing the remembered slider level.
