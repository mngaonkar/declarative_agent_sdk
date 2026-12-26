# SDK API reference

Every class and function the package exports, with its signature and what it
does. For the YAML keys, quick start and examples, see [sdk.md](sdk.md); for
how it all fits together, see [design/README.md](design/README.md).

Everything below can be imported from the package root unless a section says
otherwise:

```python
from declarative_agent_sdk import AgentFactory, AIAgentServer, DiscordAgentServer
```

**Contents**

1. [Building agents](#1-building-agents): `AgentFactory`, `resolve_agent_framework`
2. [The agent interface](#2-the-agent-interface): `BaseAgent`
3. [Runtimes](#3-runtimes): `LeanAIAgent`, `ADKAIAgent`, `LangChainAIAgent`
4. [Events](#4-events): `AgentEvent`, `from_adk_event`
5. [Serving over A2A](#5-serving-over-a2a): `AIAgentServer`, `AIAgentExecutor`, `AIAgentClient`, formatters
6. [Serving on Discord](#6-serving-on-discord): `DiscordAgentServer`, helpers
7. [Tools and skills](#7-tools-and-skills): `ToolRegistry`, `SkillRegistry`, built-in tools
8. [MCP](#8-mcp): `McpHub` and friends
9. [Workflows](#9-workflows): `WorkflowFactory`, `WorkflowRegistry`, `AIWorkflow`, `AIWorkflowServer`
10. [Registries and helpers](#10-registries-and-helpers): `AgentRegistry`, `ModelFactory`, logging, tokens, utils

---

## 1. Building agents

### `AgentFactory`

Builds an agent from YAML. The `agent_framework` key picks the runtime, and
that runtime runs the agent end to end. All methods are static.

| Method | Returns | What |
|---|---|---|
| `from_yaml_file(yaml_file_path: str)` | `BaseAgent` | Load a YAML file. Relative paths in it (`instruction_file`, `skills_directory`, `workspace_directory`, …) are taken against the file's folder. |
| `from_yaml_string(yaml_string: str)` | `BaseAgent` | Same, from a string. Relative paths are taken against the current directory. |
| `from_dict(config: dict)` | `BaseAgent` | Same, from a parsed dict. |
| `load_config(yaml_file_path: str)` | `dict` | Read and path-resolve the YAML without building an agent. |

```python
agent = AgentFactory.from_yaml_file("configs/agent.yaml")
print(agent.run_sync("What is in my workspace?"))
```

Credentials (`OPENAI_API_KEY`, …) come from the environment or a `.env` file
(see [sdk.md › Environment variables](sdk.md#environment-variables)).

### `resolve_agent_framework(config: dict) -> str`

Returns `"lean"` (the default), `"adk"` or `"deepagent"` for a config dict.
It reads `agent_framework`, or the legacy key `backend`, and accepts the
aliases `simple`/`esp` → lean, `google_adk` → adk, and
`langchain`/`langgraph` → deepagent.

---

## 2. The agent interface

### `BaseAgent`

The interface every runtime implements, and the only one the transports use.
Each agent also has `name`, `description`, `workspace_directory` and
`agent_card` (the A2A card) attributes.

| Method | What |
|---|---|
| `async run_query(query: str, session_id: str \| None = None)` | Async generator of [`AgentEvent`](#agentevent)s for a plain-text query. The same `session_id` continues the same conversation. |
| `async invoke(context)` | The same, for an A2A `RequestContext`. Used by the A2A executor; it also handles approval answers. |
| `async tool_confirmation(context_id: str, session_id: str, yes: bool)` | Resume a turn paused for tool approval: `yes=True` runs the tool, `False` refuses it. Yields the rest of the turn's events. |
| `confirm_tool(...)` | Older name for `tool_confirmation`. |
| `async run_query_and_collect(query, session_id=None) -> str` | Run a turn and return only the final answer text. |
| `run_sync(input_text, session_id=None) -> str` | Blocking version of `run_query_and_collect`. It can't be called from inside a running event loop. |

```python
async for event in agent.run_query("List files", session_id="s1"):
    if event.kind == "tool_approval":
        async for e in agent.tool_confirmation(event.tool_call_id, "s1", yes=True):
            ...
    elif event.is_final_response():
        print(event.text)
```

Sessions are kept in process memory and are lost on restart.

---

## 3. Runtimes

The factory builds one of these from the YAML. You can also construct them
directly: constructor parameters match the YAML keys described in
[sdk.md › Agent YAML reference](sdk.md#agent-yaml-reference).

Parameters shared by all three:

| Parameter | Default | What |
|---|---|---|
| `name` | required | Agent name |
| `instruction_file` | `""` (lean) / required | Markdown system prompt |
| `description` | `""` | Short description (goes on the agent card) |
| `tools` | `None` | Names or callables. `None` gives the core tools plus every skill-folder tool; a list gives the core tools plus exactly these. |
| `tools_approval_required` | `True` | Pause for a person's approval before running a tool |
| `mcp_servers` | `None` | The `mcp_servers` block ([§8](#8-mcp)) |
| `config_dir` | `None` | Folder that relative paths are taken against |
| `skills_directory` | `"skills"` | Skills folder |
| `skills` | `None` | Skill paths (adk / deepagent discovery) |
| `workspace_directory` | `"workspace"` | The agent's working folder; its files are served at `/files/<path>` over A2A |
| `model` | runtime-specific | Model name, or a model object |
| `max_output_tokens` | runtime-specific | Output token cap |
| `publish_url` | `None` | URL the A2A card advertises |
| `output_key`, `input_key_map` | `None` | Workflow state keys for the answer and the prompt |
| `context_window`, `enable_truncation`, `truncate_strategy`, `safety_margin` | `None`, `False`, `"end"`, `100` | Trim input to fit the context ([`fit_to_context_window`](#fit_to_context_window)) |

### `LeanAIAgent`

The default runtime: the SDK's own ReAct loop against any OpenAI-compatible
`/chat/completions` endpoint, with progressive skills.

Additional parameters:

| Parameter | Default | What |
|---|---|---|
| `provider` | `"openai"` | Provider name (`openai`, `vllm`, `google`, …) |
| `endpoint_url` | `None` | API base URL (a local server, vLLM, llama.cpp, …) |
| `api_key` | `None` | Key; otherwise read from the provider's environment variable |
| `temperature` | `0.7` | Sampling temperature |
| `request_timeout` | `None` (300 s) | Seconds for one model call |
| `max_tool_iterations` | `32` | Model calls allowed per turn |
| `max_step_retries` | `3` | Retries of a failed step |
| `max_no_tool_continues` | `4` | Nudges when the model stops without calling a tool and without saying it's done |
| `history_limit` | `None` | Messages of conversation kept |
| `context_window` | `None` (asked of the server) | Tokens; the oldest history is dropped as a prompt nears it |
| `tool_payload_keep`, `tool_payload_max_chars` | `3`, `2000` | Older large tool payloads are shortened in place |
| `retry_malformed_tool_calls` | `None` (0) | Extra attempts when the server can't parse a tool call |

Additional methods:

| Method | What |
|---|---|
| `context_report() -> dict` | Size of the prompt prefix (instructions, skills catalogue, tool schemas) and of each session's history. Served at `GET /context`. |
| `reset_context(session_id=None) -> dict` | Forget one conversation, or all of them. Served at `DELETE /context`. |

The model's reasoning (`<think>` blocks, `reasoning_content`) is sent as
`thinking` events and removed from the history, so it is never sent back to
the model.

### `ADKAIAgent`

Runs the agent with Google ADK's `Runner`. The default model is
`gemini-2.5-flash-lite`. Tool approval uses ADK's
`FunctionTool(require_confirmation=…)`. It also has
`adk_content_from_message(message)`, which converts an A2A message to ADK
`Content`.

Module-level callbacks in `declarative_agent_sdk.agents.adk.agent`:
`dynamic_tool_callback` and `dynamic_context_callback` (ADK before-tool and
before-model hooks).

### `LangChainAIAgent`

Runs the agent with `deepagents.create_deep_agent` (LangGraph). The default
is `model="claude-sonnet-4-6"` with `provider="anthropic"`. Tool approval uses
LangGraph interrupts.

Additional parameters:

| Parameter | What |
|---|---|
| `provider` | Provider prefix for the model |
| `middleware` | Extra deepagents middleware |
| `subagents` | deepagents sub-agent definitions |
| `interrupt_on` | Explicit per-tool interrupt config (otherwise built from `tools_approval_required`) |

Also exported: `LangChainEvent`, the deepagent stream item; and, in
`declarative_agent_sdk.agents.deepagent.agent`,
`events_from_stream_chunk(chunk, *, session_id, pending_hitl, agent_name="")`,
which converts one LangGraph `updates` chunk to `AgentEvent`s.

---

## 4. Events

### `AgentEvent`

One step of a turn. All three runtimes produce it, and the transports only
read this type.

Fields: `kind`, `text`, `is_final`, `tool_call_id`, `tool_name`,
`tool_args`, plus the ADK-style `content`, `long_running_tool_ids` and
`actions.requested_tool_confirmations`.

| `kind` | Built with | Meaning |
|---|---|---|
| `text` | `AgentEvent.final_text(text)` | The answer. `is_final_response()` is `True`. |
| `status` | `AgentEvent.status(text)` | Progress, e.g. "Running tool: exec_command — ls -la", "Waiting for the model (call 2)" |
| `thinking` | `AgentEvent.thinking(text)` | The model's reasoning: show it to people, never treat it as the answer |
| `tool_approval` | `AgentEvent.tool_approval(call_id, name, args=None)` | The turn is paused until `tool_confirmation` is called. `tool_confirmation(...)` is an older name for this constructor. |
| `error` | `AgentEvent.error(text)` | The turn failed; `text` says why |

`is_final_response() -> bool` is true for the completed answer, never for an
approval pause.

### `from_adk_event(event) -> AgentEvent | None`

Converts a Google ADK `Event` to an `AgentEvent`. It returns `None` for
events with nothing to act on.

---

## 5. Serving over A2A

### `AIAgentServer(agent, host="0.0.0.0", port=8000)`

Serves any `BaseAgent` over A2A JSON-RPC (Starlette and uvicorn).
`.run()` blocks.

Routes:

| Route | What |
|---|---|
| `GET /.well-known/agent-card.json` | The agent card |
| `POST /` | A2A JSON-RPC: `message/send`, `tasks/get`, `tasks/cancel`, … |
| `GET /context`, `DELETE /context` | `context_report()` / `reset_context()`, plus the SDK build (`sdk`). Agents without these methods answer `supported: false` (GET) or 501 (DELETE). |
| `GET /files/{path}` | A file in the agent's workspace. Dot-files and paths outside the workspace are refused. There is **no authentication**: anyone who can reach the port can read the workspace. |
| `GET /mcp` | Each MCP server's status |

The card URL is `publish_url` if one is set; otherwise
`http://<host>:<port>/`, where `0.0.0.0` is replaced by the address of the
default route.

```python
AIAgentServer(AgentFactory.from_yaml_file("agent.yaml"), host="0.0.0.0", port=8000).run()
```

### `AIAgentExecutor(agent, formatter=None)`

The A2A `AgentExecutor` that `AIAgentServer` uses. It turns events into task
updates:

- `status` events become WORKING updates with text.
- `thinking` events become WORKING updates whose only part is data,
  `{"agent_thinking": text}`.
- `tool_approval` becomes INPUT_REQUIRED.
- The final answer becomes COMPLETED, built by the formatter.

`AIAgentServer` always uses `TextResponseFormatter`. To use another
formatter, build the executor yourself and pass it to the A2A request handler.

### Formatters

In `declarative_agent_sdk.transports.a2a.formatters`:

| Class | What |
|---|---|
| `ResponseFormatter` | Protocol: `format_response(response: str, response_type: ResponseType, args: dict) -> Message` |
| `TextResponseFormatter` | Plain text parts (the default) |
| `A2UIResponseFormatter` | Wraps the final answer in a minimal A2UI surface (one `Text` component bound to the answer), for the [A2UI client](a2ui.md) |

`ResponseType` (in `transports.a2a.utils`): `TASK_COMPLETED`, `TASK_FAILED`,
`TASK_INPUT_REQUIRED`, `TASK_WORKING`.

### `AIAgentClient(agent_url, timeout=300, poll_timeout=60)`

Import it from `declarative_agent_sdk.transports.a2a.client`. A client for
any A2A agent:

| Method | What |
|---|---|
| `async run(query, context_id)` | Send a message and stream the responses |
| `async send_message(message)` | The same, with a ready-made A2A `Message` |
| `async send_tool_confirmation(task_id, context_id, function_id, approved=False)` | Answer an approval request and stream the rest |
| `async submit(query, context_id) -> Task` | Start a turn and return as soon as there is a task to poll |
| `async submit_tool_confirmation(...) -> Task` | Answer an approval request without waiting for the turn to end |
| `async get_task(task_id, history_length=0) -> Task` | Read a task's state (a short request) |
| `async cancel_task(task_id) -> Task` | Ask the agent to stop a task |

agent-board uses `submit` and `get_task`: long turns are polled rather than
held open.

---

## 6. Serving on Discord

### `DiscordAgentServer(agent, token=None, *, ...)`

Serves any `BaseAgent` as a Discord bot. Install the `discord` extra.

| Parameter | Default | What |
|---|---|---|
| `token` | `$DISCORD_BOT_TOKEN` | Bot token |
| `respond_to_mentions` / `respond_to_dms` | `True` / `True` | When to answer |
| `respond_to_all_messages` | `False` | Answer every message in allowed channels |
| `command_prefix` | `None` | e.g. `"!ask "` |
| `allowed_channels` | `None` | Channel IDs to restrict to |
| `session_scope` | `"channel"` | `channel`, `user` or `global`: which messages share a conversation |
| `show_working_updates` | `True` | Live status message while working |
| `show_thinking` | `True` | Include reasoning in it |
| `keep_thinking` | `True` | Leave the final thought-process message in the channel |
| `tool_confirmation_timeout` | `120.0` | Seconds to wait for ✅ / ❌ |
| `activity_status` | `None` | Bot presence text |
| `format_markdown` | `True` | Convert to Discord-friendly Markdown |
| `reply_as_embed` | `False` | Post answers as embeds |
| `workspace_dir` | `None` | Where to look for files to attach (default: the agent's workspace) |

| Method | What |
|---|---|
| `run()` | Connect and block |
| `async start()` / `async close()` | Same, inside an existing event loop |
| `build_client()` | The `discord.Client` with handlers wired up |
| `extract_query(message) -> str \| None` | The text to answer, or `None` to stay silent |
| `session_id(message) -> str` | The session a message belongs to |
| `async handle_message(message)` | Entry point for every message |

Files the agent mentions (`[[attach:path]]`, Markdown images, URLs, paths)
and images it newly wrote during the turn are attached to the reply (at most
10, about 24 MiB each).

Helper functions in `declarative_agent_sdk.transports.discord.server`, usable
on their own:

| Function | What |
|---|---|
| `to_discord_markdown(text)` | Rewrite GitHub Markdown for Discord (tables become code blocks, HTML is stripped) |
| `split_message(text, limit=2000)` | Split into Discord-sized chunks without breaking code fences |
| `extract_file_refs(text) -> (cleaned, refs)` | Find attachable references in text |
| `resolve_attachable_files(refs, *, max_files=10, max_bytes=…, workspace_dir=None) -> (paths, notes)` | Resolve references to local files, downloading URLs and checking image bytes |
| `resolve_local_file_path(ref, workspace_dir=None)` | Resolve one local reference |
| `snapshot_attachable_files(dirs=None, *, workspace_dir=None)` / `new_files_since(before, after=None, *, workspace_dir=None)` | Spot files written during a turn |
| `strip_attached_refs_from_text(text, refs)` | Remove mentions of files already attached |
| `dedupe_paths_by_content(paths)` | Drop duplicate files |
| `format_working_status(*, thinking_parts, tool_status=None, permanent=False, limit=2000)` | Build the live status message |

The `*_image_*` variants (`extract_image_refs`, `resolve_image_files`,
`snapshot_image_files`, `new_images_since`, `resolve_local_image_path`) are
older names for the same functions.

---

## 7. Tools and skills

### `ToolRegistry`

A global map from tool name to callable. All methods are class methods.

| Method | What |
|---|---|
| `register(name, tool)` / `get(name)` / `get_multiple(names)` | Add and look up tools |
| `list_available() -> list[str]` / `get_all()` / `as_dict()` | What's registered |
| `register_built_in_tools(force=False)` | Load every function in `tools/builtin/` (once) |
| `register_from_scripts_folder(scripts_dir, prefix="") -> int` | Register every function in a folder's Python files |
| `core_tool_names()` / `core_tools()` | Tools every agent gets. Includes the board tools when `AGENT_BOARD_URL` is set. |
| `on_a_board() -> bool` | Whether agent-board set this agent up |
| `resolve(items, agent_name=None, extra=None, keep_unresolved=False)` | Turn a YAML `tools:` list (names or callables) into callables. Unknown names are dropped with a warning and a "did you mean". |
| `dedupe(tools)` / `unknown_tool_message(name, ...)` / `clear()` | Helpers |

To give an agent your own tool, register it and list its name in `tools:`, or
pass the callable in `tools=[...]`. The function's signature and docstring
become the tool schema.

```python
def word_count(text: str) -> int:
    """Count the words in text."""
    return len(text.split())

ToolRegistry.register("word_count", word_count)
```

### `SkillRegistry`

Maps skill names to their folders, for adk and deepagent. The lean runtime
has its own progressive skills loader, driven by `skills_directory`.

Class methods: `register(name, directory, description=None, category=None,
**metadata)`, `register_all_from_directory(skills_directory="skills")`,
`register_multiple_from_directory(skill_directory="skills",
skills_list=None)`, `register_multiple(skills, category=None,
description=None)`, `get_directory(name)`, `get_metadata(name)`,
`get_all_skills_description()`, `list_available(category=None)`,
`list_by_category()`, `is_registered(name)`, `unregister(name)`, `info()`,
`clear()`.

### Built-in tools

`builtin_tools` (`declarative_agent_sdk.tools.builtin`) holds these. Core
tools are always given to an agent; the rest must be listed in `tools:`.

| Tool | Signature | Core? |
|---|---|---|
| `read_file` | `(file_path, encoding="utf-8") -> str` | yes (lean uses its own workspace-confined version) |
| `write_file` | `(file_path, content, mode="w", encoding="utf-8", create_dirs=True) -> str` | yes (same) |
| `exec_command` | `(command, shell=None, timeout=30, cwd=None, env=None, capture_output=True, input_data=None, encoding="utf-8") -> dict` | yes |
| `web_request` | `(url, method="GET", headers=None, body=None, timeout=30, follow_redirects=True, extract_text=True) -> dict` | yes |
| `send_to_agent` | `(agent, message, channel="") -> str`: ask another agent through the board (off a board it says there is none) | yes |
| `read_shared` | `(url, max_chars=40000) -> str`: read a file link another agent shared | yes |
| `write_link` | `(url, path, overwrite=False) -> str`: save a shared file link into the workspace | yes |
| `list_agents` | `(channel="", include_all=False) -> str`: who can be addressed | on a board only |
| `exec_async` | `(command, shell=False, cwd=None, env=None, stdout_file=None, stderr_file=None) -> dict`: start a background process | no |
| `check_exec_async` | `(job_id) -> dict`: status of an `exec_async` process | no |
| `tavily_search` | `(query) -> str` (needs `TAVILY_API_KEY`) | no |

Lean adds its own core tools (`Skill`, `list_skills`, `list_dir`,
`run_script`, and the workspace-confined `read_file` / `write_file`), which
are part of the runtime, not this registry. See [sdk.md › Core tools](sdk.md#core-tools).

---

## 8. MCP

From `declarative_agent_sdk.tools.mcp`. You normally only write the
`mcp_servers` block in YAML ([sdk.md › MCP servers](sdk.md#mcp-servers)), and
the runtimes do the rest. These are for using MCP directly.

| Name | What |
|---|---|
| `start_hub(mcp_servers, workspace, config_dir=None) -> McpHub \| None` | Parse the block and start a hub. `None` when there are no servers. A bad block raises `McpConfigError`; a server that won't start is left out. |
| `parse_mcp_servers(raw, env, workspace, base_dir=None) -> list[McpServerConfig]` | Check the block and fill in `${NAME}` and `${WORKSPACE}` |
| `McpHub(servers, workspace)` | `start()`, `close()`, `tools` (list of `McpTool`), `call(name, arguments=None) -> str` (sync), `async acall(...)`, `status()` |
| `McpServerConfig` | One server: `name`, `transport`, `command`/`args`/`env`/`cwd` (stdio) or `url`/`headers` (HTTP), `tools` allowlist, `approval`, `timeout`, `startup_timeout`. `describe()` never shows secrets. |
| `McpTool` | One server tool: `name`, `server`, `remote_name`, `description`, `input_schema`, `read_only`, `destructive`, `approval`; `needs_approval` |
| `tool_name(server, tool) -> str` | The name the model sees: `<server>__<tool>`, limited to 64 characters |
| `register_lean(hub, registry)` / `adk_tools(hub, approval_required, taken)` / `langchain_tools(hub, taken)` | Wrap hub tools for each runtime |
| `McpConfigError`, `McpError` | Bad config; MCP-layer failure |

---

## 9. Workflows

Multi-step LangGraph graphs defined in YAML: named nodes, each a Python
function you register, joined by edges.

```python
from declarative_agent_sdk import AgentState, WorkflowFactory, register_workflow_functions

register_workflow_functions({"plan_topics": plan, "research_topics": research})
workflow = WorkflowFactory.from_yaml_file("workflow.yaml", AgentState)
graph = workflow.compile()
result = graph.invoke({"user_query": "…", "agents_output": {}})
```

A full example is in [examples/workflow](../examples/workflow/), with its
[guide](examples/workflow.md).

| Name | What |
|---|---|
| `WorkflowFactory.from_yaml_file(path, state_class) -> AIWorkflow` / `from_dict(config, state_class)` / `compile_from_yaml(path, state_class)` | Build (and compile) a graph from YAML |
| `register_workflow_functions(functions: dict)` | Register node and router functions by the names the YAML uses; call it before loading |
| `WorkflowRegistry` | The function registry: `register`, `register_multiple`, `get`, `is_registered`, `list_available`, `clear` |
| `AIWorkflow(name, description, graph, state)` | A built workflow: `compile()`, `graph`, `state`, `agent_card` |
| `AgentState` | Default state type (a `TypedDict` with `user_query`; add keys for node outputs) |
| `AIWorkflowExecutor(graph)` | A2A executor for a compiled graph |
| `AIWorkflowServer(workflow, graph, host="0.0.0.0", port=8000)` | Serve a workflow over A2A; `.run()` blocks |

---

## 10. Registries and helpers

### `AgentRegistry`

A process-wide map from name to agent instance. All methods are class
methods: `register(agent, category=None, **metadata)`,
`register_multiple(agents, category=None)`,
`register_from_yaml_files(yaml_files, category=None) -> int`, `get(name)`,
`get_metadata(name)`, `get_all()`, `list_available(category=None)`,
`list_by_category()`, `is_registered(name)`, `unregister(name)`, `info()`,
`clear()`.

### `ModelFactory.create_model(model_name="gemini-2.5-flash-lite", provider=None, endpoint_url=None, **kwargs)`

Builds the model object for the ADK runtime: a model name for Gemini, or a
LiteLLM wrapper for other providers and custom endpoints.

### Logging

| Function | What |
|---|---|
| `setup_logging(level="INFO", format_string=…, date_format=…, log_file=None, force=False)` | Configure SDK logging once. Later calls are ignored unless `force=True`. |
| `get_logger(name) -> logging.Logger` | A logger, configuring logging first if needed |
| `set_log_level(level)` | Change the level of every SDK logger |

### `fit_to_context_window`

`fit_to_context_window(input_text, max_context_tokens=None, max_output_tokens=None, model="gpt-4", safety_margin=100, truncate_strategy="end") -> str`

Truncates text so that it plus the output tokens fit the model's context.
It is used when `enable_truncation` is on.

### Other exports

| Name | What |
|---|---|
| `__version__` | Package version |
| `AgentContext(agent_name)` / `get_updated_context(agent_name)` | Hook for extra context injected into ADK requests. A placeholder that returns default text; extend it. |
| `utils` | `read_from_file(path)`, `save_to_file(content, path)`, `remove_think_content(text)` |
| `constants` | Shared constants |
