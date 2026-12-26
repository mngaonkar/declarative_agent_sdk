# agent-board store — design spec

Code: `agent_board/store.py`.

## `agent_board/store.py`

**Does:** `Store`, a thin synchronous SQLite wrapper (one connection behind a
lock) at `~/.agent-board/control.db`. It is the board's only durable
state.

**Rules — tables:**

- AC-STORE-1: `machines`: name (unique), host, SSH user/key/port, `is_local`,
  agents root, OS, status, last error, `interfaces` (JSON list of
  `{name, address, family, note}`, returned decoded), `runners` (JSON list
  of the MCP runners found, `npx` / `uvx`, returned decoded) and `checked`
  (when a probe last set the status; empty when never).
- AC-STORE-2: `agents`: machine, name (unique per machine), URL, agent card,
  port, framework, provider, model, tools, description, `ready`, problems,
  install `prefix`, model `endpoint`, `context_epoch`.
- AC-STORE-3: `channels` (name, topic, `halted`, auto-approve level,
  `context_epoch`, `primary_agent_id` — must be a member, cleared when that
  agent leaves; ROUTER-PRIMARY-1), `channel_members`, `messages` (channel, sender kind
  `human`/`agent`/`system`/`thinking`, sender, target, text, time), `settings`
  (key → JSON value).
- AC-STORE-13: `mcp_servers` (name, unique; `spec`, the entry's settings as
  JSON, holding `${NAME}` references and never secret values) and
  `agent_mcp` (agent, server, per-agent `overrides` as JSON), both removed
  with their agent or entry. `mcp_links` returns links with the entry's name
  and spec (MCP-CAT-1, MCP-CAT-5).
- AC-STORE-4: Columns added in later versions are added on open, so an old
  database keeps working.

**Rules — behaviour:**

- AC-STORE-11: With no path given, the database is `~/.agent-board/control.db`,
  or `~/.agents-control/control.db` (a board set up before the rename) when
  only that one exists (`board_home`, `default_db_path`). The choice is
  made by where `control.db` is, never by which folder exists: the board
  creates folders itself (wheels, staged `.env` files), which once switched a
  board onto a new, empty database. The machine driver stages its files in
  the same folder as the database (`board_home`).
- AC-STORE-5: `settings()` returns the shipped defaults overlaid with stored
  values. `update_settings` ignores unknown keys. Defaults:
  `default_framework` lean, `default_provider` openai, `default_model`
  gpt-4o-mini, `default_approval` true, `default_sdk_source` local in a
  source checkout and git when installed as a package (`running_from_checkout`),
  `agent_timeout_seconds` 1800, `poll_interval_seconds` 2,
  `poll_max_interval_seconds` 10, `poll_request_timeout_seconds` 60,
  `approval_timeout_seconds` 300, `transcript_context_messages` 8,
  `max_relay_hops` 0 (no limit), `job_follow_hours` 24, `job_poll_seconds` 60.
- AC-STORE-14: `jobs` (ROUTER-JOB-1): channel, agent (id, and its name kept if
  the agent goes), task and context ids, the starting message, its first 300
  characters, sender, relay depth, state, last status, started / updated /
  finished. `update_job` stamps `finished` when the state is not open
  (`working`, `background`, `input`).
- AC-STORE-15: `models` holds model entries (AC-MODELS-1): name (unique),
  provider, model, endpoint, options (JSON) and `api_key`, the vault's
  ciphertext ('' for none; AC-VAULT-1). `agents.model_id` names the entry an
  agent is on (NULL: its own settings). An entry still named by an agent
  cannot be deleted; `update_model_entry` keeps the stored key unless given
  one ('' removes it).
- AC-STORE-17: `uploads` (BOARD-UPLOAD-1): id (16 hex), channel, name,
  type, size, created. `uploads_dir` is `uploads/` beside the database.
  `delete_uploads(channel)` forgets a channel's rows and returns their ids,
  for the files to be removed too.
- AC-STORE-6: `upsert_agent` records an install result or an `--list` entry,
  matched by machine and name. `prune_agents` drops records of agents no
  longer on the machine.
- AC-STORE-7: `agent_by_qualified` matches `<agent>.<machine>`
  case-insensitively.
- AC-STORE-8: Auto-approve levels per channel: `''` ask every time, `safe`
  approve everything except shell tools and destructive MCP tools
  (ROUTER-APPR-2), `all` approve everything.
- AC-STORE-9: `bump_channel_context` / `bump_agent_context` add 1 to a
  counter that is part of the conversation id (ROUTER-CTX-1), which is how
  "clear" starts a fresh conversation.
- AC-STORE-10: `recent_transcript(channel, limit, exclude_id)` returns the
  last lines for a prompt, without the message being dispatched (it is added
  separately) and with runs of approval bookkeeping squashed into one line.

- AC-STORE-16: `messages(channel, …, thinking=False)` leaves out `thinking`
  rows unless asked (THINK-3): they are for people watching, and nothing that
  builds a prompt asks for them, so `recent_transcript` never includes one.

**Tests:** `tests/test_agent_board.py` (`TestStore` and others),
`tests/test_thinking.py`.
