#!/usr/bin/env bash
#
# Create a lean A2A agent as a background service. Non-interactive: every input
# is a flag, so an orchestrating agent can provision sub-agents unattended.
#
# Needs nothing but this one file. The SDK is installed from GitHub, and
# agent.yaml, instructions.md, run_server.py and the service unit are generated
# from the flags. No repository checkout is involved.
#
#   ./install.sh --name researcher --provider openai --model gpt-4o-mini
#   ./install.sh --name coder --provider vllm --endpoint http://10.0.0.147:11434/v1 \
#                --model qwen2.5-coder:latest --json
#   ./install.sh --list
#
# Several agents coexist on one machine: each gets its own directory, venv
# and port, and all of them run as programs under a single supervisord that
# this script installs and starts on first use. Omit --port and the next free
# one is allocated.
#
# supervisord replaces per-agent systemd units and launchd jobs: one mechanism
# on both platforms, no root needed, and adding an agent is a config drop plus
# `supervisorctl update` rather than daemon-reload or bootstrap/kickstart.
#
# Secrets are never passed on the command line, where `ps` would expose them.
# The provider's key is read from this script's own environment, or seeded from
# a file with --env-file.
#
# Requires: bash, and curl or wget. Everything else — uv, Python, the SDK and
# supervisord — is downloaded into the agents root and used from there only
# (DEPLOY-INST-15), so what is on the machine does not change how agents run.

set -euo pipefail

PYTHON_VERSION="3.14"          # pinned: several dependencies have no 3.15 wheels
# The uv this script downloads and uses, whatever uv the machine may have: a
# known version is what makes installs repeatable. An old one offered only a
# crashing Python 3.14 alpha; a newer one is a deliberate bump here.
UV_VERSION="0.13.13"
# A supervised agent gets this PATH and nothing else — a login shell's PATH is
# not inherited. /Library/TeX/texbin is here because an agent asked to turn
# Markdown into a PDF finds pandoc on the Homebrew prefix and then fails on a
# missing pdflatex, which reads as "no toolchain installed".
SERVICE_PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:/Library/TeX/texbin:/snap/bin:$HOME/.local/bin"

REPO_URL="https://github.com/mngaonkar/declarative_agent_sdk"
GIT_URL="git+${REPO_URL}.git"
DEFAULT_GIT_REF="master"
DEFAULT_RELEASE="0.9.3"
DEFAULT_PORT_BASE=8000
PORT_SCAN_LIMIT=200
META_FILE=".agent-meta"

# supervisord's own home, shared by every agent this script installs.
SUPERVISOR_DIRNAME="supervisor"
BOOT_LABEL="com.declarative-agent.supervisor"
BOOT_UNIT="declarative-agent-supervisor"

# :-$0 keeps `set -u` happy when the script is piped (ssh ... 'bash -s' < install.sh),
# which is how agent-board provisions a remote machine.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || echo .)"
if [ -f "$SCRIPT_DIR/uninstall.sh" ]; then
  UNINSTALL_HINT="$SCRIPT_DIR/uninstall.sh"
else
  UNINSTALL_HINT="$REPO_URL/blob/master/packaging/deploy/uninstall.sh"
fi

# Progress goes to stderr so that --json owns stdout and a caller can parse it
# without filtering.
info() { printf '%s\n' "$*" >&2; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }

# Run a step quietly; if it fails, die with $1 plus the end of what it printed.
# A bare "installing ... failed" left nothing to act on when it happened on a
# remote machine, since agent-board only ever sees this script's stderr.
quiet_or_die() {
  local what="$1" out
  shift
  if ! out="$("$@" 2>&1)"; then
    die "$what
$(printf '%s\n' "$out" | tail -n 20 | sed 's/^/    /')"
  fi
}

# --- platform --------------------------------------------------------------

OS="$(uname -s)"
IS_ROOT=0
[ "$(id -u)" -eq 0 ] && IS_ROOT=1

# One layout everywhere: /opt/declarative-agent as root, ~/.declarative-agent
# otherwise, on Linux and macOS alike. Not ~/Library/Application Support (a
# space in the path would need escaping in the plist, the unit and every
# command that follows), and no longer $XDG_DATA_HOME on Linux, so a path seen
# on one machine means the same thing on the next.
#
# Linux agents installed before that change live in
# ${XDG_DATA_HOME:-~/.local/share}/declarative-agent. While that root exists
# and the new one does not, keep using it: switching underneath it would hide
# those agents from --list, from port allocation and from uninstall.sh, and
# start a second supervisord beside the first. To move: uninstall those
# agents, stop that supervisord, remove the old root, then reinstall.

case "$OS" in
  Linux|Darwin) ;;
  *) die "unsupported platform: $OS (Linux and macOS only)" ;;
esac

if [ "$IS_ROOT" -eq 1 ]; then
  AGENTS_ROOT="/opt/declarative-agent"
else
  AGENTS_ROOT="$HOME/.declarative-agent"
  LEGACY_ROOT="${XDG_DATA_HOME:-$HOME/.local/share}/declarative-agent"
  if [ "$OS" = "Linux" ] && [ ! -d "$AGENTS_ROOT" ] && [ -d "$LEGACY_ROOT" ]; then
    AGENTS_ROOT="$LEGACY_ROOT"
    printf 'warning: %s\n' "using legacy agents root $LEGACY_ROOT (new installs use ~/.declarative-agent; to move, uninstall these agents, stop their supervisord, remove $LEGACY_ROOT and reinstall)" >&2
  fi
fi

# --- the installer's own uv (DEPLOY-INST-15) ---------------------------------
#
# Downloaded into the agents root on first use and the only uv this script
# runs: not one on PATH, not the machine's uv.toml (UV_NO_CONFIG), not its
# shared cache. Agents' MCP servers run through it too (`uvx`, on the service
# PATH below).
UV_HOME="$AGENTS_ROOT/.uv"
UV_BIN="$UV_HOME/bin/uv"
SERVICE_PATH="$UV_HOME/bin:$SERVICE_PATH"
UV_READY=0

ensure_uv() {
  [ "$UV_READY" -eq 1 ] && return 0
  if [ ! -x "$UV_BIN" ] || [ "$("$UV_BIN" --version 2>/dev/null | awk '{print $2}')" != "$UV_VERSION" ]; then
    local url="https://astral.sh/uv/$UV_VERSION/install.sh" fetch out
    if command -v curl >/dev/null 2>&1; then
      fetch="curl -LsSf --retry 3 $url"
    elif command -v wget >/dev/null 2>&1; then
      fetch="wget -qO- $url"
    else
      die "downloading uv needs curl or wget, and this machine has neither"
    fi
    mkdir -p "$UV_HOME/bin"
    # UV_UNMANAGED_INSTALL: put uv exactly there, and touch no shell profile.
    # shellcheck disable=SC2086
    if ! out="$($fetch | env UV_UNMANAGED_INSTALL="$UV_HOME/bin" sh 2>&1)"; then
      die "could not download uv $UV_VERSION from $url
$(printf '%s\n' "$out" | tail -n 20 | sed 's/^/    /')"
    fi
    [ -x "$UV_BIN" ] || die "the uv installer left no uv at $UV_BIN"
    info "  installed uv $UV_VERSION in $UV_HOME"
  fi
  UV_READY=1
}

# Every `uv` in this script is this one.
uv() {
  ensure_uv
  env -u VIRTUAL_ENV UV_NO_CONFIG=1 UV_CACHE_DIR="$UV_HOME/cache" \
    UV_PYTHON_DOWNLOADS=automatic "$UV_BIN" "$@"
}

