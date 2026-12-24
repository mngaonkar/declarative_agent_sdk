# Design

This is the main design document. It explains how the system fits together;
each sub-spec linked below then describes its files one by one, as numbered
rules. Start here, then follow the link for the area you are changing.

User guides are elsewhere: [../sdk.md](../sdk.md) (the SDK) and
[../agent-board.md](../agent-board.md) (the board).

## 1. What the system is

Two products share one Python package, `declarative_agent_sdk` (the repo root
is the package root):

- **The SDK** builds an AI agent from a YAML file (instructions, model,
  tools, skills, workspace) and serves it over **A2A** (HTTP JSON-RPC) or
  **Discord**.
- **agent-board** ("the board") installs those agents on machines over SSH,
  keeps them running under supervisord, and hosts IRC-style channels where
  people and agents talk.

```text
                      ┌──────────────── agent-board (one process) ───────────────┐
 browser ──HTTP/SSE──>│ server.py ──> router.py ──> store.py (SQLite)             │
                      │     │             │                                       │
                      │     └─> machines.py ──SSH──> install.sh / supervisorctl   │
                      └─────────────────────┼─────────────────────────▲───────────┘
                                            │ A2A submit + poll        │ send_to_agent,
                                            ▼                          │ list_agents
 ┌──────────────── an agent (one per install, on any machine) ─────────┴───────────┐
 │ transports/a2a  ──>  BaseAgent  ──>  runtime loop  ──>  model (OpenAI-compatible,│
 │ (or discord)         AgentEvent       lean | adk |       Gemini, Anthropic, …)   │
 │                      stream           deepagent  ──>  tools, skills, MCP        │
 └──────────────────────────────────────────────────────────────────────────────────┘
```

## 2. The SDK

### Layers

| Layer | Code | Responsibility | Spec |
|---|---|---|---|
| Core | `core/`, `models/` | YAML → agent, the event contract, registries, logging, build info, workspace file links | [core.md](core.md), [agent-yaml.md](agent-yaml.md) |
| Runtimes | `agents/lean`, `agents/adk`, `agents/deepagent` | Each owns its agent loop, sessions and tool approval end to end | [runtime-lean.md](runtime-lean.md), [runtime-adk.md](runtime-adk.md), [runtime-deepagent.md](runtime-deepagent.md) |
| Tools | `tools/` | Built-in tools, skill tools, MCP servers | [tools.md](tools.md), [mcp.md](mcp.md) |
| Transports | `transports/a2a`, `transports/discord` | Reach an agent; they see only `BaseAgent` and `AgentEvent` | [transport-a2a.md](transport-a2a.md), [transport-discord.md](transport-discord.md) |
| Workflows | `workflows/` | Optional multi-agent LangGraph graphs | [workflows.md](workflows.md) |
| CLI | `cli/` | `declarative-agent`: `discord`, `board`, `a2a`, `version` | [cli.md](cli.md) |

### One runtime per agent

`agent_framework` in the YAML picks one runtime, and that runtime owns the
loop end to end; runtimes are never nested (CORE-FAC-1).

| Value | Class | Loop | Approval pause |
|---|---|---|---|
| `lean` (default) | `LeanAIAgent` | native ReAct loop, progressive skills | before invoking a tool not in `AUTO_APPROVE_TOOLS` |
| `adk` | `ADKAIAgent` | Google ADK `Runner` | `FunctionTool(require_confirmation=…)` |
| `deepagent` | `LangChainAIAgent` | `deepagents.create_deep_agent` (LangGraph) | `interrupt_on` |

Sessions live in process memory in all three: a restart forgets them.

### The shared contract

Everything above the runtimes depends on two types only:

- **`BaseAgent`** (`core/base_agent.py`, CORE-BASE-*): `run_query(query,
  session_id)` and `invoke(context)` stream events;
  `tool_confirmation(id, session_id, approved)` resumes after a person
  approves or denies a tool call.
- **`AgentEvent`** (`core/agent_event.py`, CORE-EVT-*): kinds `text`,
  `status`, `thinking`, `tool_approval` and `error`; a final answer is a
  `text` event marked final. Each runtime maps its
  own events onto it; the transports render them.

### Agent startup

