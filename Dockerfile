FROM python:3.14-slim-trixie AS tooling
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /workspace
ENV TMPDIR=/workspace/build/tmp

FROM rust:1.98.0-slim-trixie AS wasm
RUN rustup target add wasm32-unknown-unknown
WORKDIR /src
ENV TMPDIR=/src/build/tmp
RUN mkdir -p build/tmp
COPY Cargo.toml Cargo.lock ./
COPY core ./core
RUN cargo build --locked --offline --release --target wasm32-unknown-unknown

FROM python:3.14-slim-trixie AS runtime
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TMPDIR=/app/build/tmp
COPY requirements.txt ./
RUN --mount=type=bind,source=scripts/install-wasmtime-runtime.py,target=/app/install-wasmtime-runtime.py \
    pip install --no-cache-dir -r requirements.txt && python /app/install-wasmtime-runtime.py
COPY server ./server
COPY web ./web
COPY images/icon.webp ./images/icon.webp
COPY discord/gameroom_discord_bot ./gameroom_discord_bot
COPY discord/LICENSE ./licenses/discord-LICENSE
COPY --from=wasm /src/target/wasm32-unknown-unknown/release/gamestream_core.wasm ./web/core.wasm
RUN mkdir -p build/tmp data/tls data/control \
    && chown -R 10001:10001 build data
USER 10001:10001
EXPOSE 18443
CMD ["python", "-m", "server.app"]

FROM runtime AS tests
USER root
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
COPY tests ./tests
COPY deploy/kubernetes/env-to-secrets.sh ./deploy/kubernetes/env-to-secrets.sh
USER 10001:10001
CMD ["python", "-m", "unittest", "discover", "-s", "tests", "-v"]

FROM tests AS browser
USER root
RUN apt-get update && apt-get install -y --no-install-recommends chromium fonts-liberation && rm -rf /var/lib/apt/lists/*
COPY requirements-browser.txt ./
RUN pip install --no-cache-dir -r requirements-browser.txt
CMD ["python", "tests/browser.py"]

