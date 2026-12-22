# agent-board — model thinking

A model's reasoning, where it shares it, shown on the board for the people
watching and kept out of every model's context.

## Agent side: `agents/lean/runtime/loop.py`, `llm.py`, `transports/a2a/executor.py`

- THINK-1: The lean loop takes the reasoning from `<think>`, `<thinking>`
  and `<thought>` blocks in the reply (and from a bare `…</think>`, when the
  chat template opened the block), and from a `reasoning_content` or
  `reasoning` field (vLLM and other servers with a reasoning parser). It is
  sent as a `thinking` event, never as status and never as the answer: a
  reply that is only reasoning is asked once for its answer. The assistant
  message kept in the history has the reasoning removed, so no later call
  sends it back. Against Gemini's OpenAI-compatible endpoint the client asks
  for thoughts (`include_thoughts`) and stops asking if that is refused.
  The A2A executor sends a `thinking` event as a WORKING update whose only
  part is data `{"agent_thinking": text}` — not text, which a client would
  read as progress or, once long, as the agent talking.

## Board side: `agent_board/router.py`, `store.py`, `server.py`

- THINK-2: While following a turn, the board reads the task with its recent
  history (40 messages) and posts each reasoning update it has not posted
  yet, by A2A message id, as a `thinking` row from the agent, before the
  answer. A row is at most 20,000 characters. A job resumed after a board
  restart posts none of what is already there. Mentions in reasoning are
  never relayed.
- THINK-3: `Store.messages` leaves `thinking` rows out unless asked
  (`thinking=True`); `GET /api/channels/{id}/messages?thinking=1` asks. Nothing
  that builds a prompt asks, so the channel transcript prepended to a
  dispatch never includes reasoning.

## Page: `agent_board/static/*`

- THINK-4: **Show thinking** in the channel header, remembered per browser,
  shows `thinking` rows as a dimmed, folded line ("💭 thinking — …") that opens
  to the full text. Off, the page neither loads nor shows them; changing it
  reloads the channel.

**Tests:** `tests/test_thinking.py`, `tests/test_lean_runtime.py`
(TestLeanLoop thinking tests, TestGeminiThoughts).
