# agent-board in a container.
#
# Build context is the repository root:
#   docker build -f packaging/docker/agent-board/Dockerfile .
# Normally built and run by compose.yaml beside this file (see README.md).
#
# The board only provisions over SSH from here: inside a container "this
# machine" is the container, so every machine it manages, the Docker host
# included, is registered as an SSH machine. Agents install the SDK on their
# own machines (from git), so at run time this image needs no uv, git or node.

FROM python:3.14-slim AS build
WORKDIR /src
COPY . .
RUN pip wheel --no-cache-dir --no-deps --wheel-dir /wheels .

FROM python:3.14-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-client \
    && rm -rf /var/lib/apt/lists/*

# uv, as the native installer uses: pip's resolver gives up on this
# dependency tree (resolution-too-deep after ~12 minutes). uv is only
# mounted for this step, not left in the image.
COPY --from=build /wheels /wheels
RUN --mount=from=ghcr.io/astral-sh/uv:latest,source=/uv,target=/bin/uv \
    uv pip install --system --no-cache "$(ls /wheels/*.whl)[mcp]" && rm -rf /wheels

# Not root: the board runs shell commands on every machine it manages, and
# needs nothing in the container that root would give it.
RUN useradd --create-home --uid 10001 board
COPY --chown=board:board packaging/docker/agent-board/ssh_config /home/board/.ssh/config
RUN chmod 700 /home/board/.ssh && chmod 600 /home/board/.ssh/config

USER board
WORKDIR /home/board
# The volume holds control.db, the vault key, logs, the board's SSH key and
# known_hosts (ssh_config), so all of the board's state is in one place.
RUN mkdir -p /home/board/.agent-board
VOLUME /home/board/.agent-board

EXPOSE 8900
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8900/healthz', timeout=4)"

ENTRYPOINT ["declarative-agent"]
# --host is what agents are told to call back on; compose.yaml sets it.
CMD ["board", "--listen", "0.0.0.0", "--port", "8900"]
