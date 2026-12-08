# Gameroom server

## Access

Open `/admin` and sign in with `ADMIN_TOKEN`. Create an enrollment with a name
and expiry, then give its one-use token to the presenter owner. The default expiry
is 24 hours; one hour and seven days are also available. Tokens are shown once
and can be revoked before use. There is no shared enrollment password.

The presenter exchanges that token and a signed certificate request for its
own certificate and uses it to reconnect. `ADMIN_TOKEN` stays with the
server owner and is not accepted as a presenter enrollment token. The admin
page also lists enrolled presenters and can revoke their access, disconnecting
their streams. Pending invitations and device identities persist in
`data/control`. Only hashes are stored for enrollment and bearer tokens. Admin browser sessions expire after
one hour and use Secure, HttpOnly cookies. Serve the admin page over HTTPS.

To enable Discord pairing, set `DISCORD_ENABLED=true`, the application ID and
public key, `PUBLIC_URL`, and `DISCORD_GUILD_IDS` as a comma-separated list.
Run `/gameroom` in an authorized Discord server for a private **Server URL**
and a one-use **Token** valid for ten minutes. Enter those values in the
presenter and select **Connect**. Gameroom fills and locks **Name** from
Discord. The presenter saves its certificate and reconnects when opened.
New presenter certificates default to five years. Set
`PRESENTER_CERT_MAX_VALIDITY` to change the server limit, for example
`PRESENTER_CERT_MAX_VALIDITY="90 days"`. A shorter limit also shortens the
default. Existing certificates keep their original expiry.

Run `/gameroom` to check the pairing or select **Pair again**. Pairing again
immediately revokes the old presenter. Existing presenter profiles that only
have a saved token must pair again. For a profile created through `/admin`,
generate a new enrollment invitation there and enter it in the presenter.

Start and stop capture in the presenter. Use its **Announcement Channel**
setting to choose an eligible Discord server and channel, or **None**. The
original pairing channel is preselected when eligible. When video goes live,
the bot posts **Watch stream** in the selected channel. A same-room settings
restart keeps that announcement.

