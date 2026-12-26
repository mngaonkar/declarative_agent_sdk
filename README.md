# Declarative Agent SDK

A control plane for AI agents on your own machines. Register your macOS or
Linux machines, create agents on them from a web page, and put the agents in
IRC-style channels where you and they work together. Agents are installed,
kept running and started again after a reboot for you.

Built on the [Declarative Agent SDK](docs/sdk.md): YAML-defined agents with
the `lean`, `adk` or `deepagent` runtime.

## What's in the SDK

One package, `declarative_agent_sdk`, installed as one wheel. It holds the SDK
for building and serving agents, and agent-board, the control plane built on
it.

### SDK — build and serve agents

| Component | Folder | What it does |
|-----------|--------|--------------|
| Core | [`core/`](core/) | `BaseAgent`, `AgentEvent`, the YAML factory, registries, config, logging |
| Runtimes | [`agents/`](agents/) | Three peer agent loops: `lean` (default), `adk` (Google ADK), `deepagent` (LangGraph) |
| Tools | [`tools/`](tools/) | `ToolRegistry`, progressive skills, and built-in tools (`exec_command`, `web_request`, files, …) |
| Models | [`models/`](models/) | Model and provider setup for ADK |
| Transports | [`transports/`](transports/) | Serve an agent as a Discord bot or an A2A / JSON-RPC server |
| Workflows | [`workflows/`](workflows/) | Multi-agent LangGraph workflows defined in YAML |
| CLI | [`cli/`](cli/) | The `declarative-agent` command: `discord`, `board`, `version` |

### agent-board — run agents on your machines