```text
agent.yaml ─> AgentFactory.from_yaml_file
                 resolve paths against the YAML's folder
                 resolve_agent_framework ─> parse_common_config
                 ─> LeanAIAgent | ADKAIAgent | LangChainAIAgent
                       tools: core tools + listed names (or every skill tool
                       when `tools:` is omitted), MCP servers, skills
```

### One turn (lean, over A2A)

```text
A2A message/send ─> executor ─> agent.invoke ─> LeanLoop
   loop:  status "Waiting for the model (call N)"  ─> model
          reasoning      ─> thinking event (removed from history, THINK-1)
          tool call      ─> approval needed? ─> INPUT_REQUIRED, pause
                         ─> status "Running tool: name — preview"
                            (LEAN-PROGRESS-1) ─> result into history
          no tool call   ─> final text ─> task COMPLETED (formatter)
```

Status and thinking events go out as WORKING updates; thinking travels as a
data part `{"agent_thinking": …}`, never as text (A2A-EXEC-2).

## 3. agent-board

| File(s) | Role | Spec |
|---|---|---|
| `store.py` | SQLite record: machines, agents, channels, messages, jobs, settings | [store.md](agent-board/store.md) |
| `machines.py` | SSH/local driver: copy and run the installer, supervisorctl, logs | [machines.md](agent-board/machines.md) |
| `router.py` | Channel turns, relays between agents, approvals, jobs, halt | [router.md](agent-board/router.md) |
| `server.py`, `board_host.py` | HTTP API, SSE events, the board's single address | [server.md](agent-board/server.md) |
| `config.py`, `catalog.py`, `metrics.py`, `logbook.py` | Settings, model catalog, model-server metrics, logs | [support.md](agent-board/support.md) |
| `model_entries.py`, `vault.py` | Model entries with encrypted keys | [models.md](agent-board/models.md) |
| `static/*` | The browser UI | [ui.md](agent-board/ui.md) |
| (across files) | Model thinking, shown but never in context | [thinking.md](agent-board/thinking.md) |

Overview and service-wide rules (AC-1..6, `API_REVISION`):
[agent-board/README.md](agent-board/README.md).

### Key flows

- **Create an agent.** The UI posts the form; `machines.py` copies
  `packaging/deploy/install.sh` (and, for SDK source "this working tree", a
  freshly built and stamped wheel) to the machine and runs it. The installer
  gives the agent its own uv and Python, writes `.env` with the board's
  address and token (AC-4) and starts it under supervisord. See
  [deploy.md](deploy.md), AC-MACH-6.
- **A message in a channel.** It reaches only the agents it `@mentions`
  (ROUTER-ADDR-1). Each reached agent gets a turn: the router submits an A2A
  task and polls it (ROUTER-TURN-1). Every turn is a job, shown in the Jobs
  window with its latest progress line (ROUTER-JOB-1).
- **Agent to agent.** Agents never call each other directly (AC-3). An
  agent's reply that mentions another agent, or a `send_to_agent` call, goes
  through the board, so it is in the transcript, the Stop button halts it and
  the hop limit applies (ROUTER-RELAY-*, ROUTER-HALT-1).
- **Tool approval.** A turn that stops at INPUT_REQUIRED becomes an approval
  card in the channel; the answer resumes the task (ROUTER-APPR-1).
- **Thinking.** Reasoning updates are posted as `thinking` rows, shown only
  with "Show thinking", and never put into any model's context (THINK-1..4).
- **Files.** An agent's workspace files are served by its A2A server as plain
  links, `http://<agent>/files/<path>` (CORE-SHARE-*).

## 4. Cross-cutting rules

- **Security.** The board can run shell commands on every machine it knows.
  It listens on one address, `127.0.0.1` by default, refuses any other
  without `AGENT_BOARD_TOKEN`, and never `0.0.0.0` (AC-1, AC-HOST-*). API
  keys go only into an agent's `.env` and are never read back (AC-5).
  Anyone who can reach an agent's port can read its workspace files
  (CORE-SHARE-1).
- **Versions.** `API_REVISION` is the board's HTTP contract; the page's
  `EXPECTS_API` must match it (AC-API-1). Every build carries its source
  (version, commit, whether it had uncommitted changes) in `build_info()`; agents report theirs in
  `/context` and the board shows it in the Version column (CORE-BUILD-*).
