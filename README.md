# Gameroom server

## Access

Open `/admin` and sign in with `ADMIN_TOKEN`. Create an enrollment with a name
and expiry, then give its one-use token to the presenter owner. The default expiry
is 24 hours; one hour and seven days are also available. Tokens are shown once
and can be revoked before use. There is no shared enrollment password.

The presenter exchanges that token for its own saved device credentials, so
reconnecting does not require another invitation. `ADMIN_TOKEN` stays with the
server owner and is not accepted as a presenter enrollment token. The admin
page also lists enrolled presenters and can revoke their access, disconnecting
their streams. Pending invitations and device identities persist in
`data/control`; only token hashes are stored. Admin browser sessions expire after
one hour and use Secure, HttpOnly cookies. Serve the admin page over HTTPS.

For unattended Discord enrollment, set `DISCORD_ENABLED=true`, the application
ID/public key, `DISCORD_GUILD_ID`, and `PUBLIC_URL`. Any member invoking
`/startstream` in that Discord server can receive a private, one-use invitation
valid for ten minutes. Redeeming it also links the presenter to that Discord
account. The command waits up to five minutes for the presenter to connect,
then continues with saved settings/a preset or the existing settings form.
No administrator approval is required. Other servers and DMs cannot issue
invitations. `/stream` remains an alias. Existing manually enrolled presenters
can still use `/linkrelay`.

After deploying this version, run the existing explicit command registration
step to add `/startstream` to Discord. Startup does not change registered commands.

Each stream owner sets **Stream password** in the presenter. Ordinary viewing
links require that password. The server stores a salted scrypt hash, and a
successful password check grants a room-scoped, Secure, HttpOnly cookie for
12 hours. Changing the password invalidates existing grants and closes current
viewer sockets. Stopping a stream or disconnecting its presenter revokes its
links and grants. Password attempts are rate limited.

Discord-issued links contain a separate viewing token that bypasses the stream
password. These links can be forwarded, so anyone holding one can watch until
the stream ends. The presenter never receives that bypass token. Discord works
without setting a viewing password; ordinary links remain blocked until the
owner sets one. Standalone streaming and password access require no Discord
account or integration. The anonymous legacy `/watch` route is disabled.
Upgrade the presenter alongside the server to set a stream password. Existing
device enrollment and Sunshine pairing remain valid.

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
local Playback FPS selector offers Source (default), 120, 60 and 30 fps. This
skips displayed frames after decoding; incoming bandwidth, audio and the source
quality stay unchanged.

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
page is also served and asks for a stream link. `LEGACY_VIEWER_ENABLED=1` retains
the compatibility `/ingest` path; anonymous `/watch` is always disabled.

On first startup, `data/control/bootstrap.env` contains the admin token and a
separate bot service token. TLS certificates, invitations, and device identities are
persisted under `data/tls` and `data/control`. Set `PUBLIC_URL` to a public HTTPS
origin before sharing links outside the local example. See
[configuration and controls](server/README.md) for credential and room behavior.

In the original integration workspace, the parent Compose file is a development
harness that keeps data in the parent `data/` directory. This repository's
Compose file uses its own `data/` directory by default. To reuse an
existing directory, set `GAMEROOM_SERVER_DATA` to its absolute host path. Do not
start both listeners on the same host port at once.

## Verify

```sh
docker compose --profile test build tests browser
docker compose --profile test run --no-deps --rm tests
```

The checks cover the actual WASM module, encoded H.264/HEVC/AV1 and Opus,
TLS/WSS transport, ownership, token separation, saved settings, presets, and
link revocation. Test fixtures live in `tests/media.py`; they do not import the
desktop client or its legacy relay.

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

Discord provides enrollment, stream controls, and links to the browser player.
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
service token. `DISCORD_BOT_TOKEN` is needed only for explicit command
registration/setup; startup does not edit Discord's application or commands.
The ordinary `tests` service checks both enabled and disabled operation.
To disable Discord from the repository root:

```sh
DISCORD_ENABLED=false docker compose --env-file discord/.env up -d server
```

Changing the flag recreates the server container; no image change is needed.
Device identities, Discord ownership, and presets remain in the same data
directory. Active rooms end when the server restarts.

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
