# Installing agents on a machine — design spec

How an agent becomes a long-running service on a macOS or Linux machine. The
board runs these scripts over SSH ([agent-board/machines.md](agent-board/machines.md));
people can run them by hand too. User guide: [../deployment.md](../deployment.md).

Code: `install.sh` (installs agent-board itself), `packaging/deploy/`
(installs one agent), `Dockerfile`, `build-docker.sh`,
`run_agent_board.sh`, `run_ui.sh`.

## `install.sh`

**Does:** the one-line installer for agent-board, fetched from GitHub
(`raw.githubusercontent.com/…/master/install.sh`) and piped to bash. Not to be
confused with `packaging/deploy/install.sh`, which installs one agent.

**Rules:**

- DEPLOY-CTL-1: Runs as the current user only; refuses root. Supports macOS
  and Linux.
- DEPLOY-CTL-2: The whole script is one function called on the last line, so
  a download cut short runs nothing.
- DEPLOY-CTL-3: Installs `uv` from astral.sh when missing (unless
  `--no-uv-install`), then installs the SDK as a uv tool from git
  (`--ref`, default `master`; `--source` for a local path or wheel) with
  `--force`, so running it again upgrades.
- DEPLOY-CTL-4: Starts `declarative-agent board --host H --port P` as a
  background service that restarts on failure and starts again at login: a
  LaunchAgent (`com.declarative-agent.board`) on macOS, a systemd user unit
  (`agent-board`) on Linux, which warns when lingering is off.
  `--no-service` installs the command only.
- DEPLOY-CTL-5: Defaults `--host 127.0.0.1`, `--port 8900`. `--host` is the
  board's one address (AC-HOST-1), so `0.0.0.0` / `::` are refused with how to
  find the right one. Any non-loopback host gets a token, generated once into
  `~/.agent-board/token` (0600) and passed to the service; service files are
  written 0600 because they hold it.
- DEPLOY-CTL-6: After starting, it waits up to 30 s for `/healthz` and fails
  with where to look when the service does not answer.
- DEPLOY-CTL-9: The service runs `declarative-agent board`. A service left
  under the old names (`com.declarative-agent.control`, `agents-control`) is
  removed on install and on uninstall, since it would hold the same port. A
  board whose database is only in `~/.agents-control` keeps using it — decided
  by where `control.db` is, not by which folder exists (AC-STORE-11).
