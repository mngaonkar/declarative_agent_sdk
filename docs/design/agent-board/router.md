# agent-board router — design spec

Code: `agent_board/router.py`.

## `agent_board/router.py`

**Does:** `ChannelRouter` turns channel messages into agent turns over A2A,
relays agents' mentions to other agents, handles tool approvals and the kill
switch, and streams everything to browsers through `EventBus` (SSE).

**Rules — addressing:**

- ROUTER-ADDR-1: A message reaches only the agents it `@mentions`. A message
  with no mention is posted and costs nothing.
- ROUTER-ADDR-2: A mention is `@` at the start of a word followed by a name or
  `name.machine`. `user@host` is not a mention. Mentions are de-duplicated in
  order.
- ROUTER-ADDR-3: A mention is matched against the channel's members
  (`resolve_member`): exact qualified name, or a bare name that only one
  member has. A non-member mention from a person gets a system reply saying
  why; from an agent it is treated as prose and only logged.

**Rules — a turn:**

- ROUTER-TURN-1: Each turn is submit-and-poll (A2A-CLIENT-1): submit, then
  poll every `poll_interval_seconds` (growing to `poll_max_interval_seconds`)
  until the task finishes or `agent_timeout_seconds` (default 1800) runs out —
  which ends the channel's wait, not the job (ROUTER-JOB-2).
- ROUTER-TURN-2: Status updates show as "working" on the board. Updates that
  are the agent talking — at least `SUBSTANTIVE_CHARS` (280) long, or
  addressing a channel member — are posted as its messages, once each, and
  their mentions are relayed. The final answer is posted unless it repeats
  what was already posted.
- ROUTER-TURN-5: A runtime progress line (`PROGRESS_PREFIXES`: "Calling
  tools:", "Running tool:", "Denied tool:", "Step failed", "Waiting for the
  model", "Working…") is never the agent talking, whatever it quotes: a
  command containing `@name` must not hand off.
- ROUTER-TURN-6: The agent's reasoning arrives as a marked data part, not
  text, and is handled by THINK-2 ([thinking.md](thinking.md)): stored as a
  `thinking` row, never posted as speech or relayed.
- ROUTER-TURN-3: A failed or timed-out turn posts a system message that says
  what to do (for example, which timeout to raise), not just the error.
- ROUTER-TURN-4: `working()` reports which agents are mid-turn in which
  channels, for the sidebar.

**Rules — the prompt an agent receives:**

- ROUTER-PROMPT-1: In order: "You are '<agent>' in the channel #<name>
  (topic)", the roster of other members with their descriptions, the self
  block, how to bring in another member, the last
  `transcript_context_messages` (default 8) channel lines, and "<sender>
  says: <text>". The message being sent is not repeated in the history.
- ROUTER-PROMPT-2: The self block names the agent's machine and its tools
  (core tools plus its extra `tools:`), says its tools act on that machine,
  says that hostnames and `user@host` are not agents, and gives the link form
  for its files (`<agent url>files/<path>` with an example). It says to read
  another agent's link with `read_shared` and to keep one with `write_link`,
  and that to show a file it should save it under `workspace/` and link it:
  the board previews links, `attachments/` is not served, and `[[attach:…]]`
  works only on Discord.
- ROUTER-PROMPT-3: The agent is told to mention someone only when it needs
  them, since every mention costs a model call.
- ROUTER-PROMPT-4: A message carrying links to files attached on the board
  is followed by a note on how to use them (BOARD-UPLOAD-3).

**Rules — agent-to-agent:**

- ROUTER-RELAY-1: An agent's posted text is its outbound mail: every member it
  mentions gets a turn, one hop deeper. This is the only agent-to-agent path;
  `send_to_agent` posts to the board and lands here too.
- ROUTER-RELAY-2: A self-mention is dropped.
- ROUTER-RELAY-3: Within one turn, a peer is dispatched to at most once, even
  if the agent names it in several updates.
- ROUTER-RELAY-4: A halted channel relays nothing and says so.
- ROUTER-RELAY-5: With `max_relay_hops` > 0, a relay deeper than that stops
  with a system message.

**Rules — tool approval:**

- ROUTER-APPR-1: A turn that asks for tool approval (INPUT_REQUIRED) creates
  a `PendingApproval` shown in the channel with the tool and its arguments.
  The answer is sent back to the same task and the turn continues.
- ROUTER-APPR-2: Channel auto-approve: `safe` approves everything except shell
  tools (`exec_command`, `exec_async`, `check_exec_async`, `run_script`),
  which it denies, and destructive MCP tools, which it leaves to a person
  (MCP-BOARD-3); `all` approves everything. Auto-approvals are posted in the
  channel.
- ROUTER-MCP-1: `remember_mcp` keeps each agent's last `/mcp` reading, used
  for prompts and the `safe` level (MCP-BOARD-2, MCP-BOARD-3).
- ROUTER-APPR-3: No answer within `approval_timeout_seconds` (default 300)
  denies the call, and the channel is told.

**Rules — primary agent:**

- ROUTER-PRIMARY-1: A channel may have a primary agent, one of its members. A
  person's message that mentions no one is dispatched to it (Stop still
  applies); a message with mentions goes only to those named. Only people's
  messages: an agent's reply with no mention is not sent on, or two agents
  could bounce replies forever. Without a primary, a message with no mention
  reaches no one, as before.
