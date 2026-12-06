# GameStream WSS relay protocol, version 1

GSW1 means **GameStream wrapper v1**: Gameroom's framing for assembled,
compressed media, rather than a new video codec or the full GameStream session.

The source relay pairs with Sunshine as one Moonlight client. `moonlight-common-c`
handles GameStream control, RTSP, UDP reception, FEC, decryption and frame assembly.
It emits compressed H.264, HEVC or AV1 with Opus; the server does not decode or
re-encode video. Codec, resolution, frame rate, and bitrate are selected by the
publishing client and advertised in its source description. All viewers of a
room receive that same upstream format.

This document is the canonical version 1 contract between independently built
Gameroom clients, servers, and bots. `GSW1` and its version byte identify the
binary media contract. The HTTP paths and JSON message types below are the
current v1 control contract; adding optional fields is compatible, while an
incompatible change requires a new version with explicit compatibility support.

Both network legs are TLS WebSockets. An enrolled relay opens `/control` using
its device bearer token and publishes media to `/ingest/<room>` using the same
token. Only the room's owning device can publish. Viewers open `/watch/<room>`
with subprotocols `gameroom` and `token.<viewing-secret>`; the server selects
`gameroom`, never the secret-bearing protocol. The older `screenroom` protocol
is retained as a compatibility alias. Viewer sockets accept no application
messages, including keyboard, mouse, and gamepad messages.

A viewing URL is `/r/<room>#token=<viewing-secret>`. The fragment stays in the
browser and is not included in the HTTP request. HTMX status polling uses
`Authorization: Bearer <viewing-secret>` on `/status/<room>`. Ordinary links also
require a stream password grant. Stop or relay
disconnect revokes the room and closes its viewers.

The optional compatibility route `/ingest` uses a shared `RELAY_TOKEN`.
Anonymous `/watch` is disabled regardless of that compatibility setting.

## Viewing passwords

The owner supplies `stream_password` in `hello` and local `start`/`settings`
actions over the device-authenticated WSS control channel. It is separate from
codec settings/presets. The server persists a salted scrypt hash per device and
copies it into new rooms. Empty passwords block ordinary viewing; local starts
require a password. Discord can still start a stream without one.

`GET /api/viewer/<room>` with the viewing bearer token returns
`{authenticated,password_configured}`. `POST` to the same endpoint with JSON
`{password}` checks the password and grants a Secure, HttpOnly, SameSite=Strict
cookie scoped to that room's identity. Ordinary status and WSS requests require
both the viewing token and this cookie. Grants expire after 12 hours and become
invalid after a password change, room stop, disconnect, or server restart.
Password changes also close existing viewers. Public HTTPS is required.

Discord service API responses return a separate room-specific viewing token
that bypasses the password. Device state messages always return the ordinary
password-protected link. The bypass token is never sent to the presenter. A
Discord link grants viewing to anyone holding it until the room ends.

## Identity and controls

The server owner signs into `/admin` with `ADMIN_TOKEN` and creates a named,
one-use invitation. The presenter sends `POST /api/devices` with JSON
`{enrollment_token}` and receives `{device_id,device_token}`. The invitation is
consumed atomically and expires by default after 24 hours. An administrator can
choose 300 to 604800 seconds. Invites and device credentials persist as hashes.
The `password` JSON field remains an alias for generated invitation tokens so
older presenters can redeem them. Admin tokens and shared enrollment passwords
are never accepted at this endpoint. Each enrolled device reconnects using its
own saved device token. Existing enrolled devices remain valid after upgrading.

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

`POST /api/discord/stream` accepts the verified interaction's `guild_id`. If the
caller has no linked presenter, enrollment is allowed only when it matches the
configured `DISCORD_GUILD_ID` and `PUBLIC_URL` is set. The response is
`{status:"enrollment_required",enrollment_token,expires_at,server_url}`. The
invitation is valid for ten minutes and is bound to the Discord caller; consuming
it links the new device automatically. It requires no admin approval. The bot
delivers it by editing an ephemeral response, never a public channel message.
`POST /api/discord/enrollment-status` with `{user_id,guild_id}` returns
`{connected}` after the device's control hello is accepted. The bot waits for up
to five minutes and then resumes the stream command, or asks the user to run it
again after connecting. These endpoints use the trusted bot service boundary;
public clients cannot submit unsigned Discord identities.

The relay's first `/control` message is:

```json
{"type":"hello","device_id":"device-id","name":"My PC","settings":{"host":"192.168.1.10","app_id":null,"width":3840,"height":2160,"fps":120,"bitrate":60000,"codec":"av1"},"saved":true,"presets":[],"allow_discord":true}
```

Settings use integer pixels, frames per second, and kbps. Codecs are `h264`,
`hevc`, or `av1`; application ID is an integer or null. Presets are
`{name,settings}` records. Repeated `hello` messages synchronize preferences
without replacing a live room.