Set `DISCORD_BOT_TOKEN` to list eligible channels, publish announcements,
and sync guild commands when the server starts.
[Discord setup](discord/README.md#register-discord-commands)

Each stream owner sets **Stream password** in the presenter. The presenter’s
generic invite link asks viewers for the password and a nickname. The server
stores a salted scrypt hash, and a successful password check grants a
room-scoped, Secure, HttpOnly cookie for
12 hours. Changing the password invalidates existing grants and closes current
viewer sockets. Stopping capture keeps the room and its link open. Disconnecting
the presenter closes the room and revokes viewing access. Password attempts are
rate limited.

In Discord, **Watch stream** gives the viewer a private, one-use **Open player**
link. Gameroom sets their Discord name and opens the player without a stream
password prompt. The web player and presenter show the same live viewer count
and names. Standalone streaming and password access work without a Discord
account or integration. The anonymous legacy `/watch` route is disabled.
Upgrade the presenter alongside the server for certificate pairing.

HTTPS control, authenticated WSS ingest, read-only fanout, and the browser player
for Gameroom. Its single image includes the Discord package in `discord/`;
the desktop relay is not part of the server build. The Rust WASM
media core stays with the player so both use the same release.
The server validates and forwards compressed media; it does not transcode video.

Repository: [slash-proc/gameroom-server](https://github.com/slash-proc/gameroom-server).
The native relay is maintained in
[gameroom-presenter](https://github.com/slash-proc/gameroom-presenter).

Each viewer has an independent bounded outgoing queue, so a slow connection
cannot block the other viewers. A viewer that exceeds the queue/time limits is
disconnected and can press Watch to rejoin at a fresh keyframe. The player's
local Playback FPS selector offers Auto (default), Source, 120, 60 and 30 fps.
Auto estimates display cadence and caps high-rate playback at 60 fps if the
renderer repeatedly drops frames. Frame limits apply after decoding. Incoming
bandwidth, audio and source quality stay unchanged.
`Target frame rate` in **Stream details** is the presenter's requested rate.
The WebCodecs player's FPS readout measures rendered frames.

Clipping starts off in each watch tab. Enable **Clipping**, choose a duration
within **Buffered**, and select **Save clip** to download an MP4 with the source
video and audio. The duration buttons download a clip immediately when that
much footage has buffered. **Everything** downloads the full buffer. The file
starts at the preceding available keyframe, so it
can run longer than the requested duration. The rolling buffer lives in the
browser's origin-private file system, is capped at up to 512 MiB per tab, and
discards the oldest footage as it fills. **Browser storage** shows estimated
site-wide usage and quota. Turning clipping off clears that tab's buffer.

## Browser and codec compatibility

**Use 8-bit H.264 for the broadest compatibility.** Gameroom streams Opus audio
with H.264, AV1, or HEVC video. Every viewer receives the codec that capture
produces. Local capture can fall back to H.264 when the requested encoder
cannot start. Support depends on the viewer's browser, OS, and decoder,
including the stream's profile, bit depth, resolution, and FPS. [MDN video codec guide](https://developer.mozilla.org/en-US/docs/Web/Media/Guides/Formats/Video_codecs)

| Viewer browser | Playback path | H.264 (AVC) | AV1 | HEVC (H.265) |
| --- | --- | --- | --- | --- |
| Chrome and Edge on desktop | WebCodecs | Broad support | Broad support in current versions | Depends on the browser build, OS, and decoder |
| Chrome on Android | WebCodecs | Broad support | Device and performance dependent | Requires a compatible device decoder |
| Firefox on desktop | WebCodecs | Uses the system decoder | Broad support in current versions | WebCodecs support varies by system |
| Firefox on Android | Fragmented MP4 with Media Source Extensions (MSE), from Gameroom `0.1.15` | Best first choice | Requires native AV1 playback in fragmented MP4 | Requires hardware HEVC decoding and fragmented MP4 support |
| Safari 26 and later | WebCodecs | Broad support | Requires AV1-capable Apple hardware | Depends on the device and OS decoder |

Desktop Firefox exposes the WebCodecs video and audio decoders. Firefox on
Android uses the MSE path while Mozilla's WebCodecs support for Android is
pending. Safari gained WebCodecs audio decoding in version 26. [Mozilla’s Android WebCodecs tracker](https://bugzilla.mozilla.org/show_bug.cgi?id=1934008) [MDN AudioDecoder compatibility](https://developer.mozilla.org/en-US/docs/Web/API/AudioDecoder#browser_compatibility)

Gameroom selects MSE when WebCodecs video or audio decoding is unavailable.
When both APIs are present, the stream codec must pass the WebCodecs check.
For example, on Linux, Firefox 159 reported HEVC Main support through MSE and
rejected the same configuration through WebCodecs. Chromium 156 rejected that
configuration through both APIs. These checks report browser capabilities for
that configuration.

The `0.1.15` playback tests verified H.264 and Opus through MSE in desktop
Firefox and Chromium with WebCodecs disabled. Physical Android testing is
pending. With MSE, the browser manages playback cadence and buffering.

## Player appearance

The watch page contains the player and a stream-details sidebar on desktop,
stacked on smaller screens. Choose a palette from
**Theme** in the header:

- **Theater** (default): warm black, muted velvet red, and subtle curtain-like
  shading on the idle screen.
- **Original**: the previous olive-green and gold palette.
- **Dark**: neutral charcoal and cool gray.
- **Light**: soft white surfaces with dark text.

**Theater view** expands the player and moves room information below it.
Theme and layout choices are remembered in the browser; switching them leaves
the stream playing. Decorative shading is removed when video starts.

Keep UI copy minimal and factual: control names, labeled values, and short
status/error labels. Do not add taglines, explanatory captions, filler panels,
or decorative headings. Use sentence case and label/value rows rather than
joining facts with interpuncts or em dashes.

## Run

Run these commands from this directory:

```sh
docker compose up --build -d server
```

The listener is available at `https://localhost:18443`. Use a native Gameroom
client to enroll and start a stream, then open its private viewing link. The root
page is also served and asks for a stream link.

On first startup, `data/control/bootstrap.env` contains the admin token and a
separate bot service token. TLS certificates, invitations, and device identities are
persisted under `/app/data` in the Compose volume. Read the initial admin token
locally with `docker compose exec server cat /app/data/control/bootstrap.env`.
Set `PUBLIC_URL` to a public HTTPS
origin before sharing links outside the local example. See
[configuration and controls](server/README.md) for credential and room behavior.

Fresh Compose installs use the `gameroom-data` volume. For an existing bind
mount, set `GAMEROOM_SERVER_DATA=./data` in this project's `.env` before upgrading
or supply its absolute path. The directory must be writable by container UID and
GID 10001, including the existing `control/` and `tls/` contents. Back up
`control/` before upgrading. The server imports the two legacy JSON files into
`identity.sqlite3` on first startup and uses SQLite for subsequent writes.

On a Docker installation where the former container owned the files, prepare
that bind mount while the server is stopped:

```sh
docker compose build server
docker compose run --rm --no-deps --user 0:0 server \
  chown -R 10001:10001 /app/data/control /app/data/tls
```

## Test publisher

The test publisher loops a generated test pattern and stereo tone through the
same invitation, presenter control, and media connections as the native relay.
Create a one-use presenter invitation in [local admin](https://localhost:18443/admin),
then run:

```sh
docker compose --profile test build tests
mkdir -p build/publisher
docker compose cp server:/app/data/tls/localhost.crt build/publisher/localhost.crt
docker compose --profile test run --rm --user "$(id -u):$(id -g)" publisher --enroll
```

Paste the invitation at the prompt. Open the printed watch link and enter its
stream password. The room runs while the publisher is connected. On subsequent
runs, omit `--enroll` to reuse the saved certificate and key. For an old
token-only publisher profile, enroll with a new `--device-file`. Use
`--codec h264`, `--codec hevc`, or `--codec av1` to switch the test stream.

To test a deployed server, create a dedicated presenter invitation on that
server and use its HTTPS origin and a separate credential file:

```sh
docker compose --profile test run --rm --user "$(id -u):$(id -g)" publisher \
  --server https://gameroom.example.com --device-file build/publisher/deployed.json --enroll
```

This uses the deployed server's public ingress and the normal private-room
flow. It needs no Sunshine host or additional services on the target server.

## Verify

```sh
docker compose --profile test build tests browser
docker compose --profile test run --no-deps --rm tests
```

Verify clipping with a generated stream, a real browser download, and FFmpeg
playback and seek checks. MP4 files and screenshots go in `build/browser/clips`.

```sh
docker compose --profile test build browser
docker compose --profile test run --no-deps --rm browser python tests/clips_browser.py
```

The checks cover the WASM module, encoded H.264/HEVC/AV1 and Opus, TLS/WSS
transport, presenter pairing, viewer links, and revocation. Media fixtures
live in `tests/media.py` and run independently of the desktop presenter.

The browser check can attach to an already-running source:

```sh
docker compose --profile test run --no-deps --rm browser
```

It also supports an isolated generated AV1 source, requiring no Sunshine host:

```sh
docker compose --profile test run --no-deps --rm browser python tests/av1_browser.py --browser chromium
```

Screenshots and results are written under `build/browser`. The runtime image
`gameroom-server:local` contains the server, player, WASM, Discord package, and
runtime dependencies. `gameroom-server-tests:local` adds FFmpeg fixtures, and
`gameroom-server-browser:local` adds Chromium and Playwright.

To check independent per-viewer playback FPS limits with an isolated generated
H.264/Opus stream and two browser contexts:

```sh
docker compose --profile test build browser
docker compose --profile test run --no-deps --rm browser python tests/playback_limit_browser.py
```

This check uses an ephemeral server port and does not connect to Sunshine or
the running server. Results and a screenshot go to `build/browser/playback-limit`.

The appearance check exercises all four themes on desktop/mobile, saved
preferences, keyboard controls, and appearance changes during real playback:

```sh
docker compose --profile test run --no-deps --rm browser python tests/appearance_browser.py
```

It also runs an isolated source/server, with screenshots and results in
`build/browser/appearance`.

## Contract and source

Python owns HTTP, permissions, and room state in `server/`. Durable records
live behind `server/storage.py`, while active rooms and sockets stay in memory.
`core/` builds the Rust WASM media parser used by the server and browser. It
shares codec handling across both environments. `web/` owns browser APIs,
decoding, and playback scheduling. `discord/` is the optional interaction
adapter and uses the same server controls as local presenters.

The canonical cross-project contract is [PROTOCOL.md](PROTOCOL.md). The presenter
consumes its messages and HTTP API. This repository includes every source
component needed by the server image, including `discord/`. No sibling checkout
or named build context is required. A manual image build from the repository
root is below. Set `DOCKERHUB_USERNAME` in your shell to your Docker Hub username
before running manual image commands.

```sh
docker build --target runtime -t "${DOCKERHUB_USERNAME}/gameroom:X.Y.Z" .
```

Changes that break the contract require a new protocol version and a
compatibility period.

- `server/`: current Python HTTP/control host and Wasmtime integration.
- `web/`: HTMX page, browser WASM adapter, WebCodecs and Web Audio player.
- `core/`: dependency-free Rust processing core, compiled to WASM.
- `tests/`: server fixtures and transport/control/browser checks.
- `discord/`: bundled Python Discord module, package checks and setup tools.

The Python host is the current implementation; it is separate from the native
desktop binary and from the language-independent wire contract.

## Optional Discord integration

Every server image includes Discord support on the same HTTPS listener.
`DISCORD_ENABLED=false` is the default and needs no Discord credentials.
Set `DISCORD_ENABLED=true` to enable it.

Discord provides pairing and links to the browser player.
Playback runs in the browser. The server does not implement Discord Activities
or require Activity verification.

To enable it from the repository root, supply the Discord package's private
configuration as a Compose environment file:

```sh
DISCORD_ENABLED=true docker compose --env-file discord/.env up --build -d server
```

The flag and Discord identity can also be set in `.env`; the ordinary
`docker compose up --build -d server` command uses those values. No additional
Compose file or image is needed. The Python bot package remains independently
maintained and tested.

Set `DISCORD_APPLICATION_ID` and `DISCORD_PUBLIC_KEY`, then configure Discord's
interaction endpoint as `https://YOUR_HOST/discord/interactions`. The GUI,
viewer, and media routes share that hostname. The module invokes the same
control service as the authenticated HTTP API, preserving ownership and stream
preferences without a loopback HTTP request.

The embedded module needs neither a separate listener nor a bot-to-server
service token. `DISCORD_BOT_TOKEN` authorizes startup command sync, channel
permission checks, and announcements.
The ordinary `tests` service checks both enabled and disabled operation.
To disable Discord from the repository root:

```sh
DISCORD_ENABLED=false docker compose --env-file discord/.env up -d server
```

Changing the flag recreates the server container; no image change is needed.
Device identities, Discord ownership, channel selections, and the presenter
certificate issuer persist in the control directory. Active rooms end on restart.

## Kubernetes example

[Deployment manifests and instructions](deploy/kubernetes/README.md) include a
Deployment, Service, persistent volume claim, TLS Ingress, probes, Secret
examples, and an optional Discord overlay. The pod can serve HTTP with
`TLS_ENABLED=false` behind the Ingress's HTTPS termination. Direct/local
deployments keep TLS enabled by default.

Use one replica per deployment: active rooms and WebSocket fanout currently
belong to one process. Separate regional deployments are possible; automatic
cross-region coordination and server-to-server media relay are future work.

## Tagged container releases

For a manual push of an already-built local image, use the Docker CLI directly:

```sh
docker tag gameroom-server:local "${DOCKERHUB_USERNAME}/gameroom:YOUR_TAG"
docker push "${DOCKERHUB_USERNAME}/gameroom:YOUR_TAG"
```

No additional Compose file or rebuild is needed to tag and push an existing
image. Compose manages the project's build/test environment and server stack;
routine image and registry commands use the Docker CLI.

The repository-root [server release workflow](.github/workflows/release-server.yml)
runs when a stable `vX.Y.Z` Git tag is pushed. For example, `v0.1.2` publishes
one Linux amd64 image to Docker Hub under four tags:

```text
<DOCKERHUB_USERNAME>/gameroom:0
<DOCKERHUB_USERNAME>/gameroom:0.1
<DOCKERHUB_USERNAME>/gameroom:0.1.2
<DOCKERHUB_USERNAME>/gameroom:latest
```

The image contains the server, player, WASM, and Discord package. Set
`DISCORD_ENABLED=true` and supply the application ID/public key at runtime to
enable Discord. The workflow tests enabled and disabled operation through
Compose before publishing the image. These tests require no Sunshine host,
Discord token, or live Discord request.

Only stable versions are accepted: `v0.1.0` is valid; leading zeros,
prerelease suffixes, and build metadata are rejected. This workflow releases
only the server; the presenter has its own repository and version tags.

Configure these values in the GitHub repository's Settings → Secrets and
variables → Actions:

- Variable or secret `DOCKERHUB_USERNAME`: the Docker Hub login account and image
  namespace. Images publish to `<DOCKERHUB_USERNAME>/gameroom`. If both are set,
  the variable takes precedence.
- Secret `DOCKERHUB_TOKEN`: that account's Docker Hub personal access token with
  write permission.

Allow the pinned actions in the repository/organization's Actions settings.
The server workflow does not use GitHub package-write permission or runtime
credentials. Set the Docker Hub repository public for anonymous pulls, or
configure an image-pull secret for Kubernetes.

Image labels record the SemVer, source revision, and license. BuildKit emits
provenance and an SBOM, and the Actions summary records each image's digest.
Use the digest in production manifests for an immutable deployment.
Git tags and full-version image tags should never be moved. The major, minor,
and `latest` aliases update whenever a release is published, matching gwemu's
tag pattern. Release runs are serialized to avoid concurrent alias updates.
These workflows build artifacts without deploying to a cluster.
ARM64 images are not part of this first release pipeline.