- ROUTER-PRIMARY-2: The prompt's roster says who the primary is: the primary
  is told that unaddressed messages are for it; the others, which member
  they go to.

**Rules — stop and clear:**

- ROUTER-HALT-1: `halt(channel, true)` cancels the channel's in-flight turns
  at once and refuses new dispatches and relays until resumed. Both are
  posted in the channel. Their jobs become `stopped` (the board stopped
  following; the agents are not sent tasks/cancel).

**Rules — jobs:**

- ROUTER-JOB-1: Every turn is a job, recorded when its task is submitted:
  agent, A2A task and context ids, the message that started it, its first
  words, state, and the agent's last progress line. Each change of that line
  is recorded and pushed to browsers at once (a `jobs` event), so the Jobs
  window shows the step under way. States: `working`,
  `background`, `input` (waiting for an approval), then `completed`,
  `failed`, `canceled`, `lost`, `stopped` or `expired`.
- ROUTER-JOB-2: When `agent_timeout_seconds` runs out, the channel is told
  "⏱ still working … the board keeps following job #N", and the job moves to
  `background`: polled every `job_poll_seconds` (default 60) for up to
  `job_follow_hours` (default 24). Its result is posted in the channel when
  it comes, after a line "↳ @agent finished job #N (started HH:MM UTC):
  “…”", and its mentions are relayed as usual. After `job_follow_hours` the
  job is `expired` and the channel told it was not cancelled. The task is
  never cancelled for running long.
- ROUTER-JOB-3: An agent that answers "task not found" has restarted since
  (it keeps tasks in memory): the job is `lost` and the channel told to ask
  again. In the background, an agent that cannot be reached is retried at
  the next poll instead.
- ROUTER-JOB-4: A channel's jobs are listed newest first, each saying whether
  this board process is following it.
- ROUTER-JOB-5: Check now wakes a job's poll at once. Cancel sends A2A
  tasks/cancel to the agent (A2A-SERVER-7); the follow loop then sees the
  task cancelled and says so. A finished job cannot be cancelled.
- ROUTER-JOB-6: When the board starts, every open job is followed again
  without being resubmitted; one whose agent is gone is `lost`, and one that
  was waiting for an approval is followed again (its approval card did not
  survive the restart).
- ROUTER-CTX-1: An agent's conversation id for a channel is
  `ac-<channel>-<agent>`, with `-<channel epoch>.<agent epoch>` added once
  either counter is above 0. A new id means a fresh conversation.
- ROUTER-CTX-2: Clear conversation (`clear_channel`) deletes the channel's
  messages, bumps the channel counter, and asks every member to free its old
  history (`DELETE /context`). Clear context (`clear_agent`) bumps the agent
  counter and asks that agent to free all its history. Freeing is best
  effort: the new id already makes the next turn clean.

**Rules — peer log:**

- ROUTER-PEER-1: `record_peer_message` adds an agent-to-agent exchange that a
  tool reported to the transcript.

**Interface:** `post_human`, `dispatch`, `relay`, `resolve_approval`, `halt`,
`clear_channel`, `clear_agent`, `working`, `announce_auto_approve`,
`record_peer_message`; `context_id_for`, `mentions`, `resolve_member`;
`EventBus.subscribe/unsubscribe/publish`.

**Tests:** `tests/test_agent_board.py`.