Local controls are
`{type:"action",request_id,action,settings?,save_settings?,stream_password?}` where `action` is
`start`, `settings`, `stop`, or `link`. The server sends capture commands back as
`{type:"command",request_id,action,room_id?,settings?,save_settings?}`. The relay
reports `{type:"result",request_id,ok,error?}`; only a failure matching the latest
capture command can affect current room state. A link action returns
`{type:"link",code,expires_in:300}` with a one-use Discord linking code.

State messages are `{type:"state",room_id?,status,watch_url?,error?}`. A stream
is `live` only after a valid video keyframe arrives; only then is its viewing
link advertised. Applying new settings restarts capture in the same room and
retains the viewing link and viewer connection.

The separate Discord bot authenticates with `BOT_CONTROL_TOKEN`:

| Request | JSON body / query |
| --- | --- |
| `POST /api/discord/link` | `{user_id,code}` |
| `POST /api/discord/stream` | `{user_id,preset?,settings?,save_settings?}` |
| `GET /api/rooms/<room>` | `?user_id=<caller>` |
| `POST /api/discord/stop` | `{user_id}` |

The server enforces the Discord account's linked device and `allow_discord`.
The optional embedded bot receives signed HTTP interactions at
`/discord/interactions` and invokes that same control service directly. It does
not use the external bot bearer token internally; external bot deployments
continue to use the HTTP API above. Startup never registers commands.
Start returns HTTP 202 with `{room_id,status}`. Without explicit options it
chooses saved settings, then a preset matching current settings, then the first
preset. If none exist it returns HTTP 409 with
`{error:"settings_required",message,settings}`. Room polling returns
`{room_id,status,watch_url?,error?}`. Other failures use `{error,message}`.

## Discord Activity viewing

`DISCORD_ENABLED` also enables `/activity` and the routes below. Activities need
`DISCORD_CLIENT_SECRET`, `DISCORD_BOT_TOKEN`, and `DISCORD_GUILD_ID` in addition to
the interaction-verification configuration. The browser player remains available
without these credentials.

| Request | Authentication and response |
| --- | --- |
| `GET /api/discord/activity/config` | Public application ID and missing configuration key names |
| `POST /api/discord/activity/auth` | `{code,code_verifier}`; exchanges the SDK OAuth code, verifies the application, `identify` scope, and user; returns `{access_token,session_token}` |
| `POST /api/discord/activity/join` | Activity bearer token and `{instance_id}`; verifies actual Discord instance membership and location; returns `{room_id,token,watch_url}` |
| `GET /api/discord/activity/view` | Activity bearer token; returns the channel's current `{room_id,token,watch_url}` |

The SDK uses the OAuth access token for `authenticate`. Subsequent server
requests use the opaque Activity session token, kept in memory and hashed on
the server. Sessions expire with OAuth authorization or after six hours,
whichever comes first. They cannot call presenter or administrator APIs.

The server checks instance membership through Discord's bot-authenticated
Activity Instance API. It derives the guild and channel from that response;
client-supplied user, guild, and channel identities grant no access. Signed
stream messages and **Watch in Discord** interactions select a live room for
the channel. A launch responds with Discord interaction callback type 12.

Activity views use the room's existing Discord viewing secret and read-only
`/watch/<room>` WSS transport. They require no cross-site password cookie. The
frontend polls the selected room every five seconds and switches playback when
it changes. Normal browser players keep their selected room. Bindings and
sessions are in memory and clear on restart; room shutdown revokes viewing.

The Developer Portal mapping `/` to `HOST/activity` routes proxy requests through
an allowlisted `/activity/` prefix. Only player assets, Activity/viewer APIs,
room status, and viewer WebSockets are exposed by this prefix. Admin, presenter
control, and ingest routes are excluded. Both direct and proxy forms use the
same authentication checks. Missing Activity credentials return a setup error
without disabling basic interactions or browser viewing.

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
request the frame. There is no periodic IDR request during normal playback.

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
in-band. Browser WebCodecs perform video and audio decoding; Web Audio plays
decoded audio. WASM is a processing core, not a
software video decoder. Hardware decoding is used when the browser supports
it. No benchmark claim is made for WASM versus native code.

The player's local **Playback FPS** selector defaults to Source and can cap
display at 120, 60 or 30 fps. It skips decoded video outputs using their source
timestamps, without removing encoded reference frames. Audio, incoming bitrate,
and decoder input remain unchanged. The preference is stored in that browser
and does not change the stream or other viewers. Pending render frames are
bounded, and discarded decoded frames release their resources immediately.

The WASM ABI exports input/output/configuration buffer pointers and lengths,
`process_packet(length)`, packet type/flags/timestamp/duration, and the codec
configuration revision. It imports no host APIs. The protocol is independent of
Python and can be hosted by a future standalone executable.

Decoded Opus is routed through one Web Audio GainNode per viewer. The player's
0–100% slider updates that gain, affecting scheduled as well as future audio;
mute sets gain to zero without changing the remembered slider level.