# A Python runtime of our own in $1 (python-build-standalone, which links only
# to the OS's libraries), installed on first use; prints its executable.
# Not `uv python find`: it prefers an active venv or a system Python.
private_python() {
  local dir="$1" exe
  exe="$(stable_python_in "$dir")"
  if [ -z "$exe" ]; then
    ensure_uv
    quiet_or_die "could not install python $PYTHON_VERSION in $dir" \
      uv_python_install "$dir"
    exe="$(stable_python_in "$dir")"
    [ -n "$exe" ] || die "uv $UV_VERSION installed no stable python $PYTHON_VERSION in $dir"
    info "  installed a private python runtime: $exe"
  fi
  printf '%s\n' "$exe"
}

uv_python_install() {
  # UV_PYTHON_BIN_DIR keeps `python3.14` links out of ~/.local/bin, where
  # newer uv versions put them by default.
  UV_PYTHON_INSTALL_DIR="$1" UV_PYTHON_BIN_DIR="$1/bin" uv python install "$PYTHON_VERSION"
}

stable_python_in() {
  # The newest stable build of $PYTHON_VERSION in $1. `|| true` throughout:
  # finding nothing is an answer, and under `set -euo pipefail` grep's
  # "no match" status would end the script.
  ls -d "$1"/cpython-"$PYTHON_VERSION"*/bin/python"$PYTHON_VERSION" 2>/dev/null \
    | grep -v -e freethreaded -e '[0-9]a[0-9]' -e '[0-9]b[0-9]' -e '[0-9]rc[0-9]' \
    | sort -V | tail -n 1 || true
}

# A venv in $1 on the python $2; one on any other runtime is rebuilt.
venv_on() {
  local venv="$1" python="$2" base
  if [ -x "$venv/bin/python" ]; then
    base="$("$venv/bin/python" -c 'import sys; print(sys.base_prefix)' 2>/dev/null || true)"
    if [ -n "$base" ]; then
      case "$python" in
        "$base"/*) return 0 ;;
      esac
    fi
    info "  rebuilding $venv on its own python (was: ${base:-unusable})"
    rm -rf "$venv"
  fi
  ensure_uv
  quiet_or_die "could not create a python $PYTHON_VERSION venv at $venv" \
    uv venv --python "$python" "$venv"
}

SUPERVISOR_HOME="$AGENTS_ROOT/$SUPERVISOR_DIRNAME"
SUPERVISOR_VENV="$SUPERVISOR_HOME/.venv"
SUPERVISOR_CONF="$SUPERVISOR_HOME/supervisord.conf"
SUPERVISOR_CONFD="$SUPERVISOR_HOME/conf.d"
SUPERVISOR_SOCK="$SUPERVISOR_HOME/s.sock"

# --- options ---------------------------------------------------------------

NAME=""
DESCRIPTION=""
FRAMEWORK="lean"
PROVIDER="openai"
MODEL=""
ENDPOINT_URL=""
ENDPOINT_SET=0
BIND_HOST="0.0.0.0"
ADVERTISE_HOST=""
PORT=""
PORT_BASE="$DEFAULT_PORT_BASE"
PREFIX=""
SOURCE_KIND="git"
GIT_REF="$DEFAULT_GIT_REF"
RELEASE_VERSION="$DEFAULT_RELEASE"
WHEEL_FILE=""
INSTRUCTIONS=""
INSTRUCTIONS_FILE=""
TOOLS="web_request,exec_command"
APPROVAL="true"
ENV_FILE=""
SERVICE=1
START=1
ENABLE_AT_BOOT=0
FORCE=0
JSON=0
LIST=0
SERVICE_USER=""

usage() {
  cat <<USAGE
Create a lean A2A agent as a background service.

  install.sh --name NAME [options]
  install.sh --list

Identity:
  --name NAME            required; [a-z0-9_-], used for the directory, the
                         service name and the metadata key
  --description TEXT     one line for the agent card
  --prefix DIR           install directory (default $AGENTS_ROOT/NAME)

Model:
  --framework NAME       lean | adk | deepagent              (default lean)
  --provider NAME        openai | google | anthropic | vllm  (default openai)
  --model NAME           default depends on the provider
  --endpoint URL         default depends on the provider

Serving:
  --host ADDR            bind address (default 0.0.0.0, every interface).
                         127.0.0.1 keeps the agent reachable only from this
                         machine.
  --advertise-host ADDR  address or hostname published in the agent card and
                         returned as "url". Defaults to this host's primary
                         address, which is what other machines should dial.
                         Set it explicitly behind NAT, Docker or a proxy.
  --port N               listen port; omit to allocate the next free one
  --port-base N          where allocation starts (default $DEFAULT_PORT_BASE)

Behaviour:
  --instructions TEXT    body of instructions.md
  --instructions-file F  copy F as instructions.md instead
  --tools LIST           comma-separated built-ins
                         (default $TOOLS)
  --no-approval          run tools without asking the client first

Install:
  --source KIND          git | release | wheel               (default git)
  --ref REF              git ref when --source git           (default $DEFAULT_GIT_REF)
  --version V            version when --source release       (default $DEFAULT_RELEASE)
  --wheel FILE           wheel to install when --source wheel. The path is on
                         THIS machine. Lets an agent run code that is not
                         pushed anywhere: build the wheel, send it over, point
                         at it.
  --env-file F           seed .env from F (0600); otherwise the provider's key
                         is taken from this script's environment
  --service-user USER    account the service runs as (default \$SUDO_USER or you)
  --no-service           provision the directory but register nothing with
                         supervisord
  --no-start             register the program but leave it stopped
  --enable-at-boot       also make supervisord itself start at boot. This is
                         the one place a platform service is still used, and
                         it is created once, not per agent. May be passed on
                         its own, without --name.
  --force                overwrite an existing agent.yaml and instructions.md
  --json                 print one JSON result object on stdout
  -h, --help             this message

Exit status 0 when the agent is ready, 3 when it was installed but cannot
start (missing credentials, bad config), 1 for a usage or install failure.
With --json the object is printed in the ready and not-ready cases alike, with
"ready" and "problems" saying which.
USAGE
}

while [ $# -gt 0 ]; do
  case "$1" in
    --name)              NAME="${2:-}"; shift 2 ;;
    --description)       DESCRIPTION="${2:-}"; shift 2 ;;
    --prefix)            PREFIX="${2:-}"; shift 2 ;;
    --framework)         FRAMEWORK="${2:-}"; shift 2 ;;
    --provider)          PROVIDER="${2:-}"; shift 2 ;;
    --model)             MODEL="${2:-}"; shift 2 ;;
    --endpoint)          ENDPOINT_URL="${2:-}"; ENDPOINT_SET=1; shift 2 ;;
    --host)              BIND_HOST="${2:-}"; shift 2 ;;
    --advertise-host)    ADVERTISE_HOST="${2:-}"; shift 2 ;;
    --port)              PORT="${2:-}"; shift 2 ;;
    --port-base)         PORT_BASE="${2:-}"; shift 2 ;;
    --instructions)      INSTRUCTIONS="${2:-}"; shift 2 ;;
    --instructions-file) INSTRUCTIONS_FILE="${2:-}"; shift 2 ;;
    --tools)             TOOLS="${2:-}"; shift 2 ;;
    --no-approval)       APPROVAL="false"; shift ;;
    --source)            SOURCE_KIND="${2:-}"; shift 2 ;;
    --ref)               GIT_REF="${2:-}"; shift 2 ;;
    --version)           RELEASE_VERSION="${2:-}"; shift 2 ;;
    --wheel)             WHEEL_FILE="${2:-}"; shift 2 ;;
    --env-file)          ENV_FILE="${2:-}"; shift 2 ;;
    --service-user)      SERVICE_USER="${2:-}"; shift 2 ;;
    --no-service)        SERVICE=0; shift ;;
    --enable-at-boot)    ENABLE_AT_BOOT=1; shift ;;
    --no-start)          START=0; shift ;;
    --force)             FORCE=1; shift ;;
    --json)              JSON=1; shift ;;
    --list)              LIST=1; shift ;;
    -h|--help)           usage; exit 0 ;;
    *)                   die "unknown option: $1 (see --help)" ;;
  esac
done

# --- json helper -----------------------------------------------------------

json_escape() {
  local s="$1"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  s="${s//$'\n'/\\n}"
  s="${s//$'\t'/\\t}"
  printf '%s' "$s"
}

# --- installed agents ------------------------------------------------------

# Each agent records its own metadata, so this script can answer "what exists"
# and "which ports are taken" without a central registry to keep in sync.
list_agents_json() {
  local first=1 meta
  printf '['
  for meta in "$AGENTS_ROOT"/*/"$META_FILE"; do
    [ -f "$meta" ] || continue
    [ "$first" -eq 1 ] || printf ','
    first=0
    printf '%s' "$(cat "$meta")"
  done
  printf ']\n'
}

