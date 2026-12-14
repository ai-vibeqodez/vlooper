FROM node:22-bookworm-slim AS node

FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/app/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

# Toolchains the agent needs for repository checks: Python/uv, Node, Go, Rust, C/C++,
# plus git and gh. Node comes from the official image instead of a third-party apt repo;
# OpenCode is pinned to the version verified in the Phase 0 spike.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates curl git gh build-essential cmake \
      python3 python3-venv python3-dev golang-go rustc cargo \
 && rm -rf /var/lib/apt/lists/*

COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && ln -s ../lib/node_modules/corepack/dist/corepack.js /usr/local/bin/corepack \
 && npm install -g @opencode/cli@2.5.1 \
 && npm cache clean --force \
 && curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh \
 && uv --version

RUN useradd --uid 10001 --home-dir /data --no-create-home --shell /usr/sbin/nologin vlooper \
 && mkdir -p /app /data /etc/opencode /etc/vlooper \
 && chown vlooper:vlooper /data

WORKDIR /app
COPY pyproject.toml uv.lock README.md repos.yaml ./
COPY src ./src
RUN UV_CACHE_DIR=/tmp/uv-cache uv sync --frozen --no-dev \
      --python /usr/bin/python3.12 --no-python-downloads \
 && rm -rf /tmp/uv-cache \
 && chmod -R a+rX /app

COPY --chmod=0444 deploy/opencode.json /etc/opencode/opencode.json

USER 10001:10001
ENV HOME=/data XDG_DATA_HOME=/data
EXPOSE 8090
CMD ["vlooper"]
