# metro's sandbox for `Bash`: one throwaway container a call — the model's commands run in here, as the
# user, with the repository mounted and the network off.
#
#   metro sandbox build          (or: docker build -t metro-sandbox:latest docker/sandbox)
#
# Sized from a census of real traffic (2026-12-09: 11,078 Bash calls over 10 days — seven binaries did
# 99% of the work): git, ripgrep, make, uv, jq; python from the base image. Anything else is the
# project's own `[sandbox] extra_packages` or a `.metro/sandbox.Dockerfile` that extends this one.
# A call costs ~0.15 s off the local image (measured): `--rm --network none --read-only`, the user
# matched to the host's uid/gid so files it writes are the user's.
FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends \
        git ripgrep make jq gcc libc6-dev curl ca-certificates openssh-client \
    && rm -rf /var/lib/apt/lists/*
# uv alone (not metro: the project decides what its venv holds); its cache is mounted at run time
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/
ENV UV_PYTHON=/usr/local/bin/python3.12 \
    UV_LINK_MODE=copy \
    UV_CACHE_DIR=/uv-cache \
    PIP_DISABLE_PIP_VERSION_CHECK=1
# the docker CLI, unmodified, and its compose plugin — behind `relay.py`: the sandbox runs `--network none`,
# so the read-only gate is in here (metro.sandbox.plan). Pinned to the daemon's major; the CLI negotiates the
# API version down. +63 MB.
COPY --from=docker:29-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker:29-cli /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/lib/docker/cli-plugins/docker-compose
COPY relay.py /opt/metro-sandbox/relay.py
# the plan hands a call to the gate only when this is here: an image built before the gate has no wrapper to start
LABEL metro.sandbox.gate="1"
WORKDIR /work
