# Requirements and deployment status

Reviewed 2026-12-05, before the first single-region production deployment.
This records implemented behavior and remaining validation; it does not claim
that the production server has been deployed.

## Implemented

| Requested capability | Current implementation |
| --- | --- |
| Sunshine source, Moonlight-compatible relay | Bundled native Moonlight helper handles pairing, GameStream negotiation, reception and frame assembly. |
| Read-only browser viewing over WSS | Authenticated relay ingest and room-specific viewing links; viewer sockets reject application input. Independent bounded sender queues isolate slow viewers. |
| WASM backend | Shared Rust WASM core validates/parses compressed media on the server and in the browser. |
| Player with HTMX UI | HTMX status UI, WebCodecs video/audio decoding, Web Audio output, working volume/mute gain and a per-browser playback FPS limit. |
| High quality streaming | H.264, HEVC and AV1; defaults AV1, 3840×2160, 120 fps target, 60 Mbps target, stereo Opus. |
| Rust GUI on Linux and Windows | Native packaged applications with bundled capture helper/libraries; no Python, Docker or developer toolchain required to run them. |
| Persistent pairing and setup | Sunshine identity, device credentials, preferences and presets are saved locally; server device identities and Discord links persist in its data directory. |
| Quality controls and saved settings | Resolution, frame rate, bitrate, codec, presets and Save settings; changes can be applied while live. |
| Discord quick start and shared watch link | Python bot package supports linking, `/stream`, first-use options, saved/preset immediate start, ready-link posting and `/stopstream`. |
| Optional Discord feature of the server | The single server image bundles Discord support; `DISCORD_ENABLED` controls its use on the same HTTPS listener. The package remains separately maintained and tested. |
| Separate repositories | The native relay is in `gameroom-presenter`; the server, player, WASM and bundled `discord/` package are in `gameroom-server`. Each repository releases independently. |
| Container deployment | Compose builds/tests and example Kubernetes base plus Discord overlay. |

## Clarifications and evolved behavior

- **The WSS protocol is GSW1 media framing, not the complete GameStream
  session.** GameStream terminates at the native relay. It forwards encoded
  video and Opus audio to the server, which validates and fans them out without
  decoding or transcoding. Browsers do not implement Sunshine pairing or
  GameStream control.
- **WASM is the media processing core, not the whole server or decoder.**
  Python currently hosts HTTP, control and fanout; browsers use WebCodecs for
  decoding. There is no benchmark establishing that WASM itself improves
  latency or throughput. Moving the server host to another language would be
  separate work; the native client has removed Python from the source
  machine's runtime requirements.
- **On-the-fly quality changes briefly restart capture.** They preserve the
  room URL and viewer WebSocket; uninterrupted encoder reconfiguration is not
  implemented.
- **Persistence does not resume a running stream.** Server restart or loss of
  relay control ends the room and revokes its watch link. Pairing, enrollment,
  saved preferences and Discord ownership survive when their data is retained.
  The relay reconnects control but needs a new stream start.
- **A room has one quality/codec for everyone.** No per-viewer adaptive bitrate
  or codec conversion exists. Actual decoding support depends on browser,
  operating system and hardware. The tested Linux Firefox supported AV1 and
  rejected HEVC; that is evidence for that environment, not every platform.
- **One Discord account currently links to one relay.** Linking another device
  replaces its previous association. Selecting among several devices for one
  account would be an extension.

## Remaining work or validation

The source-side 120 fps issue was identified and corrected by the owner after
this review. Older approximately 60 fps captures predate that correction.
Further performance measurements are deferred until the infrastructure is ready.

1. **Run on real Windows.** Cross-compilation and packaging succeeded; the
   best-effort Wine startup check aborted. Real Windows pairing, capture, UI
   and playback remain unvalidated.
2. **Exercise the complete live Discord flow.** Tests cover the server/bot
   contract and Discord verified the embedded interaction endpoint. A real user
   still needs to run `/linkrelay` → `/stream` → open the public watch link →
   `/stopstream`, including the first-use options path when needed.
3. **Configure and deploy the single-region public service.** Supply the actual
   hostname, TLS, `PUBLIC_URL`, ingress WebSocket behavior, image and persistent
   volume. Move the Discord interaction endpoint to that hostname. Use one
   server replica; current process state does not support horizontal replicas.
   Decide whether to migrate existing control data or enroll clients afresh.
4. **Run release automation in GitHub.** Local workflow validation cannot
   establish repository Actions permissions, Docker Hub publishing access, or a
   successful hosted tagged build. No tag or release is created locally.

Historical verification artifacts are local generated files, excluded from
source control: `build/logs/4k120-wire.json`,
`gameroom-server/build/browser/av1/live/firefox-result.json`,
`gameroom-server/build/browser/native-room-result.json`, and
`build/logs/embedded-discord-live-verification.log`. They are observations of
the tested setup, rather than a performance guarantee.

## Deliberately deferred

[Multi-region origins and edges](multi-region-design.md) are planning only.
One relay upload, one logical Discord bot, a shared directory and on-demand
server-to-server forwarding are the proposed direction. Today's deployment
does not need that infrastructure or placeholder federation code.
