# agent-board in Docker

Runs the board in a container on a Docker host that every agent machine can
reach: on the same tailnet, VPN or trusted LAN. For a
board run directly on a machine, use the one-line installer instead
([../../../docs/deployment.md](../../../docs/deployment.md)).

## Quick start

Each release publishes the image to GitHub Container Registry for amd64 and
arm64, as `ghcr.io/mngaonkar/agent-board:<version>` and `:latest`. Every
merge to master publishes `:edge` and `:sha-<commit>` too. It is public, so
no `docker login` is needed. On the Docker host you need only
`compose.yaml`, not the repository:

```bash
mkdir agent-board && cd agent-board
curl -fsSLO https://raw.githubusercontent.com/mngaonkar/declarative_agent_sdk/master/packaging/docker/agent-board/compose.yaml
umask 077
cat > .env <<EOF
AGENT_BOARD_IMAGE=ghcr.io/mngaonkar/agent-board:latest
AGENT_BOARD_HOST=my-host.tailnet.ts.net
AGENT_BOARD_PUBLISH_IP=100.x.y.z
AGENT_BOARD_TOKEN=$(openssl rand -hex 24)
EOF
docker compose pull && docker compose up -d
```

- `AGENT_BOARD_HOST`: the host's name that every agent machine resolves,
  e.g. its Tailscale name or a LAN name. Agents are told to call the board
  back on it.
- `AGENT_BOARD_PUBLISH_IP` (recommended): the IP that name resolves to
  (`tailscale ip -4`, or the host's fixed LAN IP). The port is published
  there only. Leave it out to publish on every interface of the host; that
  also exposes the board to the host's LAN, and to the internet if the host
  is reachable from there.
- `AGENT_BOARD_IMAGE`: pin a version such as `:0.9.4` to upgrade only when you
  choose. `:edge` follows master; `:sha-<commit>` pins one merge, for
  rolling back.

Check it is up with `docker compose ps` (it should say `healthy`), then open
`http://<AGENT_BOARD_HOST>:8900` and sign in with the token from `.env`. Next,
give the board its SSH key (below).

## How it differs from a native board

- **Address.** Agents call the board back on `AGENT_BOARD_HOST`, the Docker
  host's name, e.g. its Tailscale name. That address belongs to the host, not the container,
  so the board listens on `0.0.0.0` inside the container (`--listen`,
  AC-HOST-4). Compose publishes port 8900 on `AGENT_BOARD_PUBLISH_IP`, which
  should be the IP that the name resolves to, or on every interface of the
  host when it is unset.
- **Machines are all SSH.** Inside the container, "this machine" is the
  container. Register the Docker host as an SSH machine, like any other.
- **State is one volume.** `agent-board_data` holds `control.db`, the vault
  key, logs, the board's SSH key and its `known_hosts`. Back it up, and keep
  it when you rebuild.
- **SDK source is git.** An installed board has no working tree to build a
  wheel from, so agents install the SDK from git (`default_sdk_source` falls
  back to `git`).

## Build from source

To build the image yourself, copy the repository to the Docker host. Then,
in this directory:

```bash
cp env.example .env          # set AGENT_BOARD_HOST (and AGENT_BOARD_PUBLISH_IP)
sed -i '' "s/^AGENT_BOARD_TOKEN=.*/AGENT_BOARD_TOKEN=$(openssl rand -hex 24)/" .env
chmod 600 .env
docker compose up -d --build
```

## The board's SSH key

Give the board an SSH key, and authorize its public key on every machine it
will manage:

```bash
docker compose exec board sh -c \
  'mkdir -p ~/.agent-board/ssh && ssh-keygen -t ed25519 -N "" -C agent-board -f ~/.agent-board/ssh/id_ed25519'
docker compose exec board cat .agent-board/ssh/id_ed25519.pub   # append to ~/.ssh/authorized_keys on each machine
```

When you register a machine, leave its SSH key empty: the board's own key is
the default (`ssh_config`).

**Copy board SSH key** on the board's Machines screen copies the same public
key, so you can skip the `cat`.

Open `http://<AGENT_BOARD_HOST>:8900` and sign in with the token from `.env`.

## Update

With a published image, set `AGENT_BOARD_IMAGE` to the new version (or keep
`:latest`, or `:edge` to follow master), then run
`docker compose pull && docker compose up -d`. From
source, copy the new source to the host and run `docker compose up -d --build`.
Either way, the volume is kept.

## Moving an existing board in

1. Stop the old board. Copy its database without the WAL in flight:
   `sqlite3 ~/.agent-board/control.db ".backup /tmp/control.db"`.
2. Copy it into the volume:
   `docker compose cp /tmp/control.db board:/home/board/.agent-board/control.db`,
   plus `secret.key` (the vault key) if the old board has one. Then `docker compose restart board`.
3. Machines registered as local, and any SSH key paths from the old host,
   no longer apply: edit those machines in the board.
4. Reinstall each agent from the board. Reinstall rewrites its
   `AGENT_BOARD_URL` and token to point at the new board.
