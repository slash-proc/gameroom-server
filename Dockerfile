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

FROM node:24-slim AS activity
WORKDIR /src
ENV TMPDIR=/src/build/tmp npm_config_cache=/src/build/npm-cache
RUN mkdir -p build/tmp
COPY package.json package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY activity ./activity
RUN npm run build

FROM python:3.14-slim-trixie AS runtime
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TMPDIR=/app/build/tmp
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY server ./server
COPY web ./web
COPY discord/gameroom_discord_bot ./gameroom_discord_bot
COPY discord/LICENSE ./licenses/discord-LICENSE
COPY --from=wasm /src/target/wasm32-unknown-unknown/release/gamestream_core.wasm ./web/core.wasm
COPY --from=activity /src/build/discord-sdk.js ./web/discord-sdk.js
COPY --from=activity /src/node_modules/@discord/embedded-app-sdk/LICENSE.md ./licenses/discord-embedded-sdk-LICENSE
RUN mkdir -p build/tmp data/tls data/control
EXPOSE 18443
CMD ["python", "-m", "server.app"]

FROM runtime AS tests
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
COPY tests ./tests
COPY deploy/kubernetes/env-to-secrets.sh ./deploy/kubernetes/env-to-secrets.sh
CMD ["python", "-m", "unittest", "discover", "-s", "tests", "-v"]

FROM tests AS browser
RUN apt-get update && apt-get install -y --no-install-recommends chromium fonts-liberation && rm -rf /var/lib/apt/lists/*
COPY requirements-browser.txt ./
RUN pip install --no-cache-dir -r requirements-browser.txt
CMD ["python", "tests/browser.py"]