- DEPLOY-CTL-7: `--uninstall` removes the service and the uv tool and keeps
  `~/.agent-board` (the board's data).
- DEPLOY-CTL-8: `--dry-run` prints every step and changes nothing, not even
  creating `~/.agent-board`.

**Tests:** `tests/test_board_installer.py`.

## `packaging/deploy/install.sh`

**Does:** creates or updates one agent: its folder, Python environment,
config and a supervisord program, then starts it and reports the result.

**Rules — layout:**

- DEPLOY-INST-1: Agents live under `AGENTS_ROOT`: `~/.declarative-agent` for a
  user, `/opt/declarative-agent` for root. One folder per agent
  (`--prefix` overrides) holding `agent.yaml`, `instructions.md`,
  `run_server.py`, `.env` (mode 0600), `python/` (its own runtime,
  DEPLOY-INST-15), `.venv/`, `skills/`, `workspace/`, `logs/` and
  `.agent-meta` (JSON about the install).
- DEPLOY-INST-2: One supervisord per machine, in `AGENTS_ROOT/supervisor`,
  runs every agent. Each agent is one program file in `conf.d/`, with
  `autostart` and `autorestart` on.
- DEPLOY-INST-3: A reinstall keeps `agent.yaml`, `instructions.md`,
  `workspace/` and the port unless `--force`. `.env` is replaced only when
  `--env-file` is given.

**Rules — what gets installed:**

- DEPLOY-INST-4: `--source git` (default, branch `master`), `release`, or
  `wheel` (a file on this machine). A wheel is always force-reinstalled,
  because its version does not change while code is being worked on. The
  SDK is always installed with its `mcp` extra, so an agent can be given MCP
  servers without a reinstall.
- DEPLOY-INST-5: When a `uv` step fails, the error includes the last 20 lines
  of what it printed.

**Rules — address and port:**

- DEPLOY-INST-6: `--port` or the next free port from 8000.
- DEPLOY-INST-7: `--host` (default `0.0.0.0`) is tried with a real bind before
  anything is configured. An address this machine does not have stops the
  install with the machine's real addresses listed.
- DEPLOY-INST-8: The published address is `--advertise-host`, else the bind
  address when it is a single interface, else the address of the default
  route. Never `0.0.0.0`.

**Rules — starting and reporting:**

- DEPLOY-INST-9: Before starting, the agent is built once from `agent.yaml`; a
  config that cannot be built, or a missing credential, makes the install
  "not ready" and the program is left stopped.
- DEPLOY-INST-10: After starting, it waits (at most 15 s) for supervisord to
  leave STARTING. Not RUNNING means not ready, with the last error line from
  the agent's stderr log as the reason.
- DEPLOY-INST-11: Exit status 0 = ready, 3 = installed but not ready, 1 =
  usage or install failure. With `--json` the result object is printed in the
  ready and not-ready cases alike (`ready`, `problems`, `url`, `port`,
  `prefix`, `service_state`, …).
- DEPLOY-INST-12: `--list` prints every installed agent's `.agent-meta` as a
  JSON array.

**Rules — supervisord and boot:**

- DEPLOY-INST-13: Where logind kills a user's processes at logout and
  lingering is on, supervisord runs as a systemd user unit so it outlives the
  SSH session.
- DEPLOY-INST-14: `--enable-at-boot` makes supervisord start at boot (a
  systemd unit on Linux, a launchd job on macOS). It is safe to repeat: an
  unchanged unit that is already running is left alone; otherwise the running
  supervisord is handed over to the boot service. If the boot service does
  not bring supervisord up, it is started directly, so agents are never left
  down. Without lingering on Linux, boot start is skipped with a warning.

**Rules — runtime and firewall:**

- DEPLOY-INST-15: An install depends on nothing on the machine but `bash` and
  `curl` or `wget`. Everything else is downloaded into the agents root and
  used from there only:
  - **uv**: the pinned `UV_VERSION`, in `AGENTS_ROOT/.uv/bin` (Astral's
    installer with `UV_UNMANAGED_INSTALL`, so no shell profile or
    `~/.local/bin` is touched), with its own cache, ignoring any uv on PATH
    and any `uv.toml` (`UV_NO_CONFIG`). It is replaced when its version is
    not `UV_VERSION`. Its `uvx` is on the agents' PATH for MCP servers.
  - **Python**: each agent's own runtime in `<prefix>/python`, and
    supervisord's in `AGENTS_ROOT/supervisor/python`, by `uv python install`
    (python-build-standalone, which links only to the OS's libraries). Only
    a stable build is used; never a system Python or uv's shared runtimes.
  - **venvs**: each built on its own runtime. An agent's `.venv` on any other
    Python is rebuilt; supervisord's only while supervisord is stopped, as
    its running process loads modules from it.
  The JSON result names the agent's runtime as `python`.
- DEPLOY-INST-16: On macOS with the application firewall on, the agent's
  runtime, which nothing else runs, is allowed incoming connections, as root
  or with password-less sudo. The firewall allows programs, not ports, and an
  agent under supervisord never sees its prompt: unapproved, it answers on its
  own machine while every other machine times out. Without the rights to
  approve it, the install still succeeds, with a `warnings` entry in the JSON
  result giving the exact command to run. The board shows it in the create
  or reinstall message, which stays open until clicked.
  **Known gap:** allowing it is not always enough. The downloaded runtime is
  ad-hoc signed, and the firewall cannot identify a running ad-hoc binary
  (`socketfilterfw` logs error -67065), so connections from other machines can
  still be dropped with the allow rule in place (seen on macOS 13). Not yet
  solved; candidates are re-signing the runtime with an identifier at install,
  or serving the agent behind something the firewall does identify.

## `packaging/deploy/uninstall.sh`

**Does:** removes an agent's supervisord program, and with `--purge` its
folder too.

**Rules:**

- DEPLOY-UNINST-1: `--purge` refuses any folder that does not look like an
  agent install.
- DEPLOY-UNINST-2: `--json` prints one result object; `--list` lists installed
  agents.

## `Dockerfile`

**Does:** a two-stage `python:3.14-slim` image that runs an agent
(`python agent.py`, port 10004).

**Status: unmaintained.** The Docker files predate the self-contained
installer and are not tested. Known inconsistencies: the image `pip install`s
the SDK (which the installer avoids, see [deployment.md](../deployment.md));
`examples/docker/docker-compose.yaml` mounts `agent.yaml` at `/app/agent.yaml`
while the image runs from `/app/agent`, and publishes 8000 against the
image's 10004; `run_ui.sh` says it mounts the folder but has no `-v`, and
hard-codes a Cloud Run `VITE_AGENT_URL`. Use the installer
([deployment.md](../deployment.md)) or agent-board instead.

## `packaging/docker/agent-board/Dockerfile`

**Does:** the agent-board image, run by `compose.yaml` beside it on a Docker
host on the tailnet. The user guide is the `README.md` in the same directory.

**Rules:**

- DEPLOY-BOARD-1: The build context is the repository root. The SDK is built
  into a wheel from that tree and installed with its `mcp` extra, using `uv`
  (pip's resolver gives up on this dependency tree). The image
  adds `openssh-client` and nothing else: an installed board installs agents
  from git (`default_sdk_source` falls back to `git`), so at run time it needs no `uv`,
  git or node. `Dockerfile.dockerignore` replaces the root `.dockerignore`,
  which drops the `README.md` that pyproject needs.
- DEPLOY-BOARD-2: Runs as the unprivileged user `board`. All of the board's
  state is in one volume at `~/.agent-board`: `control.db`, `secret.key`,
  logs, and the board's SSH key and `known_hosts`, which `ssh_config` points
  ssh at. A rebuild keeps all of it.
- DEPLOY-BOARD-3: Runs `board --host $AGENT_BOARD_HOST --listen 0.0.0.0`
  (AC-HOST-4). The host's Tailscale name is not the container's, so the board
  listens on every interface of the container and tells agents the name.
  Compose publishes 8900 on `AGENT_BOARD_PUBLISH_IP`, or on every interface
  of the host (`0.0.0.0`) when that is unset; the docs recommend setting it,
  since every interface includes the LAN. It requires
  `AGENT_BOARD_TOKEN` (AC-SERVER-1).
- DEPLOY-BOARD-4: Inside the container, "this machine" is the container, so
  every managed machine, the Docker host included, is an SSH machine.
- DEPLOY-BOARD-5: CI (`.github/workflows/release.yml`, job `docker`) builds
  the image for amd64 on every push and PR, and starts it as compose does. It
  passes when `/healthz` answers and `/api/state` returns 401 without the
  token. A `v*` tag also pushes it for amd64 and arm64 to
  `ghcr.io/<owner>/agent-board`, tagged `<version>`, `<major>.<minor>` and
  `latest`. The push happens after the wheel job's tag/version check and
  before the release is created; the release notes start with the
  `docker pull` line. A push to master also pushes it, tagged `edge` and
  `sha-<short commit>`, never `latest` or a version; a pull request never
  pushes. The run summary lists a `docker pull` line per tag. `compose.yaml` runs `$AGENT_BOARD_IMAGE` when it is set,
  otherwise it builds locally.

## `build-docker.sh`

**Does:** builds the image `declarative-agent:<tag>` with `docker buildx`.

## `run_agent_board.sh`

**Does:** starts agent-board from a checkout on this Mac's Tailscale address,
port 8900 (`declarative-agent board --host 100.100.133.22`). Needs
`AGENT_BOARD_TOKEN` in the environment (AC-SERVER-1). A developer
convenience; the address is this machine's.

## `run_ui.sh`

**Does:** runs the A2UI dev server in a container on port 5173
([a2ui.md](a2ui.md)).
