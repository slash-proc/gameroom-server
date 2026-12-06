# Project workflow

This repository contains the server, browser player, Rust WASM core, and bundled
Discord package in `discord/`. Builds require no sibling checkout or named build
context. The native relay is in the separate `gameroom-presenter` repository.

Use the simplest tool appropriate to the operation.

- Use the existing Docker Compose files for project builds, test environments,
  and running the server stack. Keep development toolchains in containers.
- Use direct Docker CLI commands for image and registry operations:
  `docker tag`, `docker push`, `docker pull`, `docker inspect`, and `docker login`.
  These do not require a Compose file.
- Do not create temporary Compose files or services just to wrap a Docker
  command, assign an image tag, or perform a registry operation. One-off tools
  may use `docker run --rm` when there is no suitable existing Compose service.
- Reuse an already-built, verified image when tagging and pushing it. Rebuild
  when its source or build inputs changed, not merely to assign another tag.
- Registry operations use the user's normal Docker login. The anonymous build
  configuration under `build/docker-config` is not a publishing credential.

Discord is disabled by default. `DISCORD_ENABLED` controls the bundled module
at startup; do not introduce separate server image variants for it.
Keep its environment settings in `compose.yaml`; do not add a separate Discord
Compose file.

Discord integration uses stream controls and browser viewing links for a private
friends group. Keep playback in the web player. Discord Activities were removed
because their member limits and developer verification requirements do not fit
this use case; do not reintroduce them without an explicit change in requirements.

Use `/stream` as the single Discord command for enrollment and stream startup.
Do not add alternate slash-command names for the same action.

Keep UI copy minimal and factual. Controls have names, facts have labeled values,
and status/error messages are short. Do not add taglines, explanatory captions,
filler panels, interpuncts, or em dashes to the interface.

Keep temporary files and build artifacts in the workspace, not `/tmp`. The
local server port is 18443.
