# agent-board in Docker

Runs the board in a container on a Docker host that is on your tailnet. For a
board run directly on a machine, use the one-line installer instead
([../../../docs/deployment.md](../../../docs/deployment.md)).

## How it differs from a native board

- **Address.** Agents call the board back on `AGENT_BOARD_HOST`, the Docker
  host's Tailscale name. That address belongs to the host, not the container,
  so the board listens on `0.0.0.0` inside the container (`--listen`,
  AC-HOST-4). Compose publishes port 8900 on `AGENT_BOARD_PUBLISH_IP` only,
  which should be the Tailscale IP that the name resolves to.
- **Machines are all SSH.** Inside the container, "this machine" is the
  container. Register the Docker host as an SSH machine, like any other.
- **State is one volume.** `agent-board_data` holds `control.db`, the vault
  key, logs, the board's SSH key and its `known_hosts`. Back it up, and keep
  it when you rebuild.
- **SDK source is git.** An installed board has no working tree to build a
  wheel from, so agents install the SDK from git (`default_sdk_source` falls
  back to `git`).

## Install

Copy the repository to the Docker host. Then, in this directory:

```bash
cp env.example .env          # set AGENT_BOARD_HOST and AGENT_BOARD_PUBLISH_IP
sed -i '' "s/^AGENT_BOARD_TOKEN=.*/AGENT_BOARD_TOKEN=$(openssl rand -hex 24)/" .env
chmod 600 .env
docker compose up -d --build
```

Give the board an SSH key, and authorize its public key on every machine it
will manage:

```bash
docker compose exec board sh -c \
  'mkdir -p ~/.agent-board/ssh && ssh-keygen -t ed25519 -N "" -C agent-board -f ~/.agent-board/ssh/id_ed25519'
docker compose exec board cat .agent-board/ssh/id_ed25519.pub   # append to ~/.ssh/authorized_keys on each machine
```

When you register a machine, leave its SSH key empty: the board's own key is
the default (`ssh_config`).

Open `http://<AGENT_BOARD_HOST>:8900` and sign in with the token from `.env`.

## Update

Copy the new source to the host, then run `docker compose up -d --build`. The
volume is kept.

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