- **Installs are self-contained.** An installed agent uses only its own uv
  and Python, never the machine's (DEPLOY-INST-*). Known gap: on macOS that
  private Python is ad-hoc signed, which the application firewall may block
  (DEPLOY-INST-16).

## 5. Spec conventions

### How specs map to code

- Every source file has **exactly one** section in one spec file. The
  section heading is the file's path in backticks, for example
  ``## `core/agent_factory.py` ``.
- A spec file groups the files of one area.
- `tests/test_design_spec.py` checks the mapping: it fails when a source file
  has no section, has two, or a section names a file that no longer exists.

| Area | Spec | Code |
|---|---|---|
| Package root, factory, events, registry, logging, build info, file links | [core.md](core.md) | `__init__.py`, `__version__.py`, `core/`, `models/` |
| The agent YAML file | [agent-yaml.md](agent-yaml.md) | read by `core/agent_config.py`, `core/agent_factory.py` |
| Lean runtime | [runtime-lean.md](runtime-lean.md) | `agents/lean/` |
| Google ADK runtime | [runtime-adk.md](runtime-adk.md) | `agents/adk/` |
| Deepagents runtime | [runtime-deepagent.md](runtime-deepagent.md) | `agents/deepagent/` |
| Tools and skills | [tools.md](tools.md) | `tools/` |
| MCP tools | [mcp.md](mcp.md) | `tools/mcp/` |
| A2A transport | [transport-a2a.md](transport-a2a.md) | `transports/a2a/` |
| Discord transport | [transport-discord.md](transport-discord.md) | `transports/discord/` |
| Workflows | [workflows.md](workflows.md) | `workflows/` |
| Command line | [cli.md](cli.md) | `cli/` |
| Installing agents on a machine | [deploy.md](deploy.md) | `packaging/deploy/`, Docker files, run scripts |
| agent-board | [agent-board/](agent-board/README.md) | `agent_board/` |
| A2UI web client | [a2ui.md](a2ui.md) | `a2ui/` |

### How to read a section

Each file section has the same parts; a part with nothing in it is left out.

- **Does:** what the file is responsible for, in one or two sentences.
- **Rules:** numbered behaviour the code must keep. Each rule has an ID such
  as `LEAN-LOOP-4`, so a prompt or a review can point at it.
- **Interface:** the functions, classes, routes or flags other code uses.
- **Tests:** where the rules are checked.

Rules say *what* and *why*, not *how*, so a reader can tell whether the code
obeys them.

### Using it for a code change

1. Find the spec section for the file you want to change.
2. Write the change as an edit to the spec first: add, change or remove rules.
3. Paste the edited section into the prompt with: "Change the code so it
   matches this spec. Keep every rule not mentioned. Update the tests."
4. Commit the spec edit together with the code.

Example prompt:

> In `docs/design/agent-board/router.md`, rule ROUTER-RELAY-6 is new:
> "When an agent was asked by another agent and its reply mentions nobody,
> the board sends the reply back to the agent that asked." Change
> `agent_board/router.py` to follow it, keep the other rules, and add a
> test.

### Keeping it in sync

- New source file → add a section for it in the spec of its area.
- Deleted or renamed file → remove or rename its section.
- Behaviour change → change the rule; never leave a rule the code no longer
  follows. Update this page when a flow or a cross-cutting rule changes.
- Rule IDs are never reused. When a rule goes away, delete it; do not
  renumber the others.

## 6. Terms

- **Agent**: one configured AI agent (an `agent.yaml`, instructions, skills
  and a workspace) run by one runtime.
- **Runtime** (`agent_framework`): the engine that runs the agent loop:
  `lean`, `adk` or `deepagent`.
- **Transport**: how an agent is reached: A2A or Discord.
- **Board**: agent-board, the service that installs agents on machines and
  lets them talk in channels.
- **Machine**: a computer the board reaches over SSH (or the local one) and
  installs agents on.
- **Qualified name**: `<agent>.<machine>`, how the board addresses an agent
  (AC-2).
- **Core tools**: tools every agent gets without listing them.
- **Job**: one agent turn the board is following (ROUTER-JOB-1).