recorded_ports() {
  local meta
  for meta in "$AGENTS_ROOT"/*/"$META_FILE"; do
    [ -f "$meta" ] || continue
    sed -n 's/.*"port"[[:space:]]*:[[:space:]]*\([0-9]\{1,\}\).*/\1/p' "$meta"
  done
}

port_is_listening() {
  # A bash builtin probe: no nc, no lsof, identical on both platforms.
  if (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; then
    exec 3<&- 3>&- 2>/dev/null || true
    return 0
  fi
  return 1
}

if [ "$LIST" -eq 1 ]; then
  list_agents_json
  exit 0
fi

# --- who runs it -----------------------------------------------------------

SERVICE_KIND="none"
[ "$SERVICE" -eq 1 ] && SERVICE_KIND="supervisor"

if [ -z "$SERVICE_USER" ]; then
  SERVICE_USER="$(id -un)"
  if [ "$IS_ROOT" -eq 1 ]; then
    # Under sudo the human is SUDO_USER; running an agent that executes shell
    # commands as root is a poor default.
    SERVICE_USER="${SUDO_USER:-root}"
    [ "$SERVICE_USER" = "root" ] && warn "no SUDO_USER in the environment — the service will run as root"
  fi
fi
id "$SERVICE_USER" >/dev/null 2>&1 || die "no such user: $SERVICE_USER"
SERVICE_GROUP="$(id -gn "$SERVICE_USER")"

# --- supervisord -----------------------------------------------------------

sctl() { "$SUPERVISOR_VENV/bin/supervisorctl" -c "$SUPERVISOR_CONF" "$@"; }

write_supervisor_conf() {
  mkdir -p "$SUPERVISOR_HOME" "$SUPERVISOR_CONFD"
  cat > "$SUPERVISOR_CONF" <<SUPEOF
; Generated by install.sh. Per-agent programs live in conf.d/ and are added
; with \`supervisorctl reread && supervisorctl update\`.

[unix_http_server]
file=$SUPERVISOR_SOCK
chmod=0700

; No [inet_http_server]: it has no authentication by default, which would be a
; remote process-control endpoint sitting next to an already exposed agent.

[supervisord]
logfile=$SUPERVISOR_HOME/supervisord.log
logfile_maxbytes=10MB
logfile_backups=3
pidfile=$SUPERVISOR_HOME/supervisord.pid
childlogdir=$SUPERVISOR_HOME
nodaemon=false

[rpcinterface:supervisor]
supervisor.rpcinterface_factory = supervisor.rpcinterface:make_main_rpcinterface

[supervisorctl]
serverurl=unix://$SUPERVISOR_SOCK

[include]
files = $SUPERVISOR_CONFD/*.conf
SUPEOF
}

supervisor_running() { sctl pid >/dev/null 2>&1; }

# Everything supervisord needs on disk, without starting it. The boot path
# installs the files but must leave starting to systemd or launchd.
ensure_supervisor_installed() {
  # A unix socket path is capped around 104 bytes by the kernel; a deep
  # --prefix would otherwise fail at bind time with a confusing error.
  if [ "${#SUPERVISOR_SOCK}" -gt 100 ]; then
    die "the supervisord socket path is too long for AF_UNIX (${#SUPERVISOR_SOCK} chars):
    $SUPERVISOR_SOCK
  Use a shorter agents root, e.g. --prefix under /opt."
  fi

  # Its own runtime too, like each agent's (DEPLOY-INST-15). One on another
  # Python is moved only while supervisord is stopped: rebuilding the venv a
  # running supervisord loads its modules from would pull it out from under it.
  if [ ! -x "$SUPERVISOR_VENV/bin/supervisord" ] || ! supervisor_running; then
    local sup_python
    sup_python="$(private_python "$SUPERVISOR_HOME/python")"
    venv_on "$SUPERVISOR_VENV" "$sup_python"
    if [ ! -x "$SUPERVISOR_VENV/bin/supervisord" ]; then
      info "  installing supervisord"
      quiet_or_die "could not install supervisor into $SUPERVISOR_VENV" \
        uv pip install --python "$SUPERVISOR_VENV/bin/python" supervisor
    fi
  fi

  [ -f "$SUPERVISOR_CONF" ] || { write_supervisor_conf; info "  wrote $SUPERVISOR_CONF"; }
}

wait_for_supervisor() {
  # It daemonises before the socket is ready, so wait rather than racing the
  # first supervisorctl call.
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    supervisor_running && return 0
    sleep 0.5
  done
  return 1
}

# systemd-logind with KillUserProcesses=yes (Manjaro, Fedora and others ship
# it on) kills everything a session started when the session ends. This script
# usually runs over SSH, so a supervisord daemonised from here would die,
# agents and all, seconds after the install reports success. Asked of logind
# itself, so a drop-in or a distro default is seen the same way as the file.
session_reaps_processes() {
  [ "$OS" = "Linux" ] && [ "$IS_ROOT" -eq 0 ] || return 1
  command -v busctl >/dev/null 2>&1 || return 1
  [ "$(busctl get-property org.freedesktop.login1 /org/freedesktop/login1 \
        org.freedesktop.login1.Manager KillUserProcesses 2>/dev/null)" = "b true" ]
}

linger_on() {
  [ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null)" = "yes" ]
}

# Set when supervisord cannot be made to outlive this session; reported as a
# problem so the board shows the agent as not ready instead of it vanishing.
SUPERVISOR_PROBLEM=""

ensure_supervisor() {
  ensure_supervisor_installed
  supervisor_running && return 0

  if session_reaps_processes; then
    # Lingering keeps the user's systemd running with no session open, and a
    # unit under it is outside the session, so the logout leaves it alone.
    # Many polkit setups let a user enable their own; try before asking.
    linger_on || loginctl --no-ask-password enable-linger "$(id -un)" >/dev/null 2>&1 || true
    if linger_on && systemctl --user show-environment >/dev/null 2>&1; then
      if systemctl --user cat "$BOOT_UNIT" >/dev/null 2>&1; then
        systemctl --user start "$BOOT_UNIT" \
          || die "could not start $BOOT_UNIT; see systemctl --user status $BOOT_UNIT"
      else
        # Transient: running now without opting into start-at-boot, which
        # stays --enable-at-boot's decision.
        systemd-run --user --unit "$BOOT_UNIT-run" --collect --quiet \
          -p Restart=on-failure --setenv=PATH="$SERVICE_PATH" \
          "$SUPERVISOR_VENV/bin/supervisord" -c "$SUPERVISOR_CONF" -n \
          || die "systemd-run could not start supervisord"
      fi
      wait_for_supervisor || die "supervisord started but its socket never appeared"
      info "  started supervisord as a systemd user unit (logind would kill it at logout otherwise)"
      return 0
    fi
    SUPERVISOR_PROBLEM="supervisord will be killed when this SSH session ends (systemd-logind KillUserProcesses=yes, lingering off). Run once: sudo loginctl enable-linger $(id -un) — then install again."
    warn "$SUPERVISOR_PROBLEM"
  fi

  "$SUPERVISOR_VENV/bin/supervisord" -c "$SUPERVISOR_CONF" \
    || die "supervisord failed to start; see $SUPERVISOR_HOME/supervisord.log"
  wait_for_supervisor || die "supervisord started but its socket never appeared"
  info "  started supervisord"
}

# Write $2 to file $1 unless it already holds exactly that. Returns 0 when the
# file was (re)written, 1 when it was already current, so a repeat install can
# tell "nothing changed" from "the service definition moved".
write_if_changed() {
  if [ -f "$1" ] && [ "$(cat "$1")" = "$2" ]; then
    return 1
  fi
  mkdir -p "$(dirname "$1")"
  printf '%s\n' "$2" > "$1"
  return 0
}

# Only one supervisord can hold the socket. Shut down one this script (or an
# earlier install) started, so the boot service can own it instead of
# crash-looping on "address already in use" behind KeepAlive/Restart=always.
# Agents stop with it and come back when the service starts them.
handover_supervisor() {
  supervisor_running || return 0
  info "  handing the running supervisord over to the boot service"
  sctl shutdown >/dev/null 2>&1 || true
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    supervisor_running || break
    sleep 0.5
  done
}

# The single place a platform service is still involved: keeping supervisord
# itself alive across reboots. One entry for the whole machine.
#
# Safe to run on every install: when supervisord already runs under an
# unchanged boot service nothing is restarted, and when the boot service
# cannot bring supervisord up it is started the ordinary way, so an agent is
# never left down by trying to make it survive a reboot.
enable_at_boot() {
  ensure_supervisor_installed
  local cmd="$SUPERVISOR_VENV/bin/supervisord -c $SUPERVISOR_CONF -n"

  if [ "$OS" = "Linux" ]; then
    local sc unit content
    if [ "$IS_ROOT" -eq 1 ]; then
      sc="systemctl"
      unit="/etc/systemd/system/$BOOT_UNIT.service"
      content="[Unit]
Description=supervisord for declarative-agent sub-agents
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$SERVICE_USER
Environment=PATH=$SERVICE_PATH
ExecStart=$cmd
Restart=always
RestartSec=5s

[Install]
WantedBy=multi-user.target"
    else
      # A user unit only starts at boot, and only outlives a logout, with
      # lingering on; without it the unit would stop when the SSH session
      # that installed it ends, taking the agents with it. Many polkit setups
      # let a user enable their own lingering, so try before giving up.
      linger_on || loginctl --no-ask-password enable-linger "$(id -un)" >/dev/null 2>&1 || true
      if ! linger_on || ! systemctl --user show-environment >/dev/null 2>&1; then
        warn "supervisord will not start at boot: lingering is off for $(id -un). Run once:
         sudo loginctl enable-linger $(id -un)
       then install again."
        ensure_supervisor
        return 0
      fi
      sc="systemctl --user"
      unit="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/$BOOT_UNIT.service"
      content="[Unit]
Description=supervisord for declarative-agent sub-agents

[Service]
Type=simple
Environment=PATH=$SERVICE_PATH
ExecStart=$cmd
Restart=always
RestartSec=5s

[Install]
WantedBy=default.target"
    fi

    if write_if_changed "$unit" "$content"; then
      $sc daemon-reload 2>/dev/null || true
      info "  wrote $unit"
    elif $sc is-active --quiet "$BOOT_UNIT" 2>/dev/null && supervisor_running; then
      $sc enable "$BOOT_UNIT" >/dev/null 2>&1 || true
      info "  supervisord already runs under $BOOT_UNIT (starts at boot)"
      return 0
    fi
    $sc enable "$BOOT_UNIT" >/dev/null 2>&1 || warn "could not enable $BOOT_UNIT"
    # Not active means whatever supervisord is running (a transient
    # systemd-run unit, a plain daemon) is not the boot service's.
    $sc is-active --quiet "$BOOT_UNIT" 2>/dev/null || handover_supervisor
    $sc restart "$BOOT_UNIT" 2>/dev/null || warn "could not start $BOOT_UNIT"
  else
    local plist domain content
    if [ "$IS_ROOT" -eq 1 ]; then
      plist="/Library/LaunchDaemons/$BOOT_LABEL.plist"
      domain="system"
    else
      plist="$HOME/Library/LaunchAgents/$BOOT_LABEL.plist"
      domain="gui/$(id -u)"
    fi
    content="<?xml version=\"1.0\" encoding=\"UTF-8\"?>
<plist version=\"1.0\">
<dict>
    <key>Label</key><string>$BOOT_LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$SUPERVISOR_VENV/bin/supervisord</string>
        <string>-c</string>
        <string>$SUPERVISOR_CONF</string>
        <string>-n</string>
    </array>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
    <key>EnvironmentVariables</key>
    <dict><key>PATH</key><string>$SERVICE_PATH</string></dict>
</dict>
</plist>"
    if ! write_if_changed "$plist" "$content" \
       && launchctl print "$domain/$BOOT_LABEL" >/dev/null 2>&1 && supervisor_running; then
      info "  supervisord already runs under $BOOT_LABEL (starts at boot)"
      return 0
    fi
    chmod 644 "$plist"
    plutil -lint "$plist" >/dev/null || die "generated plist is not valid: $plist"
    [ "$IS_ROOT" -eq 1 ] && chown root:wheel "$plist"
    launchctl bootout "$domain/$BOOT_LABEL" 2>/dev/null || true
    handover_supervisor
    launchctl bootstrap "$domain" "$plist" 2>/dev/null || true
    [ "$IS_ROOT" -eq 1 ] \
      || warn "a LaunchAgent stops at logout; run this as root for a LaunchDaemon that survives it"
    info "  enabled $plist"
  fi

  if wait_for_supervisor; then
    info "  supervisord is running under the boot service"
  else
    warn "the boot service did not bring supervisord up (see $SUPERVISOR_HOME/supervisord.log); starting it directly"
    ensure_supervisor
  fi
}

if [ "$ENABLE_AT_BOOT" -eq 1 ] && [ -z "$NAME" ]; then
  enable_at_boot
  exit 0
fi

# --- validate --------------------------------------------------------------

[ -n "$NAME" ] || die "--name is required (see --help)"
case "$NAME" in
  [a-z0-9]*) ;;
  *) die "--name must start with a lowercase letter or digit: '$NAME'" ;;
esac
case "$NAME" in
  *[!a-z0-9_-]*) die "--name may only contain a-z, 0-9, '_' and '-': '$NAME'" ;;
esac
[ "${#NAME}" -le 40 ] || die "--name is limited to 40 characters"

case "$FRAMEWORK" in
  lean|adk|deepagent) ;;
  *) die "--framework must be lean, adk or deepagent: '$FRAMEWORK'" ;;
esac

case "$SOURCE_KIND" in
  git|release) ;;
  wheel)
    [ -n "$WHEEL_FILE" ] || die "--source wheel needs --wheel FILE"
    [ -f "$WHEEL_FILE" ] || die "--wheel not found on this machine: $WHEEL_FILE"
    ;;
  *) die "--source must be git, release or wheel: '$SOURCE_KIND'" ;;
esac

case "$PROVIDER" in
  openai)
    : "${MODEL:=gpt-4o-mini}"
    DEF_URL="https://api.openai.com/v1"; KEY_NAME="OPENAI_API_KEY" ;;
  google)
    : "${MODEL:=gemini-2.0-flash}"
    DEF_URL=""; KEY_NAME="GOOGLE_API_KEY" ;;
  anthropic)
    : "${MODEL:=claude-sonnet-4-5}"
    DEF_URL="https://api.anthropic.com/v1"; KEY_NAME="ANTHROPIC_API_KEY" ;;
  vllm)
    : "${MODEL:=Qwen/Qwen3-4B}"
    DEF_URL="http://localhost:8000/v1"; KEY_NAME="" ;;
  *)
    die "--provider must be openai, google, anthropic or vllm: '$PROVIDER'" ;;
esac
[ "$ENDPOINT_SET" -eq 1 ] || ENDPOINT_URL="$DEF_URL"

: "${DESCRIPTION:=Lean A2A agent $NAME}"
: "${PREFIX:=$AGENTS_ROOT/$NAME}"
case "$PREFIX" in
  /*) ;;
  *) PREFIX="$PWD/$PREFIX" ;;
esac

if [ -n "$INSTRUCTIONS_FILE" ]; then
  [ -f "$INSTRUCTIONS_FILE" ] || die "--instructions-file not found: $INSTRUCTIONS_FILE"
fi
if [ -n "$ENV_FILE" ]; then
  [ -f "$ENV_FILE" ] || die "--env-file not found: $ENV_FILE"
fi

# No uv check: this script downloads its own (ensure_uv) on first use.

PROGRAM="$NAME"

# --- port ------------------------------------------------------------------

mkdir -p "$AGENTS_ROOT"

EXISTING_PORT=""
if [ -f "$PREFIX/$META_FILE" ]; then
  EXISTING_PORT="$(sed -n 's/.*"port"[[:space:]]*:[[:space:]]*\([0-9]\{1,\}\).*/\1/p' "$PREFIX/$META_FILE" | head -1)"
fi

if [ -n "$PORT" ]; then
  case "$PORT" in
    ''|*[!0-9]*) die "--port must be a number: '$PORT'" ;;
  esac
  # A port held by a *different* agent is a configuration error worth refusing:
  # both services would crash-loop fighting over the socket.
  while IFS= read -r taken; do
    [ -n "$taken" ] || continue
    [ "$taken" = "$PORT" ] || continue
    [ "$taken" = "$EXISTING_PORT" ] && continue
    die "port $PORT is already recorded by another installed agent (see --list)"
  done <<EOF
$(recorded_ports)
EOF
elif [ -n "$EXISTING_PORT" ]; then
  # Re-installing the same agent keeps its port so clients keep working.
  PORT="$EXISTING_PORT"
  info "reusing port $PORT from the existing install"
else
  case "$PORT_BASE" in
    ''|*[!0-9]*) die "--port-base must be a number: '$PORT_BASE'" ;;
  esac
  TAKEN=" $(recorded_ports | tr '\n' ' ') "
  candidate="$PORT_BASE"
  limit=$((PORT_BASE + PORT_SCAN_LIMIT))
  while [ "$candidate" -lt "$limit" ]; do
    if [ "${TAKEN#* $candidate }" != "$TAKEN" ]; then
      candidate=$((candidate + 1)); continue
    fi
    if port_is_listening "$candidate"; then
      candidate=$((candidate + 1)); continue
    fi
    PORT="$candidate"
    break
  done
  [ -n "$PORT" ] || die "no free port between $PORT_BASE and $limit"
  info "allocated port $PORT"
fi

# --- existing install ------------------------------------------------------

REGENERATE=1
if [ -f "$PREFIX/agent.yaml" ] && [ "$FORCE" -eq 0 ]; then
  REGENERATE=0
  info "keeping existing agent.yaml and instructions.md (--force to replace)"
fi

# --- source ----------------------------------------------------------------

if [ "$SOURCE_KIND" = "git" ]; then
  WHEEL_SPEC="declarative-agent-sdk[mcp] @ ${GIT_URL}@${GIT_REF}"
  SOURCE_LABEL="git:$GIT_REF"
elif [ "$SOURCE_KIND" = "wheel" ]; then
  # A file already on this machine. --upgrade alone will not replace an
  # installed wheel of the same version, which is the normal case when
  # iterating on unreleased code, so this one is forced.
  WHEEL_SPEC="${WHEEL_FILE}[mcp]"
  SOURCE_LABEL="wheel:$(basename "$WHEEL_FILE")"
  FORCE_REINSTALL=1
else
  RELEASE_VERSION="${RELEASE_VERSION#v}"
  WHEEL_SPEC="declarative-agent-sdk[mcp] @ $REPO_URL/releases/download/v${RELEASE_VERSION}/declarative_agent_sdk-${RELEASE_VERSION}-py3-none-any.whl"
  SOURCE_LABEL="release:$RELEASE_VERSION"
fi

info "creating agent '$NAME' at $PREFIX (port $PORT, $SOURCE_LABEL, service $SERVICE_KIND)"

# --- write the agent -------------------------------------------------------

mkdir -p "$PREFIX" "$PREFIX/logs" "$PREFIX/skills" "$PREFIX/workspace"

if [ "$REGENERATE" -eq 1 ]; then
  {
    echo "# Generated by install.sh for agent '$NAME' on $(date -u '+%Y-%m-%d %H:%M:%SZ')."
    echo "# Re-running without --force keeps this file."
    echo
    echo "name: $NAME"
    echo "description: $DESCRIPTION"
    echo
    echo "# One end-to-end loop, no mixing: lean | adk | deepagent."
    echo "agent_framework: $FRAMEWORK"
    echo
    echo "instruction_file: instructions.md"
    echo "skills_directory: skills"
    echo "workspace_directory: workspace"
    echo
    echo "provider: $PROVIDER"
    echo "model: $MODEL"
    if [ -n "$ENDPOINT_URL" ]; then
      echo "endpoint:"
      echo "  url: $ENDPOINT_URL"
    fi
    echo
    echo "tools:"
    printf '%s\n' "$TOOLS" | tr ',' '\n' | while IFS= read -r tool; do
      tool="$(printf '%s' "$tool" | tr -d '[:space:]')"
      [ -n "$tool" ] && echo "  - $tool"
    done
    echo
    echo "tools_approval_required: $APPROVAL"
  } > "$PREFIX/agent.yaml"
  info "  wrote agent.yaml"

  if [ -n "$INSTRUCTIONS_FILE" ]; then
    cp "$INSTRUCTIONS_FILE" "$PREFIX/instructions.md"
    info "  wrote instructions.md from $INSTRUCTIONS_FILE"
  elif [ -n "$INSTRUCTIONS" ]; then
    printf '%s\n' "$INSTRUCTIONS" > "$PREFIX/instructions.md"
    info "  wrote instructions.md"
  else
    {
      echo "# $NAME"
      echo
      echo "$DESCRIPTION"
      echo
      echo "## How to answer"
      echo
      echo "- Be direct. Lead with the answer, then the reasoning that matters."
      echo "- Say when you are unsure, and say what would settle it."
      echo "- Prefer checking something over guessing: you have tools, use them."
      echo
      echo "## Files"
      echo
      echo "Write anything you produce into \`workspace/\`. Paths outside it are"
      echo "not yours to modify."
    } > "$PREFIX/instructions.md"
    info "  wrote instructions.md (default)"
  fi
fi

# run_server.py is generated, not copied: there is no checkout to copy from,
# and `declarative-agent a2a` is deliberately not wired up (cli/main.py returns
# 2 and says to use AIAgentServer directly).
cat > "$PREFIX/run_server.py" <<'PYEOF'
#!/usr/bin/env python3
"""Serve this agent over A2A (JSON-RPC + agent card).

Generated by install.sh and rewritten on every run, so put local changes in
agent.yaml or instructions.md instead.

    .venv/bin/python run_server.py        # HOST and PORT override the defaults
"""

from __future__ import annotations

import os
from pathlib import Path

HERE = Path(__file__).resolve().parent

# Credentials live in .env beside this file; the SDK's loader reads it, so they
# never appear in the unit, the plist or the process arguments.
env_file = HERE / ".env"
if env_file.is_file():
    try:
        from dotenv import load_dotenv

        load_dotenv(env_file)
    except ImportError:  # python-dotenv is a core dependency, so this is odd
        print(f"note: {env_file} not loaded - python-dotenv is missing")

from declarative_agent_sdk import AgentFactory, AgentRegistry, AIAgentServer
from declarative_agent_sdk.core.agent_logging import get_logger

logger = get_logger(__name__)


def main() -> None:
    # Relative paths in agent.yaml resolve against the YAML's own directory, so
    # this works from any working directory.
    os.chdir(HERE)

    host = os.environ.get("HOST", "__BIND_HOST__")
    port = int(os.environ.get("PORT", "__BIND_PORT__"))

    agent = AgentFactory.from_yaml_file(str(HERE / "agent.yaml"))

    # Publish the URL the installer worked out. AIAgentServer would otherwise
    # fill this in by probing the default route, which cannot know about NAT,
    # Docker or a reverse proxy - and for a 0.0.0.0 bind there is no single
    # right answer to guess.
    card = getattr(agent, "agent_card", None)
    interfaces = getattr(card, "supported_interfaces", None) if card else None
    if interfaces is not None:
        del interfaces[:]
        from a2a.types import AgentInterface
        from a2a.utils.constants import (
            PROTOCOL_VERSION_CURRENT,
            TransportProtocol,
        )

        interfaces.append(
            AgentInterface(
                url="__ADVERTISE_URL__",
                protocol_binding=TransportProtocol.JSONRPC.value,
                protocol_version=PROTOCOL_VERSION_CURRENT,
            )
        )

    AgentRegistry.register(agent, category="a2a")
    logger.info("serving %s on %s:%s", agent.name, host, port)
    print(f"A2A agent '{agent.name}' on http://{host}:{port}/")
    AIAgentServer(agent, host=host, port=port).run()


if __name__ == "__main__":
    main()
PYEOF
# Substituted rather than interpolated so the heredoc stays quoted and nothing
# in the Python source expands.
sed -i.bak -e "s|__BIND_HOST__|$BIND_HOST|" -e "s|__BIND_PORT__|$PORT|" "$PREFIX/run_server.py"
rm -f "$PREFIX/run_server.py.bak"
chmod +x "$PREFIX/run_server.py"
info "  wrote run_server.py"

# --- credentials -----------------------------------------------------------

if [ -n "$ENV_FILE" ]; then
  cp "$ENV_FILE" "$PREFIX/.env"
  chmod 600 "$PREFIX/.env"
  info "  seeded .env from $ENV_FILE (0600)"
elif [ ! -f "$PREFIX/.env" ]; then
  {
    echo "# Credentials for '$NAME', loaded by run_server.py at startup. 0600."
    if [ -n "$KEY_NAME" ]; then
      # Inherited from this script's environment rather than a flag: an API key
      # in argv is visible to every user on the box through `ps`.
      if [ -n "${!KEY_NAME:-}" ]; then
        echo "$KEY_NAME=${!KEY_NAME}"
      else
        echo "# $KEY_NAME="
      fi
    fi
    echo "# TAVILY_API_KEY=   # only if tavily_search is in the tools list"
  } > "$PREFIX/.env"
  chmod 600 "$PREFIX/.env"
  if [ -n "$KEY_NAME" ] && [ -n "${!KEY_NAME:-}" ]; then
    info "  wrote .env with $KEY_NAME from the environment (0600)"
  else
    info "  wrote .env (0600)"
  fi
else
  chmod 600 "$PREFIX/.env"
  info "  kept existing .env"
fi

# --- install the SDK -------------------------------------------------------

VENV="$PREFIX/.venv"
# The agent gets its own Python runtime, in its own folder, rather than the
# shared one uv keeps in ~/.local/share/uv or whatever the machine has
# (DEPLOY-INST-15):
#  - it depends on nothing installed on the host (python-build-standalone links
#    only to the OS's own libraries), so a host without Python works, and a
#    `uv python uninstall` or a Homebrew upgrade cannot break it;
#  - its executable is used by this agent alone. The macOS firewall allows
#    programs, not ports, so allowing a shared Python opens every script run
#    with it; allowing this one opens only the agent (DEPLOY-INST-16).
# Removing the agent's folder removes its runtime too.
RUNTIME_DIR="$PREFIX/python"
ensure_uv
RUNTIME_PY="$(private_python "$RUNTIME_DIR")"
venv_on "$VENV" "$RUNTIME_PY"
info "  venv on $("$VENV/bin/python" -V 2>&1)"

PIP_FLAGS="--upgrade"
[ "${FORCE_REINSTALL:-0}" -eq 1 ] && PIP_FLAGS="--upgrade --reinstall"
# cryptography 49+ publishes macOS wheels for Apple silicon only, so on an
# Intel Mac uv picked the newest version and built it from source — which
# needs a working Rust, and an iMac's Homebrew Rust did not link against its
# LLVM. Wheels only for it: uv then settles on the newest version that has
# an Intel wheel (48.x). Elsewhere a source build stays possible, which a
# platform without any cryptography wheel (32-bit ARM) relies on.
if [ "$(uname -s)" = "Darwin" ] && [ "$(uname -m)" = "x86_64" ]; then
  PIP_FLAGS="$PIP_FLAGS --only-binary cryptography"
fi
# shellcheck disable=SC2086
quiet_or_die "installing '$WHEEL_SPEC' failed" \
  uv pip install --python "$VENV/bin/python" $PIP_FLAGS "$WHEEL_SPEC"
SDK_VERSION="$("$VENV/bin/declarative-agent" version 2>/dev/null | awk '{print $2}')"
info "  installed SDK ${SDK_VERSION:-unknown}"

# --- macOS firewall (DEPLOY-INST-16) ---------------------------------------
#
# With the application firewall on, a program nobody approved cannot accept
# connections, and a background agent never shows the "allow incoming
# connections?" prompt: the agent runs and answers on its own machine, while
# every other machine's connection times out. Approve this agent's runtime,
# which nothing else runs. That needs root; without it, say exactly what to run.
WARNINGS=""
FW=/usr/libexec/ApplicationFirewall/socketfilterfw
if [ "$OS" = "Darwin" ] && [ -x "$FW" ] && "$FW" --getglobalstate 2>/dev/null | grep -q "enabled"; then
  AGENT_EXE="$("$VENV/bin/python" -c 'import os, sys; print(os.path.realpath(sys.executable))')"
  # Read the approved list itself: --getappblocked answers "permitted" on
  # recent macOS even for a program the firewall has never seen (and then
  # blocks). Each entry is "N : <path>" followed by its "(Allow …)" line.
  fw_allows() {
    "$FW" --listapps 2>/dev/null | awk -v p="$1" '
      found { if ($0 ~ /Allow/) ok = 1; found = 0 }
      { sub(/[ \t]+$/, "") }
      /^[0-9]+ :/ { path = $0; sub(/^[0-9]+ :[ \t]*/, "", path); if (path == p) found = 1 }
      END { exit !ok }'
  }
  if fw_allows "$AGENT_EXE"; then
    info "  macOS firewall: already allows $AGENT_EXE"
  elif { [ "$IS_ROOT" -eq 1 ] && "$FW" --add "$AGENT_EXE" >/dev/null 2>&1 \
           && "$FW" --unblockapp "$AGENT_EXE" >/dev/null 2>&1; } \
       || { sudo -n true 2>/dev/null && sudo -n "$FW" --add "$AGENT_EXE" >/dev/null 2>&1 \
           && sudo -n "$FW" --unblockapp "$AGENT_EXE" >/dev/null 2>&1; }; then
    info "  macOS firewall: allowed incoming connections for $AGENT_EXE"
  else
    WARNINGS="The macOS firewall on $(hostname -s 2>/dev/null || echo 'this machine') blocks this agent, so other machines cannot reach it. Allow only this agent's Python there with: sudo $FW --add '$AGENT_EXE' && sudo $FW --unblockapp '$AGENT_EXE'"
    warn "$WARNINGS"
  fi
fi

if [ "$IS_ROOT" -eq 1 ]; then
  chown -R "$SERVICE_USER:$SERVICE_GROUP" "$PREFIX"
fi

# --- bind address ----------------------------------------------------------
#
# A server can only listen on an address this machine has. Given another
# machine's, the agent starts, fails to bind and exits, and supervisord
# retries it into BACKOFF: installed, "running" as far as the install could
# tell, and never reachable. So try the bind here, where the reason can still
# be reported. Port 0, so it does not matter what holds the agent's own port.

case "$BIND_HOST" in
  0.0.0.0|::|"") ;;
  *)
    if ! BIND_ERR="$("$VENV/bin/python" -c '
import socket, sys
host = sys.argv[1]
try:
    infos = socket.getaddrinfo(host, 0, type=socket.SOCK_STREAM)
except socket.gaierror as exc:
    sys.exit("cannot resolve %s: %s" % (host, exc))
family, _, _, _, address = infos[0]
s = socket.socket(family, socket.SOCK_STREAM)
try:
    s.bind(address)
except OSError as exc:
    sys.exit(exc.strerror or str(exc))
finally:
    s.close()
' "$BIND_HOST" 2>&1)"; then
      if [ "$OS" = "Linux" ]; then
        HAVE="$(ip -o -4 addr show 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | tr '\n' ' ')"
      else
        HAVE="$(ifconfig 2>/dev/null | awk '/inet /{print $2}' | tr '\n' ' ')"
      fi
      die "cannot bind --host $BIND_HOST on this machine ($BIND_ERR). Its addresses: ${HAVE:-unknown}. Use one of them, or 0.0.0.0 for all."
    fi
    ;;
esac

# --- advertised address ----------------------------------------------------
#
# The bind address and the published address are different things: 0.0.0.0
# means "listen on every interface", but it is not an address a client can
# dial, so it must never appear in the agent card or in "url".

if [ -z "$ADVERTISE_HOST" ]; then
  case "$BIND_HOST" in
    0.0.0.0|::|"")
      # A UDP connect() reserves a route without sending a packet, and
      # getsockname then reports which local address the kernel picked for it.
      # Same technique the SDK uses for its own card, so the two agree.
      ADVERTISE_HOST="$("$VENV/bin/python" -c '
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
try:
    s.connect(("8.8.8.8", 80))
    print(s.getsockname()[0])
except OSError:
    pass
finally:
    s.close()
' 2>/dev/null || true)"
      if [ -z "$ADVERTISE_HOST" ]; then
        # No default route. Fall back to the primary interface address, then to
        # the hostname, and say so: either can be wrong on a multi-homed box.
        if [ "$OS" = "Linux" ]; then
          ADVERTISE_HOST="$(hostname -I 2>/dev/null | awk '{print $1}')"
        else
          ADVERTISE_HOST="$(ipconfig getifaddr en0 2>/dev/null || true)"
        fi
        [ -n "$ADVERTISE_HOST" ] || ADVERTISE_HOST="$(hostname 2>/dev/null || true)"
        [ -n "$ADVERTISE_HOST" ] \
          || die "could not determine this host's address; pass --advertise-host"
        warn "no default route; advertising '$ADVERTISE_HOST' - pass --advertise-host if that is not reachable"
      fi
      ;;
    *)
      # An explicit bind address is also the right thing to publish.
      ADVERTISE_HOST="$BIND_HOST"
      ;;
  esac
fi

ADVERTISE_URL="http://$ADVERTISE_HOST:$PORT/"
info "  binding $BIND_HOST:$PORT, advertising $ADVERTISE_URL"

if [ "$BIND_HOST" = "0.0.0.0" ]; then
  warn "bound to every interface: the A2A endpoint has no authentication and
         wide-open CORS, and this agent can run shell commands. Restrict it
         with a firewall, or pass --host <private-addr> to bind one interface."
fi

# run_server.py publishes exactly this URL, so the card does not depend on the
# SDK re-running the route probe at boot (which would also ignore NAT).
sed -i.bak -e "s|__ADVERTISE_URL__|$ADVERTISE_URL|" "$PREFIX/run_server.py"
rm -f "$PREFIX/run_server.py.bak"

# --- can it start? ---------------------------------------------------------

# The SDK's own preflight, so the credential demanded follows agent.yaml's
# provider instead of a name hardcoded here. First line only: the full text is
# multi-line advice meant for a human.
PROBLEMS="$(
  "$VENV/bin/python" - "$PREFIX/agent.yaml" <<'PY' 2>&1 || true
import contextlib, io, sys
from pathlib import Path

from declarative_agent_sdk.cli.main import load_dotenv_if_present, preflight
from declarative_agent_sdk.core.agent_factory import AgentFactory

config_path = Path(sys.argv[1])
with contextlib.redirect_stdout(io.StringIO()):
    load_dotenv_if_present(None, config_path)
    config = AgentFactory.load_config(str(config_path))

for problem in preflight(config, require_discord_token=False):
    print(problem.splitlines()[0])
PY
)"

BUILD_ERR=""
if ! BUILD_OUT="$(cd "$PREFIX" && "$VENV/bin/python" -c "
from declarative_agent_sdk import AgentFactory
print(AgentFactory.from_yaml_file('agent.yaml').name)
" 2>&1)"; then
  BUILD_ERR="$(printf '%s' "$BUILD_OUT" | tail -1)"
  warn "the agent could not be built from $PREFIX/agent.yaml: $BUILD_ERR"
fi

READY=true
if [ -n "$PROBLEMS" ] || [ -n "$BUILD_ERR" ]; then
  READY=false
  START=0
fi

# --- metadata --------------------------------------------------------------
#
# Written before the service so --list sees the agent even when registration
# fails, and so installing a sibling agent later avoids this port.

SERVICE_ID=""
[ "$SERVICE_KIND" = "supervisor" ] && SERVICE_ID="$PROGRAM"

write_meta() {
  cat > "$PREFIX/$META_FILE" <<META
{"name":"$(json_escape "$NAME")",
 "prefix":"$(json_escape "$PREFIX")",
 "bind_host":"$(json_escape "$BIND_HOST")",
 "advertise_host":"$(json_escape "$ADVERTISE_HOST")",
 "port":$PORT,
 "url":"$(json_escape "$ADVERTISE_URL")",
 "agent_card":"$(json_escape "${ADVERTISE_URL}.well-known/agent-card.json")",
 "framework":"$(json_escape "$FRAMEWORK")",
 "provider":"$(json_escape "$PROVIDER")",
 "model":"$(json_escape "$MODEL")",
 "service_kind":"$(json_escape "$SERVICE_KIND")",
 "service_id":"$(json_escape "$SERVICE_ID")",
 "sdk_version":"$(json_escape "${SDK_VERSION:-unknown}")",
 "sdk_source":"$(json_escape "$SOURCE_LABEL")",
 "ready":$READY,
 "updated":"$(date -u '+%Y-%m-%dT%H:%M:%SZ')"}
META
  [ "$IS_ROOT" -eq 1 ] && chown "$SERVICE_USER:$SERVICE_GROUP" "$PREFIX/$META_FILE"
  return 0
}
write_meta

# --- register with supervisord ---------------------------------------------

SERVICE_STATE="not-registered"
PROGRAM_CONF="$SUPERVISOR_CONFD/$NAME.conf"

if [ "$SERVICE_KIND" = "supervisor" ]; then
  # With --enable-at-boot supervisord is started by the boot service from the
  # outset, rather than started here and then handed over (which would
  # restart every agent on the machine on every install).
  if [ "$ENABLE_AT_BOOT" -eq 1 ]; then
    enable_at_boot
  else
    ensure_supervisor
  fi
  if [ -n "$SUPERVISOR_PROBLEM" ]; then
    PROBLEMS="${PROBLEMS:+$PROBLEMS
}$SUPERVISOR_PROBLEM"
    READY=false
  fi

  # `user=` only means anything when supervisord itself runs as root; setting
  # it otherwise makes supervisor refuse to start the program.
  USER_LINE=""
  [ "$IS_ROOT" -eq 1 ] && USER_LINE="user=$SERVICE_USER"

  # % is the interpolation character in supervisor configs, so any literal one
  # in a path or value has to be doubled.
  esc() { printf '%s' "$1" | sed 's/%/%%/g'; }

  cat > "$PROGRAM_CONF" <<PROGEOF
; Generated by install.sh for agent '$NAME'. Overwritten on reinstall.
[program:$NAME]
command=$(esc "$VENV/bin/python") $(esc "$PREFIX/run_server.py")
directory=$(esc "$PREFIX")
$USER_LINE

autostart=true
autorestart=true
; Must stay up this long before supervisor calls the start a success. The SDK
; imports and registers its tools first, which takes a few seconds.
startsecs=8
; After this many failed starts the program goes FATAL and is left alone,
; which is what stops a missing credential becoming an endless restart loop.
startretries=3
exitcodes=0

stopsignal=TERM
; serve() waits up to 10s for a graceful shutdown; give it room.
stopwaitsecs=20
; The agent's own tools spawn children (exec_command, run_script); without
; these, a stop leaves them orphaned and holding the port.
stopasgroup=true
killasgroup=true

stdout_logfile=$(esc "$PREFIX/logs/$NAME.log")
stderr_logfile=$(esc "$PREFIX/logs/$NAME.err.log")
stdout_logfile_maxbytes=10MB
stdout_logfile_backups=3
stderr_logfile_maxbytes=10MB
stderr_logfile_backups=3

environment=PYTHONUNBUFFERED="1",HOST="$(esc "$BIND_HOST")",PORT="$PORT",PATH="$(esc "$SERVICE_PATH")"
PROGEOF
  info "  wrote $PROGRAM_CONF"

  sctl reread >/dev/null 2>&1 || true
  if [ "$START" -eq 1 ]; then
    # `update` adds new programs and restarts changed ones; an unchanged
    # program needs an explicit restart to pick up a rebuilt venv.
    sctl update >/dev/null 2>&1 || true
    sctl restart "$NAME" >/dev/null 2>&1 || sctl start "$NAME" >/dev/null 2>&1 || true
    # STARTING lasts until startsecs pass; wait it out (bounded) so the state
    # reported is the one the program settles in, not the first glimpse.
    for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
      SERVICE_STATE="$(sctl status "$NAME" 2>/dev/null | awk '{print tolower($2)}')"
      [ "$SERVICE_STATE" = "starting" ] || break
      sleep 1
    done
    [ -n "$SERVICE_STATE" ] || SERVICE_STATE="unknown"
    if [ "$SERVICE_STATE" = "running" ]; then
      info "  program running"
    else
      # Installed but not up is not ready: say so, with the program's own
      # last word, instead of reporting success for an agent that is
      # crash-looping.
      LAST_ERR="$(tail -n 40 "$PREFIX/logs/$NAME.err.log" 2>/dev/null \
        | grep -Ev '^(INFO|DEBUG)|^[0-9-]+ [0-9:,]+ - .* - (INFO|DEBUG) - ' | tail -n 1 || true)"
      PROBLEMS="${PROBLEMS:+$PROBLEMS
}the agent did not stay up (supervisord state: $SERVICE_STATE)${LAST_ERR:+: $LAST_ERR}"
      READY=false
      warn "program state is $SERVICE_STATE — $SUPERVISOR_VENV/bin/supervisorctl -c $SUPERVISOR_CONF tail -100 $NAME stderr"
    fi
  else
    # Registered but deliberately not started: `update` would start it, so
    # only make supervisor aware of the config.
    SERVICE_STATE="registered"
    info "  registered but not started"
  fi
fi

if [ "$ENABLE_AT_BOOT" -eq 1 ] && [ "$SERVICE_KIND" != "supervisor" ]; then
  enable_at_boot
fi

# --- result ----------------------------------------------------------------

SCTL="$SUPERVISOR_VENV/bin/supervisorctl -c $SUPERVISOR_CONF"

if [ "$JSON" -eq 1 ]; then
  problems_json="["
  if [ -n "$PROBLEMS" ]; then
    first=1
    while IFS= read -r line; do
      [ -n "$line" ] || continue
      [ "$first" -eq 1 ] || problems_json="$problems_json,"
      first=0
      problems_json="$problems_json\"$(json_escape "$line")\""
    done <<EOF
$PROBLEMS
EOF
  fi
  if [ -n "$BUILD_ERR" ]; then
    [ "$problems_json" = "[" ] || problems_json="$problems_json,"
    problems_json="$problems_json\"$(json_escape "$BUILD_ERR")\""
  fi
  problems_json="$problems_json]"
  warnings_json="[]"
  [ -n "$WARNINGS" ] && warnings_json="[\"$(json_escape "$WARNINGS")\"]"

  cat <<JSON
{"name":"$(json_escape "$NAME")",
 "prefix":"$(json_escape "$PREFIX")",
 "bind_host":"$(json_escape "$BIND_HOST")",
 "advertise_host":"$(json_escape "$ADVERTISE_HOST")",
 "port":$PORT,
 "url":"$(json_escape "$ADVERTISE_URL")",
 "agent_card":"$(json_escape "${ADVERTISE_URL}.well-known/agent-card.json")",
 "framework":"$(json_escape "$FRAMEWORK")",
 "provider":"$(json_escape "$PROVIDER")",
 "model":"$(json_escape "$MODEL")",
 "service_kind":"$(json_escape "$SERVICE_KIND")",
 "service_id":"$(json_escape "$SERVICE_ID")",
 "service_state":"$(json_escape "$SERVICE_STATE")",
 "supervisor_conf":"$(json_escape "$SUPERVISOR_CONF")",
 "supervisorctl":"$(json_escape "$SCTL")",
 "sdk_version":"$(json_escape "${SDK_VERSION:-unknown}")",
 "sdk_source":"$(json_escape "$SOURCE_LABEL")",
 "run_command":"$(json_escape "$VENV/bin/python $PREFIX/run_server.py")",
 "uninstall_command":"$(json_escape "$UNINSTALL_HINT --name $NAME")",
 "python":"$(json_escape "$RUNTIME_PY")",
 "ready":$READY,
 "problems":$problems_json,
 "warnings":$warnings_json}
JSON
else
  if [ "$READY" = "false" ]; then
    info ""
    info "agent '$NAME' installed but not started:"
    [ -n "$PROBLEMS" ] && printf '%s\n' "$PROBLEMS" | sed 's/^/  - /' >&2
    [ -n "$BUILD_ERR" ] && info "  - $BUILD_ERR"
    info ""
    info "  add the missing credentials to $PREFIX/.env and re-run this command"
  fi
  info ""
  info "agent      : $NAME"
  info "bound      : $BIND_HOST:$PORT"
  info "url        : $ADVERTISE_URL"
  info "agent card : ${ADVERTISE_URL}.well-known/agent-card.json"
  info "program    : ${SERVICE_ID:-none} ($SERVICE_STATE)"
  info "status     : $SCTL status"
  info "logs       : $SCTL tail -f $NAME"
  info "restart    : $SCTL restart $NAME"
  info "remove     : $UNINSTALL_HINT --name $NAME"
fi

[ "$READY" = "true" ] || exit 3
