Dependencies and provenance:

- `web/vendor/htmx.min.js`: HTMX 4.0.2, unmodified, Zero-Clause BSD. Its license
  is retained in `web/vendor/HTMX-LICENSE`; the player serves both locally.
- `web/vendor/mediabunny.min.mjs`: Mediabunny 1.66.5, the unmodified browser
  bundle, MPL 2.0. Its license is retained in `web/vendor/MEDIABUNNY-LICENSE`.
  The [corresponding npm package](https://registry.npmjs.org/mediabunny/-/mediabunny-1.66.5.tgz)
  contains the source in `package/src/`.
- Python runtime packages are pinned in `requirements.txt`; the browser test
  dependency is pinned in `requirements-browser.txt`.
- The Rust media core under `core/` has no external Rust dependencies. Its one
  WASM artifact is used by Wasmtime on the server and by the browser player.
- FFmpeg and Chromium are installed only in test images. The production server
  image contains no Sunshine client, Moonlight build, or video transcoder.

`dependencies.json` records server package and asset versions. To refresh them:

```sh
docker compose --profile tools run --build --rm tooling python scripts/update-dependencies.py
```

Sunshine capture and Moonlight's native code belong to the separate
[gameroom-presenter](https://github.com/slash-proc/gameroom-presenter) project.
They communicate with this project through the
versioned contract in `PROTOCOL.md`; they are not server build dependencies.