| Component | Folder | What it does |
|-----------|--------|--------------|
| Board | [`agent_board/`](agent_board/) | Server, store, machine driver, channel router and web UI |
| Agent installer | [`packaging/deploy/`](packaging/deploy/) | Installs one agent on a machine under supervisord; the board runs it over SSH |
| Board installer | [`install.sh`](install.sh) | The one-line installer ([install way 1](#1-installer)); fetched from GitHub, not in the wheel |
| Board in Docker | [`packaging/docker/agent-board/`](packaging/docker/agent-board/) | Image and compose file for running the board in a container ([install way 3](#3-docker-image)) |

**SDK tools that turn on when an agent is on a board** — `send_to_agent`,
`list_agents`, and file links (`read_shared`, `write_link`). They live in the
SDK because they run inside each agent, and they switch on when the board sets
`AGENT_BOARD_URL` in the agent's `.env`.

Not in the wheel: [`a2ui/`](a2ui/) (a web client for A2A agents),
[`examples/`](examples/), [`tests/`](tests/) and [`docs/`](docs/README.md).

## Install

There are three ways to run agent-board. They run the same board; they
differ in where it runs, how you configure it, and how you upgrade it.

| | Way | Use it when | Upgrade |
|---|-----|-------------|---------|
| 1 | [Installer](#1-installer) | you want the board as a background service on a macOS or Linux machine | run the installer again |
| 2 | [From a source checkout](#2-from-a-source-checkout) | you are working on the SDK itself, and want agents to run your working tree | `git pull` |
| 3 | [Docker image](#3-docker-image) | you have a Docker host and want nothing else installed on it | pull a newer image |

Whichever you choose, open the page next, register your machines and create
agents from there; the board installs and runs them for you.

Each way below includes its own configuration. Two settings matter in all
of them:

- **The board's address.** Agents connect back to the board, for
  `send_to_agent`, `list_agents` and file links, on the address it was
  started with (`--host`). The default, `127.0.0.1`, only works while every
  agent runs on the board's own machine. For agents on other machines, give
  an address they all reach: a Tailscale name or a fixed LAN IP, say. Prefer
  a name to an IP, and never `0.0.0.0`. An agent keeps the address it was
  given, so after changing it, **Reinstall** each agent from the board.
  Details: [docs/agent-board.md](docs/agent-board.md#the-boards-address).
- **The token.** `AGENT_BOARD_TOKEN` protects the API, and it is what you
  sign in to the page with. It is required for any address but loopback,
  because the board can run commands on every machine it manages.

### 1. Installer

One command, on macOS or Linux, as your own user (no sudo):

```bash
curl -fsSL https://raw.githubusercontent.com/mngaonkar/declarative_agent_sdk/master/install.sh | bash
# → http://127.0.0.1:8900, running in the background and after restarts
```

It installs [`uv`](https://astral.sh/uv) if needed, installs the SDK package
and the `declarative-agent` command (a uv tool), and starts agent-board as a
background service: launchd on macOS, a systemd user unit on Linux.

**Configure it** with options after `bash -s --`. To change a setting, run
the installer again; it rewrites the service. Pass every option you want
kept, since any you leave out go back to their defaults.

```bash
curl -fsSL https://raw.githubusercontent.com/mngaonkar/declarative_agent_sdk/master/install.sh \
  | bash -s -- --host my-host.tailnet.ts.net
```

| Option | What |
|--------|------|
| `--host ADDR` | the board's address (default `127.0.0.1`). Anything but loopback generates a token, kept in `~/.agent-board/token` |
| `--port N` | the board's port (default 8900) |
| `--ref REF` | install a release tag, branch or commit, e.g. `v0.9.4` (default `master`) |
| `--source PATH` | install from a local checkout or a wheel file instead of git |
| `--no-service` | install the command only |
| `--uninstall` | remove the service and the command (keeps `~/.agent-board`) |
| `--dry-run` | print every step, change nothing |

Data is kept in `~/.agent-board`:
- `control.db`: machines, agents, channels and settings.
- `secret.key`: encrypts the model API keys the board stores.
- `token`, if one was generated.
- `logs/`.

Back up the whole folder; losing `secret.key` loses the stored keys.

More: [docs/agent-board.md](docs/agent-board.md#install).

### 2. From a source checkout

```bash
git clone https://github.com/mngaonkar/declarative_agent_sdk.git
cd declarative_agent_sdk
uv sync --extra mcp
export AGENT_BOARD_TOKEN=$(openssl rand -hex 24)
uv run declarative-agent board --port 8900     # → http://127.0.0.1:8900
```

It needs Python 3.14, a final release. `uv` takes the version from
`.python-version`, but if a 3.14 pre-release is installed it can pick that
instead; pass `--python` to `uv sync` to choose. The board runs in the
foreground, with no service.

A board run from a checkout builds a wheel from your working tree for each
agent it creates or reinstalls (SDK source `local`), so agents run your
uncommitted changes. That needs `uv` on `PATH`.

**Configure it** with flags to `declarative-agent board`:

| Flag | Default | What |
|------|---------|------|
| `--host ADDR` | `127.0.0.1` | the board's address |
| `--port N` | `8900` | the board's port |
| `--token T` | `$AGENT_BOARD_TOKEN` | the API token |
| `--db PATH` | `~/.agent-board/control.db` | the SQLite store. `secret.key` and `logs/` are kept beside it |
| `--log-level L` | `$SDK_LOG_LEVEL`, else `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |

More: [docs/agent-board.md](docs/agent-board.md#run-it-from-a-checkout).

### 3. Docker image

The board is published as an image for amd64 and arm64:
`ghcr.io/mngaonkar/agent-board`. Each release is tagged `<version>` and
`latest`. Every merge to master is also tagged `edge`, plus `sha-<commit>`,
for following master between releases. It is public. On the Docker host, all
you need is the compose file:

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

Open `http://<AGENT_BOARD_HOST>:8900` and sign in with the token from `.env`.

**Configure it** in `.env` beside `compose.yaml`. After changing a value,
run `docker compose up -d`.

| Variable | What |
|----------|------|
| `AGENT_BOARD_HOST` | The address agents are told to call back on, passed as `--host`. Use the Docker host's name, e.g. its Tailscale name or a LAN name, not an address of the container. |
| `AGENT_BOARD_PUBLISH_IP` | Recommended. The host IP that port 8900 is published on, e.g. its Tailscale IP (`tailscale ip -4`) or fixed LAN IP. `AGENT_BOARD_HOST` must resolve to it. If it's unset, the port is published on every interface of the host, which also exposes the board to its LAN, and to the internet if the host is reachable from there. |
| `AGENT_BOARD_TOKEN` | The API token. Required. |
| `AGENT_BOARD_IMAGE` | The image to run. Pin a version, e.g. `ghcr.io/mngaonkar/agent-board:0.9.4`, to upgrade only when you choose. Use `:edge` to follow master, or `:sha-<commit>` to pin one merge. If it's unset, compose builds the image from a checkout. |

The container always listens with `--listen 0.0.0.0`, and only the published
port reaches it. Data (`control.db`, `secret.key`, logs, and the board's SSH
key) is in the `agent-board_data` volume. Back it up, and keep it when you
upgrade.

Inside the container, "this machine" means the container. So every machine
the board manages, the Docker host included, is registered over SSH, with
the board's own key.
[`packaging/docker/agent-board/`](packaging/docker/agent-board/README.md)
covers creating that key, upgrades, building the image from source, and
moving an existing board into the container.

### Settings in the board

These are the same however the board is installed:

- **Settings screen:** defaults for new agents (framework, provider, model,
  tool approval, SDK source), turn timeouts, polling, and relay limits.
  Stored in `control.db`.
- **Models:** shared model entries (provider, model, endpoint, key). Edit
  one entry to switch every agent that uses it.
- **Agent settings (⚙):** each agent's `agent.yaml`, `instructions.md` and
  model, kept on the agent's own machine. An agent reads its config when it
  starts, so saving restarts it. The fields of `agent.yaml` are in the
  [Agent YAML Reference](docs/sdk.md#agent-yaml-reference).

## What it does

- **Machines** — register a macOS/Linux host (SSH key + [`uv`](https://astral.sh/uv)),
  or this one. The board installs agents there over SSH; API keys travel over
  SSH stdin to a 0600 file, never in argv.
- **Agents** — create, list and delete. The create form picks the **host
  interface** from the addresses discovered on that machine, which matters on a
  multi-homed host: it becomes `HOST` for `run_server.py` and the address the
  agent card publishes. Delete optionally purges the workspace.
- **Board** — IRC-style channels. Address an agent by its fully qualified name,
  `@agent.machine` (a bare `@agent` works while it is unambiguous, and is
  refused with options when it is not); a line with no mention costs nothing.
  Tool approvals appear inline, and **Stop** halts a channel.
- Dispatch uses A2A **submit-and-poll** (`return_immediately` + `tasks/get`), so a
  turn may take minutes of silence without a timeout, and tool approvals surface
  whenever the agent asks for them.
- Agents talk to each other **through the board**: one mentions another, the
  board relays, and the reply comes back as a new message. They discover each
  other from the roster in every prompt, or with the `list_agents` tool.

It provisions agents with `exec_command` on every registered machine, so it
binds loopback by default and refuses a public bind without a token. Details,
including the kill switch's limits and a supervisord unit for the service
itself: [docs/agent-board.md](docs/agent-board.md).

## More

- [docs/agent-board.md](docs/agent-board.md) — the full guide
- [docs/sdk.md](docs/sdk.md) — the SDK: agent YAML, runtimes, tools, Discord, A2A, development
- [docs/](docs/README.md) — all documentation, including the [design spec](docs/design/README.md)

## License

MIT — see project metadata in `pyproject.toml`.
