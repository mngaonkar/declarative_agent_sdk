# agent-board — model entries

A model endpoint (provider, model, endpoint, key and call settings) set up
once on the Models tab, which agents refer to instead of carrying their own
copy. The board writes an entry into every agent that uses it, so agents still
run on their own, and keeps its key encrypted.

Routes: [server.md](server.md) (AC-SERVER-17). Table: [store.md](store.md)
(AC-STORE-15). Screen: [ui.md](ui.md) (AC-UI-MODELS-*). Listing:
[support.md](support.md) (AC-CATALOG-3).

## `agent_board/model_entries.py`

**Does:** checks a model entry, and turns one into the agent.yaml settings it
owns.

**Rules:**

- AC-MODELS-1: An entry has a unique name (letters, digits, `.`, `-`, `_`), a
  provider (`openai`, `google`, `anthropic`, `vllm`), a model ID, an optional
  endpoint (`http(s)://`; required for `vllm`), an optional key, and optional
  `temperature` (0–2), `max_tokens` and `request_timeout`. A key is one token
  with no spaces, quotes, `$`, `` ` `` or backslashes, like an agent's own.
- AC-MODELS-2: An entry owns `provider`, `model`, `endpoint.url`,
  `temperature`, `max_tokens` and `request_timeout` in the agent.yaml of each
  agent on it (`MANAGED`). A setting the entry leaves empty is removed from
  those agents, so the entry is the whole truth. The key goes into the
  agent's `.env` under its provider's variable (`OPENAI_API_KEY` for
  openai and vllm, `GOOGLE_API_KEY`, `ANTHROPIC_API_KEY`).
- AC-MODELS-3: Saving an entry brings every agent on it up to date, in
  parallel: agent.yaml rewritten (comment header kept) and the agent
  restarted, only when its settings actually change; the key is written again
  only when it is new, or when the provider now reads it from another
  variable. Each agent's outcome is reported; one unreachable machine does
  not stop the others.
- AC-MODELS-4: Creating an agent with a model entry installs it with the
  entry's provider, model, endpoint and key, then writes the call settings.
- AC-MODELS-5: An agent on an entry keeps the entry's values whatever its
  settings form or raw YAML says: they are merged over any edit on save. A key
  typed in its settings is not saved, with a warning. Choosing "none" leaves
  its files as they are, now its own settings.
- AC-MODELS-6: **Test** asks the endpoint for its models from the board,
  with the form's values saved or not, and the stored key when none is typed;
  it says whether the model ID is in the list. A vllm endpoint must also be
  reachable from each agent's machine, which this does not check.
- AC-MODELS-7: **Import from agents** reads each agent not on an entry (its
  agent.yaml, else the board's record), creates one entry per distinct
  provider + model + endpoint + call settings, named after the model ID, and
  links those agents. Keys stay in the agents' `.env`; nothing is rewritten or
  restarted. Agents with no provider and model are skipped.
- AC-MODELS-8: An entry used by agents cannot be deleted. Moving an agent
  onto an entry without a key, where its `.env` lacks the provider's key and
  the provider is not vllm, warns.
- AC-MODELS-9: A test conversation with an entry, from the board,
  using the entry's values (saved or as typed). The page sends the whole
  conversation each time: user and assistant turns of text, ending with the
  user's, at most 100 messages and 200,000 characters (otherwise a 400).
  Google and Anthropic are called natively unless an endpoint is set,
  everything else at `<endpoint>/chat/completions`. Replies are streamed
  to time them: the reply comes back with the time to the first token (TTFT,
  thinking counts), output tokens per second after it, total time and the
  reported token counts (estimated from the stream, and marked so, when the
  server reports none). A provider's failure is a result with its own
  reason, never a 500. The stored key is
  used when none is typed, unless "Remove the stored key" is ticked. The
  call waits 120 s, or the entry's timeout if that is longer, up to 300 s. Nothing
  is stored and no agent is involved.

**Tests:** `tests/test_model_entries.py`.

## `agent_board/vault.py`

**Does:** encrypts the secrets the board keeps — model entries' API keys.

**Rules:**

- AC-VAULT-1: Fernet, with the key in `secret.key` beside the database (mode
  0600), created on first use with `O_EXCL` so two boards starting at once
  cannot each write their own. The database alone holds no usable key.
- AC-VAULT-2: An empty secret is stored as empty. A token the key cannot
  decrypt (the key file replaced or lost) raises `VaultError`, a
  `ValueError` whose message says to enter the key again.
- AC-VAULT-3: A stored key never leaves the board except into the `.env` of
  an agent on its entry. No route returns it: entries report `has_key`.

**Tests:** `tests/test_model_entries.py` (`TestVault`, `TestEntries`).
