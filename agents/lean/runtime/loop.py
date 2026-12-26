"""Lean deliberative agent loop (plan → act → reflect → retry).

Unlike a bare ReAct “exit when no tool calls” loop, this runtime:

1. Deliberates (pros/cons, clarifying questions, plan).
2. Executes the plan step by step via tools.
3. On step failure, reasons and retries up to N times, then asks the user.
4. When the model returns no tool call, re-reasons over progress and only
   exits on explicit done/ask (or budget exhaustion).

Tool approval (Discord/A2A) still pauses mid-batch when required.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Tuple

from declarative_agent_sdk.core.agent_logging import get_logger
from declarative_agent_sdk.agents.lean.runtime.chat_backend import ChatBackend
from declarative_agent_sdk.agents.lean.runtime.llm import LLMError, MalformedToolCall
from declarative_agent_sdk.agents.lean.runtime.skills import SkillRegistry
from declarative_agent_sdk.agents.lean.runtime.tools import AUTO_APPROVE_TOOLS, LeanToolRegistry

logger = get_logger(__name__)

# Explicit control tags the model should emit (parsed out of user-facing text).
_DECISION_RE = re.compile(
    r"\[\[\s*decision\s*:\s*(done|ask|continue)\s*\]\]",
    re.IGNORECASE,
)
_PHASE_RE = re.compile(
    r"\[\[\s*phase\s*:\s*(plan|act|reflect|done|ask)\s*\]\]",
    re.IGNORECASE,
)
# Common reasoning wrappers (Qwen/DeepSeek-style and generic).
_THINK_RE = re.compile(
    r"<think>(.*?)</think>",
    re.IGNORECASE | re.DOTALL,
)
_THINK_ALT_RE = re.compile(
    r"<thinking>(.*?)</thinking>",
    re.IGNORECASE | re.DOTALL,
)
# Gemini's OpenAI-compatible API, asked to include its thoughts.
_THOUGHT_RE = re.compile(
    r"<thought>(.*?)</thought>",
    re.IGNORECASE | re.DOTALL,
)
# A chat template that opens the block itself leaves only the closing tag.
_THINK_CLOSE_ONLY_RE = re.compile(r"^(.*?)</think>", re.IGNORECASE | re.DOTALL)

_PHASE_LABELS = {
    "plan": "Planning",
    "act": "Acting",
    "reflect": "Reflecting",
    "done": "Finishing",
    "ask": "Asking",
}

_BASE_PROMPT = """You are a careful, iterative AI agent with tools and skills.

# Operating protocol (mandatory)

Work in cycles. Do **not** stop just because you have text and no tool call.

## 1. Deliberate (every new user request, and whenever stuck)
- Restate the goal in one sentence.
- Note uncertainties, risks, and missing information.
- If the request is ambiguous or unsafe without more info, ask clarifying \
questions and end with [[decision:ask]].
- Otherwise produce a short ordered **plan** (numbered steps). Prefer \
loading a matching skill before acting.

## 2. Execute one step at a time
- Call tools for the **next** plan step only (batch small).
- After each tool result, reflect: did the step succeed? What changed?

## 3. On failure
- Reason about the error; change approach (different args, tool, or skill).
- Retry the step; the runtime allows up to %(max_step_retries)s consecutive \
tool failures before you must stop and ask the user for help with \
[[decision:ask]].

## 4. When you have no tool call
You must still reason over everything so far, then choose **exactly one**:
- [[decision:continue]] — more work remains (plan next step; usually call tools next)
- [[decision:done]] — goal achieved; give the user a clear final answer
- [[decision:ask]] — blocked or unsure; ask a specific clarifying / help question

Optional phase tag (helpful): [[phase:plan|act|reflect|done|ask]]

**Only exit the task with [[decision:done]] or [[decision:ask]].**  
If you omit a decision tag after producing only reasoning, the runtime will \
nudge you to continue iterating.

# Skills
You are extended through SKILLS. Each is listed with name + description only \
until loaded.

RULE: if a request matches a skill description, call the Skill tool with that \
name before other tools for that task (unless no skill applies).

Available skills:
%(skills)s

# Style
- Be concise with the user; put deep reasoning in short bullets.
- Report what actually happened. Never invent tool success.
- Always include a [[decision:…]] tag when you are not calling tools.
"""

_CONTINUE_NUDGE = (
    "[runtime] You produced a reply without tools and without finishing. "
    "Reflect on progress vs the plan. Then either: (1) call tools for the next "
    "step, or (2) end with [[decision:done]] and the user-facing answer, or "
    "(3) end with [[decision:ask]] and a specific question if blocked. "
    "Prefer continuing work over stopping early."
)

_FORCE_ASK_NUDGE = (
    "[runtime] This step failed %(n)s times in a row. Stop retrying the same "
    "approach. Explain briefly what failed and ask the user for help or "
    "clarification. End with [[decision:ask]]."
)

_ANSWER_NUDGE = (
    "[runtime] You ended the task with no user-facing text, so the user saw "
    "nothing. Write the answer now: what you did, what the result was, and "
    "where any file you produced can be found. If the task did not succeed, "
    "say so and say why. End with [[decision:done]]."
)

_BUDGET_NUDGE = (
    "[runtime] Iteration budget is nearly exhausted. Summarize progress, "
    "deliver the best answer you can, and end with [[decision:done]] or "
    "[[decision:ask]] if you need the user."
)


@dataclass
class PendingApproval:
    """State frozen while waiting for human tool approval."""

    session_id: str
    messages: List[Dict[str, Any]]
    tool_calls: List[Dict[str, Any]]
    index: int
    rounds_left: int
    consecutive_failures: int = 0
    no_tool_continues: int = 0
    tools_used_this_turn: bool = False
    generation: int = 0
    query: Optional[Dict[str, Any]] = None


@dataclass
class LoopEvent:
    """Internal loop event before mapping to AgentEvent."""

    kind: str  # status | thinking | tool_approval | final | error
    text: str = ""
    tool_call_id: str = ""
    tool_name: str = ""
    tool_args: Dict[str, Any] = field(default_factory=dict)


MAX_MALFORMED_RECOVERIES = 2

# Token-budget window (LEAN-LOOP-15). The budget is the context window less
# the reply's room. Past TRIM_AT of it the oldest history goes, down to TRIM_TO.
# The gap between the two is deliberate: a server's prefix cache is a prefix
# match, and dropping one message per turn would change the prefix — and
# re-read the whole prompt — on every turn. Cutting deep once keeps the next
# several turns cached.
CONTEXT_TRIM_AT = 0.9
CONTEXT_TRIM_TO = 0.6
# Characters per token until the server has reported a real count. Lower than
# the usual four on purpose: overestimating trims a little early, while
# underestimating sends a request the server refuses.
DEFAULT_CHARS_PER_TOKEN = 3.5
# Room for the reply when the client sets no max_tokens.
DEFAULT_OUTPUT_RESERVE = 4096
# How long to wait before asking a server that did not say its context size
# again: a server that was down at the first request may be up by the next.
CONTEXT_PROBE_RETRY_S = 300.0

# What a tool call's arguments become when they are not a JSON object. The
# history is re-sent on every request and llama.cpp parses each past call's
# arguments again: one broken call left in it fails every later request with
# "failed to parse tool call arguments" — the session is stuck, and the error
# blames the model's newest call. So a broken call is replaced at once with
# this valid marker, which also tells the model what happened.
UNREADABLE_ARGS = "_unreadable_arguments"


def _repair_tool_calls(tool_calls: List[Dict[str, Any]]) -> int:
    """
    Make every call's arguments a JSON object string; how many were broken.

    A broken call keeps its name and id, with arguments
    ``{"_unreadable_arguments": <length of what arrived>}``.
    """
    broken = 0
    for call in tool_calls or []:
        fn = call.get("function")
        if not isinstance(fn, dict):
            continue
        raw = fn.get("arguments")
        if isinstance(raw, dict):
            fn["arguments"] = json.dumps(raw, ensure_ascii=False)
            continue
        text = raw if isinstance(raw, str) else ""
        try:
            parsed = json.loads(text or "{}")
        except (TypeError, ValueError):
            parsed = None
        if not isinstance(parsed, dict):
            fn["arguments"] = json.dumps({UNREADABLE_ARGS: len(text)})
            broken += 1
    return broken



# What a progress line shows of a call: the argument that says what it does.
_PREVIEW_KEYS = ("command", "cmd", "script", "code", "query", "url", "path",
                 "name", "file", "target", "agent")
PREVIEW_CHARS = 160


def _call_preview(args: Dict[str, Any], limit: int = PREVIEW_CHARS) -> str:
    """
    One line naming what a tool call works on — the command it runs, the file
    or URL it touches — so "Running tool" says which step this is. Values the
    model wrote are shown, never content (file bodies are not preview keys).
    """
    if not isinstance(args, dict):
        return ""
    value = next((args[k] for k in _PREVIEW_KEYS
                  if isinstance(args.get(k), (str, int, float)) and str(args[k]).strip()),
                 None)
    if value is None:
        value = next((v for v in args.values()
                      if isinstance(v, str) and v.strip() and len(v) <= 400), None)
    if value is None:
        return ""
    text = str(value)
    extra = args.get("args")
    if isinstance(extra, list) and extra:
        text += " " + " ".join(str(a) for a in extra)
    elif isinstance(extra, str) and extra.strip():
        text += " " + extra
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _unreadable_chars(call: Dict[str, Any]) -> Optional[int]:
    """For a call _repair_tool_calls marked broken, how long it was; else None."""
    raw = (call.get("function") or {}).get("arguments")
    if not isinstance(raw, str) or UNREADABLE_ARGS not in raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if isinstance(parsed, dict) and set(parsed) == {UNREADABLE_ARGS}:
        return int(parsed[UNREADABLE_ARGS] or 0)
    return None


def _malformed_nudge(chars: Optional[int]) -> str:
    where = f" after about {chars:,} characters" if chars else ""
    return (
        "[runtime] Your last tool call could not be read: its arguments were "
        f"corrupted{where}, so nothing ran and nothing was written. Do the same "
        "work again in smaller calls:\n"
        "- to change a file that already exists, use edit_file, one change per "
        "call, quoting only the passage you replace;\n"
        "- to save a file another agent shared, use write_link with its link — "
        "do not retype it;\n"
        "- to write a new long file, write_file the first few KB, then "
        "write_file with append=true for each further part of a few KB.\n"
        "Keep every tool call under about 4,000 characters."
    )


@dataclass
class _TurnState:
    consecutive_failures: int = 0
    no_tool_continues: int = 0
    tools_used_this_turn: bool = False
    asked_for_an_answer: bool = False
    tools_called: List[str] = field(default_factory=list)
    malformed_recoveries: int = 0
    model_calls: int = 0
    # Which run of the session this is (see LeanLoop._stale). A newer message
    # supersedes the turn: it then stops writing to the shared history.
    session_id: str = ""
    generation: int = 0
    superseded: bool = False
    late_tool: str = ""
    late_output: str = ""
    # The message that started the turn. The token budget never drops it or
    # anything after it: a turn that lost its own question would carry on
    # working without knowing what for.
    query: Optional[Dict[str, Any]] = None


class LeanLoop:
    """
    Deliberative multi-session agent loop for agent_framework=lean.

    ``run(query, session_id)`` yields LoopEvents until a final answer, user
    ask, or tool-approval pause. Resume with ``resume(session_id, approved)``.
    """

    def __init__(
        self,
        client: ChatBackend,
        tools: LeanToolRegistry,
        skills: SkillRegistry,
        *,
        instruction: str = "",
        max_tool_iterations: int = 32,
        max_step_retries: int = 3,
        max_no_tool_continues: int = 4,
        history_limit: int = 48,
        # Aged tool payloads: how many interactions stay verbatim, and the size
        # above which older ones are elided. 0 disables.
        tool_payload_keep: int = 3,
        tool_payload_max_chars: int = 2000,
        tools_approval_required: bool = True,
        auto_approve: Optional[set] = None,
        # Tokens. None or 0 asks the server (LEAN-LOOP-15).
        context_window: Optional[int] = None,
    ) -> None:
        self.client = client
        self.tools = tools
        self.skills = skills
        self.instruction = instruction
        self.max_tool_iterations = max_tool_iterations
        self.max_step_retries = max(1, max_step_retries)
        self.max_no_tool_continues = max(1, max_no_tool_continues)
        self.history_limit = history_limit
        self.tool_payload_keep = tool_payload_keep
        self.tool_payload_max_chars = tool_payload_max_chars
        self.tools_approval_required = tools_approval_required
        self.auto_approve = set(auto_approve or AUTO_APPROVE_TOOLS)
        self.context_window = int(context_window or 0) or None
        self._discovered_window: Optional[int] = None
        self._window_probed_at: Optional[float] = None
        self._chars_per_token = DEFAULT_CHARS_PER_TOKEN

        self._history: Dict[str, List[Dict[str, Any]]] = {}
        self._pending: Dict[str, PendingApproval] = {}
        # Per session, the number of the newest turn. Turns run in threads and
        # nothing stops a second message arriving while the first is still in
        # a two-hour exec_command; without this the old turn appended its tool
        # result after the new turn's messages — an orphan tool message that
        # made every later request a 400 ("role 'tool' must be a response to a
        # preceding message with 'tool_calls'").
        self._generation: Dict[str, int] = {}

    def system_prompt(self) -> str:
        prompt = _BASE_PROMPT % {
            "skills": self.skills.catalog(),
            "max_step_retries": self.max_step_retries,
        }
        extra = self.instruction.strip()
        if extra:
            prompt = prompt + "\n\n# Additional instructions\n\n" + extra
        return prompt

    def context_report(self) -> Dict[str, Any]:
        """
        The size of what this agent prefixes to every model request.

        Each turn sends the system prompt plus the whole retained history, so
        this is the figure that explains a turn getting slower as a
        conversation goes on — and the one the board could not see, because a
        model server only reports the request it happened to be given.

        Sizes only: no message content leaves the process.
        """
        system = self.system_prompt()
        sessions = []
        for session_id, history in self._history.items():
            chars = sum(_message_chars(message) for message in history)
            sessions.append({
                "session": session_id,
                "messages": len(history),
                "chars": chars,
                "tokens": self._tokens(chars),
                # Elided payloads are the difference between this history and
                # the one that would have been sent without trimming.
                "elided_messages": sum(
                    1 for message in history
                    if "chars elided" in str(message.get("content") or "")
                ),
                "prompt_chars": chars + len(system),
                "prompt_tokens": self._tokens(chars + len(system)),
            })
        sessions.sort(key=lambda entry: entry["chars"], reverse=True)
        window = self.context_window or self._discovered_window
        budget = self._budget(window) if window else None
        return {
            "system_prompt_chars": len(system),
            "system_prompt_tokens": self._tokens(len(system)),
            "chars_per_token": round(self._chars_per_token, 2),
            "context_window": window,
            "trim_at_tokens": int(budget * CONTEXT_TRIM_AT) if budget else None,
            "history_limit": self.history_limit,
            "tool_payload_keep": self.tool_payload_keep,
            "tool_payload_max_chars": self.tool_payload_max_chars,
            "sessions": sessions,
        }

    def reset(self, session_id: str) -> None:
        self._history.pop(session_id, None)
        self._pending.pop(session_id, None)
        self._begin_turn(session_id)        # a turn still running is now stale

    def reset_all(self) -> int:
        """Forget every session; returns how many there were."""
        count = len(set(self._history) | set(self._pending))
        self._history.clear()
        self._pending.clear()
        for session_id in list(self._generation):
            self._begin_turn(session_id)
        return count

    def _begin_turn(self, session_id: str) -> int:
        generation = self._generation.get(session_id, 0) + 1
        self._generation[session_id] = generation
        return generation

    def _stale(self, turn: "_TurnState") -> bool:
        """True once a newer message (or a reset) has taken over the session."""
        return bool(turn.session_id) and (
            self._generation.get(turn.session_id, 0) != turn.generation)

    @staticmethod
    def _superseded_event(turn: "_TurnState") -> "LoopEvent":
        """
        How a superseded turn ends: its task still gets an answer (the board
        may be following it as a job), but the conversation is left alone.
        """
        text = ("A newer message arrived in this conversation while this turn "
                "was still working, so it stopped here and its result was not "
                "added to the conversation.")
        if turn.late_tool:
            output = turn.late_output.strip()
            if len(output) > 3000:
                output = output[:3000] + "\n...[truncated]"
            text += (f"\n\nThe `{turn.late_tool}` call it was waiting on finished "
                     f"with:\n```\n{output or '(no output)'}\n```")
        return LoopEvent(kind="final", text=text)

    def _trim(self, history: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if len(history) <= self.history_limit:
            return history
        return self._cut(history, len(history) - self.history_limit)

    @staticmethod
    def _valid_cut(history: List[Dict[str, Any]], cut: int) -> int:
        """
        The nearest index to `cut` that leaves a valid tool chain after it.

        Never starts mid tool-response block; walks earlier (keeping more)
        until the suffix is valid, and later only when nothing earlier is.
        """
        while cut < len(history) and history[cut].get("role") == "tool":
            cut += 1
        # Walk cut earlier until the kept suffix has a valid tool-call chain
        # (no orphan tools, no assistant.tool_calls without responses).
        start = cut
        while cut > 0 and not _tool_chain_valid(history[cut:]):
            cut -= 1
        if not _tool_chain_valid(history[cut:]):
            # Nothing earlier is valid either (a broken message lies in the
            # kept part): keep less rather than everything.
            cut = start
            while cut < len(history) - 1 and not _tool_chain_valid(history[cut:]):
                cut += 1
        return cut

    def _cut(self, history: List[Dict[str, Any]], cut: int) -> List[Dict[str, Any]]:
        trimmed = history[self._valid_cut(history, cut):]
        # Last resort: fill any remaining holes rather than send an invalid list.
        _close_open_tool_calls(trimmed, reason="Dropped by history trim.")
        return trimmed

    # ── Token budget (LEAN-LOOP-15) ─────────────────────────────────────

    def _tokens(self, chars: int) -> int:
        """Tokens for `chars`, at the ratio the server last reported."""
        return int(round(chars / self._chars_per_token))

    def _window(self) -> Optional[int]:
        """The context window: configured, else asked of the server once."""
        if self.context_window:
            return self.context_window
        if self._discovered_window:
            return self._discovered_window
        now = time.monotonic()
        if (self._window_probed_at is not None
                and now - self._window_probed_at < CONTEXT_PROBE_RETRY_S):
            return None
        self._window_probed_at = now
        discover = getattr(self.client, "discover_context_window", None)
        if not callable(discover):
            return None
        try:
            window = discover()
        except Exception as exc:          # a probe failure is "not known"
            logger.debug(f"[loop] context window probe failed: {exc}")
            window = None
        # Only a real number: a backend without the probe (or a test double)
        # must leave the budget off, not set it to whatever it returned.
        if _is_count(window):
            self._discovered_window = window
            logger.info(f"[loop] context window {window} tokens (from the server)")
        return self._discovered_window

    def _budget(self, window: int) -> int:
        """Tokens a prompt may use: the window less the reply's room."""
        reserve = getattr(self.client, "max_tokens", None)
        if not _is_count(reserve):
            reserve = DEFAULT_OUTPUT_RESERVE
        # A max_tokens near the window would leave no room at all; a quarter is
        # the most the reply is given here.
        return window - min(reserve, window // 4)

    def _fit_window(
        self,
        messages: List[Dict[str, Any]],
        history: List[Dict[str, Any]],
        sent_chars: int,
        turn: "_TurnState",
    ) -> Optional[str]:
        """
        Drop the oldest history once the prompt nears the context window.

        Returns a status line when something was dropped, else None. Like
        payload elision (LEAN-LOOP-7) the cut is made in the stored history
        and kept, so the prefix settles again after one turn.
        """
        window = self._window()
        if not window:
            return None
        budget = self._budget(window)
        estimate = self._tokens(sent_chars)
        if estimate <= budget * CONTEXT_TRIM_AT:
            return None

        # Never past the turn's own question; without one, keep the newest.
        limit = len(history) - 1
        if turn.query is not None:
            for index, message in enumerate(history):
                if message is turn.query:
                    limit = index
                    break
        target = budget * CONTEXT_TRIM_TO
        cut, dropped = 0, 0
        while cut < limit and estimate - dropped > target:
            dropped += self._tokens(_message_chars(history[cut]))
            cut += 1
        cut = min(self._valid_cut(history, cut), limit)
        if cut <= 0:
            logger.warning(
                f"[loop] prompt ~{estimate} tokens is over the {budget}-token "
                "budget, and nothing before this turn is left to drop")
            return None

        mirrored = (len(messages) == len(history) + 1
                    and all(a is b for a, b in zip(messages[1:], history)))
        kept = self._cut(history, cut)
        kept_ids = {id(message) for message in kept}
        removed = [message for message in history if id(message) not in kept_ids]
        history[:] = kept
        if mirrored:
            messages[1:] = history
        else:
            gone = {id(message) for message in removed}
            messages[:] = [m for m in messages if id(m) not in gone]
        freed = sum(self._tokens(_message_chars(m)) for m in removed)
        logger.info(
            f"[loop] prompt ~{estimate} of a {window}-token window: dropped the "
            f"{len(removed)} oldest messages (~{freed} tokens)")
        return (f"Context near its limit (~{estimate:,} of {window:,} tokens): "
                f"dropped the {len(removed)} oldest messages of this conversation.")

    def _learn_ratio(self, sent_chars: int) -> None:
        """Characters per token, from the server's count of what was sent."""
        tokens = getattr(self.client, "last_prompt_tokens", None)
        if _is_count(tokens) and sent_chars > 0:
            self._chars_per_token = min(8.0, max(1.0, sent_chars / tokens))

    def _elide_old_payloads(self, history: List[Dict[str, Any]]) -> int:
        """
        Shrink the file-sized payloads in older tool interactions, permanently.

        An agent that writes files carries their contents twice: on disk, where
        they are useful, and in `write_file`'s arguments, which are re-sent with
        every later model call. One researcher ended up with the same 25 KB
        paper in context three times — 23,660 tokens of a 97k prompt — which is
        both the cost and the reason it kept reciting the document instead of
        answering the question.

        What goes is only the oversized *values*: the call, its id, the path and
        the result line all stay, so the tool chain stays valid and the agent
        still knows what it did and where to re-read it.

        The edit is made in the stored history and never revisited. That matters
        for more than tidiness: a prefix cache is a prefix match, so an elision
        recomputed on every turn would invalidate the cache every turn. Done
        once, the prefix settles after a single slow turn and stays cached.

        Returns the number of characters removed.
        """
        keep = int(self.tool_payload_keep or 0)
        limit = int(self.tool_payload_max_chars or 0)
        if limit <= 0:
            return 0

        # Walk backwards, leaving the most recent `keep` interactions intact —
        # an agent editing a file now still needs to see what it just wrote.
        seen = 0
        removed = 0
        for message in reversed(history):
            is_tool_turn = message.get("role") == "tool" or message.get("tool_calls")
            if not is_tool_turn:
                continue
            seen += 1
            if seen <= keep:
                continue
            removed += _elide_message(message, limit)
        if removed:
            logger.debug(f"[loop] elided {removed} chars of aged tool payloads")
        return removed

    def _needs_approval(self, tool_name: str) -> bool:
        if not self.tools_approval_required:
            return False
        return tool_name not in self.auto_approve

    def run(self, query: str, session_id: str) -> Iterator[LoopEvent]:
        abandoned = self._pending.pop(session_id, None)

        history = self._history.setdefault(session_id, [])
        # A new user message abandons any mid-batch approval. OpenAI-compatible
        # APIs require every assistant tool_call_id to have a tool response
        # before the next non-tool message — close the batch first.
        if abandoned is not None:
            _fill_missing_tool_responses(
                history,
                abandoned.tool_calls,
                reason=(
                    "User sent a new message before tool approval completed; "
                    "this tool was not executed."
                ),
            )
        else:
            _close_open_tool_calls(
                history,
                reason=("Incomplete tool batch left from a previous turn (it may "
                        "still be running; its result will not be added here)."),
            )
        generation = self._begin_turn(session_id)
        _drop_orphan_tool_messages(history)

        query_msg = {"role": "user", "content": query}
        history.append(query_msg)
        history[:] = self._trim(history)

        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": self.system_prompt()}
        ]
        messages.extend(history)

        turn = _TurnState(session_id=session_id, generation=generation,
                          query=query_msg)
        yield from self._drive(
            session_id, messages, history, self.max_tool_iterations, turn
        )

    def resume(self, session_id: str, approved: bool) -> Iterator[LoopEvent]:
        pending = self._pending.pop(session_id, None)
        if pending is None:
            yield LoopEvent(
                kind="error",
                text="No pending tool approval for this session.",
            )
            return

        history = self._history.setdefault(session_id, [])
        messages = pending.messages
        tool_calls = pending.tool_calls
        i = pending.index
        rounds_left = pending.rounds_left
        turn = _TurnState(
            consecutive_failures=pending.consecutive_failures,
            no_tool_continues=pending.no_tool_continues,
            tools_used_this_turn=pending.tools_used_this_turn,
            session_id=session_id,
            generation=pending.generation,
            query=pending.query,
        )
        if self._stale(turn):
            yield self._superseded_event(turn)
            return

        stop_batch = False
        if i < len(tool_calls):
            failed = yield from self._execute_one(
                messages, history, tool_calls[i], approved, turn
            )
            if turn.superseded:
                yield self._superseded_event(turn)
                return
            if failed and turn.consecutive_failures >= self.max_step_retries:
                stop_batch = True
            i += 1

        while i < len(tool_calls) and not stop_batch:
            call = tool_calls[i]
            name = (call.get("function") or {}).get("name") or ""
            if self._needs_approval(name) and _unreadable_chars(call) is None:
                self._pending[session_id] = PendingApproval(
                    session_id=session_id,
                    messages=messages,
                    tool_calls=tool_calls,
                    index=i,
                    rounds_left=rounds_left,
                    consecutive_failures=turn.consecutive_failures,
                    no_tool_continues=turn.no_tool_continues,
                    tools_used_this_turn=turn.tools_used_this_turn,
                    generation=turn.generation,
                    query=turn.query,
                )
                yield from self._approval_event(call)
                return
            failed = yield from self._execute_one(
                messages, history, call, approved=True, turn=turn
            )
            if turn.superseded:
                yield self._superseded_event(turn)
                return
            if failed and turn.consecutive_failures >= self.max_step_retries:
                stop_batch = True
                break
            i += 1

        if stop_batch:
            # Must answer every tool_call_id before the next chat/user message.
            _fill_missing_tool_responses(
                messages,
                tool_calls,
                history=history,
                reason=(
                    f"Skipped after {turn.consecutive_failures} consecutive "
                    "tool failures; ask the user or change approach."
                ),
            )
            self._inject_system(
                messages,
                history,
                _FORCE_ASK_NUDGE % {"n": turn.consecutive_failures},
            )

        yield from self._drive(session_id, messages, history, rounds_left, turn)

    @staticmethod
    def _silent_finish(turn: "_TurnState") -> str:
        """
        What to say when the model finishes without saying anything.

        "(done)" was indistinguishable from a crash, from an empty reply and
        from work that silently failed. Naming the tools it ran at least tells
        the user where to look, and says plainly that the agent reported
        nothing itself.
        """
        if not turn.tools_called:
            return (
                "Finished without producing an answer, and without running any "
                "tools. Ask again, more specifically, or check the agent log."
            )
        ran = []
        for name in turn.tools_called:          # ordered, de-duplicated
            if name not in ran:
                ran.append(name)
        return (
            "Finished, but gave no final answer of its own. Tools it ran this "
            f"turn: {', '.join(ran)}. Ask what the result was, or check the "
            "workspace and the agent log."
        )

    def _inject_system(
        self,
        messages: List[Dict[str, Any]],
        history: List[Dict[str, Any]],
        text: str,
    ) -> None:
        # Never insert a user/system turn while assistant tool_calls are open.
        _close_open_tool_calls(
            messages,
            history=history,
            reason="Closed before runtime nudge.",
        )
        # Use role=user so OpenAI-compatible APIs always accept the nudge
        # (some providers restrict multiple system messages).
        msg = {
            "role": "user",
            "content": text,
        }
        messages.append(msg)
        history.append(msg)

    def _drive(
        self,
        session_id: str,
        messages: List[Dict[str, Any]],
        history: List[Dict[str, Any]],
        rounds_left: int,
        turn: _TurnState,
    ) -> Iterator[LoopEvent]:
        while rounds_left > 0:
            rounds_left -= 1
            if self._stale(turn):
                yield self._superseded_event(turn)
                return

            if rounds_left <= 1:
                self._inject_system(messages, history, _BUDGET_NUDGE)

            # Safety net: every past tool call's arguments are valid JSON, or
            # the server refuses the whole request (see UNREADABLE_ARGS).
            for past in messages:
                if past.get("tool_calls"):
                    _repair_tool_calls(past["tool_calls"])

            # Safety net: a tool message must answer the assistant message
            # before it; one that does not fails every request from then on.
            _drop_orphan_tool_messages(messages, history)

            # Safety net: OpenAI-compatible APIs reject incomplete tool batches.
            _close_open_tool_calls(
                messages,
                history=history,
                reason="Closed incomplete tool batch before model call.",
            )

            # `messages` holds the same dicts as `history`, so this reaches both.
            self._elide_old_payloads(history)

            schemas = self.tools.schemas()
            tool_chars = len(json.dumps(schemas)) if schemas else 0
            sent_chars = sum(_message_chars(m) for m in messages) + tool_chars
            trimmed = self._fit_window(messages, history, sent_chars, turn)
            if trimmed:
                yield LoopEvent(kind="status", text=trimmed)
                sent_chars = sum(_message_chars(m) for m in messages) + tool_chars

            # Progress for whoever is watching (the board's Jobs window): the
            # model call is often the longest part of a step.
            turn.model_calls += 1
            yield LoopEvent(kind="status",
                            text=f"Waiting for the model (call {turn.model_calls})")
            try:
                message = self.client.chat(messages, tools=schemas)
            except MalformedToolCall as exc:
                # Nothing ran and nothing was added to the conversation, so the
                # turn is recoverable: say what happened and ask for the same
                # work in smaller calls. Unlike retry_malformed_tool_calls,
                # which resends the same prompt and usually gets the same
                # oversized call back, this changes what the model is asked.
                if turn.malformed_recoveries >= MAX_MALFORMED_RECOVERIES or rounds_left <= 0:
                    yield LoopEvent(kind="error", text=f"LLM error: {exc}")
                    return
                turn.malformed_recoveries += 1
                yield LoopEvent(
                    kind="status",
                    text="The last tool call was too large and arrived corrupted; "
                         "asking the model to redo it in smaller pieces "
                         f"({turn.malformed_recoveries}/{MAX_MALFORMED_RECOVERIES}).",
                )
                self._inject_system(messages, history, _malformed_nudge(exc.chars))
                continue
            except LLMError as exc:
                yield LoopEvent(kind="error", text=f"LLM error: {exc}")
                return

            self._learn_ratio(sent_chars)

            if self._stale(turn):
                # Answered after a newer message took over: dropped, unread.
                yield self._superseded_event(turn)
                return

            tool_calls = message.get("tool_calls") or []
            _repair_tool_calls(tool_calls)
            content = _content_to_text(message.get("content"))
            think_text, without_think = _extract_think_blocks(content)
            think_text = _join_thinking(_reasoning_field(message), think_text)
            visible, decision, phase = _parse_control_tags(without_think)

            # The model's reasoning is shown (a "thinking" event) but never
            # kept: the history holds what it said, not how it got there.
            # Re-sending old reasoning costs tokens on every later call, and
            # reasoning models are trained to see their answers without it.
            assistant_msg: Dict[str, Any] = {
                "role": "assistant",
                "content": without_think,
            }
            if tool_calls:
                assistant_msg["tool_calls"] = tool_calls
            messages.append(assistant_msg)
            history.append(assistant_msg)

            if think_text:
                yield LoopEvent(kind="thinking", text=think_text)

            # What it says alongside tool calls (a plan, a reason) is status.
            if tool_calls and visible:
                yield LoopEvent(
                    kind="status",
                    text=_compose_thinking("", visible, phase),
                )

            # ── No tools this round: task is completed or model is asking/answering user ────
            if not tool_calls:

                # Continue if model requested continue or produced an initial plan without tools/decisions
                should_continue = (
                    decision == "continue"
                    or (
                        decision not in ("done", "ask")
                        and phase not in ("done", "ask")
                        and "plan" in visible.lower()
                        and not turn.tools_used_this_turn
                        and turn.no_tool_continues == 0
                    )
                )

                if should_continue:
                    if visible:
                        yield LoopEvent(kind="status",
                                        text=_compose_thinking("", visible, phase))
                    turn.no_tool_continues += 1
                    if turn.no_tool_continues < self.max_no_tool_continues:
                        self._inject_system(messages, history, _CONTINUE_NUDGE)
                        continue

                # A turn that ends with only "[[decision:done]]" leaves the
                # user with nothing — the work happened, and the report of it
                # did not. Ask once for the answer before giving up on one.
                # Reasoning alone is not an answer: it is not shown as one.
                if (
                    not visible
                    and decision != "ask"
                    and phase != "ask"
                    and not turn.asked_for_an_answer
                ):
                    turn.asked_for_an_answer = True
                    self._inject_system(messages, history, _ANSWER_NUDGE)
                    continue

                history[:] = self._trim(history)
                final = visible or (
                    "I need your help to proceed."
                    if decision == "ask" or phase == "ask"
                    else self._silent_finish(turn)
                )
                yield LoopEvent(kind="final", text=final)
                return

            # ── Tools requested ───────────────────────────────────────
            turn.no_tool_continues = 0
            turn.tools_used_this_turn = True
            names = [
                (c.get("function") or {}).get("name", "?") for c in tool_calls
            ]
            turn.tools_called.extend(names)
            yield LoopEvent(
                kind="status", text=f"Calling tools: {', '.join(names)}"
            )

            i = 0
            stop_batch = False
            while i < len(tool_calls):
                call = tool_calls[i]
                name = (call.get("function") or {}).get("name") or ""
                if self._needs_approval(name) and _unreadable_chars(call) is None:
                    self._pending[session_id] = PendingApproval(
                        session_id=session_id,
                        messages=messages,
                        tool_calls=tool_calls,
                        index=i,
                        rounds_left=rounds_left,
                        consecutive_failures=turn.consecutive_failures,
                        no_tool_continues=turn.no_tool_continues,
                        tools_used_this_turn=turn.tools_used_this_turn,
                        generation=turn.generation,
                        query=turn.query,
                    )
                    yield from self._approval_event(call)
                    return

                failed = yield from self._execute_one(
                    messages, history, call, approved=True, turn=turn
                )
                if turn.superseded:
                    yield self._superseded_event(turn)
                    return
                if failed and turn.consecutive_failures >= self.max_step_retries:
                    stop_batch = True
                    break
                i += 1

            if turn.malformed_recoveries > MAX_MALFORMED_RECOVERIES:
                _fill_missing_tool_responses(
                    messages, tool_calls, history=history,
                    reason="Skipped: too many unreadable tool calls this turn.")
                yield LoopEvent(
                    kind="error",
                    text=("LLM error: the model's tool calls kept arriving unreadable "
                          f"({turn.malformed_recoveries} this turn) — its arguments were "
                          "not valid JSON, usually because the call was too long. Ask "
                          "for the work in smaller pieces, or use a less heavily "
                          "quantized model."),
                )
                return

            if stop_batch:
                # Answer remaining tool_call_ids so the next model call is valid.
                _fill_missing_tool_responses(
                    messages,
                    tool_calls,
                    history=history,
                    reason=(
                        f"Skipped after {turn.consecutive_failures} consecutive "
                        "tool failures; ask the user or change approach."
                    ),
                )
                self._inject_system(
                    messages,
                    history,
                    _FORCE_ASK_NUDGE % {"n": turn.consecutive_failures},
                )
            # next model round (reflect / next step)

        history[:] = self._trim(history)
        yield LoopEvent(
            kind="final",
            text=(
                f"Stopped after {self.max_tool_iterations} iterations without "
                "[[decision:done]] / [[decision:ask]]. Please continue with a "
                "follow-up or clarify the goal."
            ),
        )

    def _approval_event(self, call: Dict[str, Any]) -> Iterator[LoopEvent]:
        fn = call.get("function") or {}
        name = fn.get("name") or "unknown"
        raw_args = fn.get("arguments") or "{}"
        try:
            parsed = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
        except Exception:
            parsed = {}
        if not isinstance(parsed, dict):
            parsed = {"value": parsed}
        call_id = call.get("id") or str(uuid.uuid4())
        yield LoopEvent(
            kind="tool_approval",
            tool_call_id=call_id,
            tool_name=name,
            tool_args=parsed,
            text=f"Approve tool `{name}`?",
        )

    def _execute_one(
        self,
        messages: List[Dict[str, Any]],
        history: List[Dict[str, Any]],
        call: Dict[str, Any],
        approved: bool,
        turn: _TurnState,
    ):
        """
        Execute one tool call. Yields status LoopEvents.
        Generator return value: True if the tool result looks like a failure.
        """
        fn = call.get("function") or {}
        name = fn.get("name") or ""
        raw_args = fn.get("arguments") or "{}"
        try:
            parsed = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
        except Exception:
            parsed = {}
        if not isinstance(parsed, dict):
            parsed = {"value": parsed}
        call_id = call.get("id") or str(uuid.uuid4())

        # Ensure the assistant tool_calls entry uses this same id.
        if not call.get("id"):
            call["id"] = call_id

        unreadable = _unreadable_chars(call)
        if unreadable is not None:
            # Nothing runs and nobody is asked to approve an empty call; the
            # model is told, and redoes it (bounded by MAX_MALFORMED_RECOVERIES).
            turn.malformed_recoveries += 1
            yield LoopEvent(
                kind="status",
                text=(f"The model's {name or 'tool'} call arrived unreadable "
                      f"({unreadable:,} characters of broken JSON); asking it to "
                      f"redo it in smaller pieces ({turn.malformed_recoveries}/"
                      f"{MAX_MALFORMED_RECOVERIES})."),
            )
            result_msg = {"role": "tool", "tool_call_id": call_id,
                          "content": _malformed_nudge(unreadable or None)}
            messages.append(result_msg)
            history.append(result_msg)
            return False

        if approved:
            preview = _call_preview(parsed)
            yield LoopEvent(kind="status",
                            text=f"Running tool: {name}" + (f" — {preview}" if preview else ""))
            output = self.tools.invoke(name, parsed)
        else:
            output = (
                f"User rejected the tool call for `{name}`. "
                "The tool was not executed. Do not retry unless the user asks."
            )
            yield LoopEvent(kind="status", text=f"Denied tool: {name}")

        if self._stale(turn):
            turn.superseded = True
            turn.late_tool = name
            turn.late_output = output
            return False

        failed = _tool_result_failed(output) if approved else False
        if failed:
            turn.consecutive_failures += 1
            err_msg = ""
            if "timed out" in output.lower():
                err_msg = "Command timed out"
            elif output.strip():
                first = output.strip().splitlines()[0]
                if len(first) < 100 and any(w in first.lower() for w in ("error", "failed", "denied", "not found")):
                    err_msg = first
            detail = f" — {err_msg}" if err_msg else ""
            yield LoopEvent(
                kind="status",
                text=(
                    f"Step failed ({turn.consecutive_failures}/"
                    f"{self.max_step_retries}): {name}{detail}"
                ),
            )
        elif approved:
            turn.consecutive_failures = 0

        if len(output) > 12000:
            output = output[:12000] + "\n...[truncated]"
        result_msg = {
            "role": "tool",
            "tool_call_id": call_id,
            "content": output,
        }
        messages.append(result_msg)
        history.append(result_msg)
        return failed


def _tool_call_id(call: Dict[str, Any]) -> str:
    cid = call.get("id")
    if cid:
        return str(cid)
    cid = str(uuid.uuid4())
    call["id"] = cid
    return cid


def _answered_tool_ids(messages: List[Dict[str, Any]]) -> set:
    return {
        m.get("tool_call_id")
        for m in messages
        if m.get("role") == "tool" and m.get("tool_call_id")
    }


def _fill_missing_tool_responses(
    messages: List[Dict[str, Any]],
    tool_calls: List[Dict[str, Any]],
    *,
    history: Optional[List[Dict[str, Any]]] = None,
    reason: str,
) -> None:
    """Append synthetic tool messages for any tool_call_id not yet answered."""
    answered = _answered_tool_ids(messages)
    if history is not None:
        answered |= _answered_tool_ids(history)
    for call in tool_calls:
        call_id = _tool_call_id(call)
        if call_id in answered:
            continue
        name = (call.get("function") or {}).get("name") or "unknown"
        msg = {
            "role": "tool",
            "tool_call_id": call_id,
            "content": f"Error: tool `{name}` was not executed. {reason}",
        }
        messages.append(msg)
        if history is not None and history is not messages:
            history.append(msg)
        answered.add(call_id)


def _close_open_tool_calls(
    messages: List[Dict[str, Any]],
    *,
    history: Optional[List[Dict[str, Any]]] = None,
    reason: str,
) -> None:
    """
    Ensure every assistant message with tool_calls is followed by a tool
    response for each tool_call_id before any later non-tool message.
    """
    i = 0
    while i < len(messages):
        msg = messages[i]
        if msg.get("role") != "assistant":
            i += 1
            continue
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            i += 1
            continue

        needed: List[Tuple[str, str]] = []
        for call in tool_calls:
            if not isinstance(call, dict):
                continue
            cid = _tool_call_id(call)
            name = (call.get("function") or {}).get("name") or "unknown"
            needed.append((cid, name))

        j = i + 1
        answered: set = set()
        while j < len(messages) and messages[j].get("role") == "tool":
            tid = messages[j].get("tool_call_id")
            if tid:
                answered.add(tid)
            j += 1

        inserts = [
            {
                "role": "tool",
                "tool_call_id": cid,
                "content": f"Error: tool `{name}` was not executed. {reason}",
            }
            for cid, name in needed
            if cid not in answered
        ]
        if inserts:
            messages[j:j] = inserts
            if history is not None and history is not messages:
                # Mirror inserts into history if this assistant msg is shared.
                _mirror_tool_inserts(history, msg, inserts)
            j += len(inserts)
        i = j


def _mirror_tool_inserts(
    history: List[Dict[str, Any]],
    assistant_msg: Dict[str, Any],
    inserts: List[Dict[str, Any]],
) -> None:
    """Insert the same synthetic tool msgs after assistant_msg in history."""
    try:
        idx = history.index(assistant_msg)
    except ValueError:
        # History may hold a copy; fall back to full sanitize on history alone.
        _close_open_tool_calls(history, reason=inserts[0]["content"] if inserts else "")
        return
    j = idx + 1
    answered = set()
    while j < len(history) and history[j].get("role") == "tool":
        tid = history[j].get("tool_call_id")
        if tid:
            answered.add(tid)
        j += 1
    extra = [m for m in inserts if m.get("tool_call_id") not in answered]
    if extra:
        history[j:j] = extra


ELIDED_HEAD = 160


def _message_chars(message: Dict[str, Any]) -> int:
    """
    How much of the wire this message occupies.

    Tool-call arguments count: a write_file call carries the whole file body in
    its arguments, and leaving that out of the measurement would understate the
    history by exactly the thing that makes it big.
    """
    total = len(str(message.get("content") or ""))
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        total += len(str(function.get("name") or ""))
        total += len(str(function.get("arguments") or ""))
    return total


def _is_count(value: Any) -> bool:
    """A positive int, and not a bool."""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _elide_mark(dropped: int) -> str:
    """Deterministic, so re-sending the same history is byte-identical."""
    return f"[{dropped} chars elided — read the file or re-run the tool if needed]"


def _elide_message(message: Dict[str, Any], limit: int) -> int:
    """Shrink oversized strings in one tool message. Returns chars removed."""
    removed = 0
    if message.get("role") == "tool":
        content = message.get("content")
        if isinstance(content, str) and len(content) > limit:
            head = content[:ELIDED_HEAD]
            message["content"] = f"{head}\n{_elide_mark(len(content) - len(head))}"
            removed += len(content) - len(message["content"])
        return removed

    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        arguments = function.get("arguments")
        if not isinstance(arguments, str) or len(arguments) <= limit:
            continue
        before = len(arguments)
        function["arguments"] = _elide_arguments(arguments, limit)
        removed += before - len(function["arguments"])
    return removed


def _elide_arguments(arguments: str, limit: int) -> str:
    """
    Replace the big values in a tool call's JSON arguments.

    Short fields survive — `path` is what lets the agent find the file again —
    so only values over the limit are dropped.
    """
    try:
        parsed = json.loads(arguments)
    except (json.JSONDecodeError, TypeError):
        # Not JSON after all: keep a head and mark the rest.
        head = arguments[:ELIDED_HEAD]
        return f"{head}{_elide_mark(len(arguments) - len(head))}"
    if not isinstance(parsed, dict):
        head = arguments[:ELIDED_HEAD]
        return f"{head}{_elide_mark(len(arguments) - len(head))}"

    for key, value in parsed.items():
        if isinstance(value, str) and len(value) > limit:
            parsed[key] = _elide_mark(len(value))
    # sort_keys=False keeps the author's order, which keeps the bytes stable.
    return json.dumps(parsed, sort_keys=False, ensure_ascii=False)


def _orphan_tool_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Tool messages that do not answer an open call of the assistant before them."""
    orphans: List[Dict[str, Any]] = []
    open_ids: set = set()
    for msg in messages:
        if msg.get("role") == "tool":
            tid = msg.get("tool_call_id")
            if tid and tid in open_ids:
                open_ids.discard(tid)
            else:
                orphans.append(msg)
            continue
        open_ids = {
            call.get("id") for call in (msg.get("tool_calls") or [])
            if isinstance(call, dict) and call.get("id")
        } if msg.get("role") == "assistant" else set()
    return orphans


def _drop_orphan_tool_messages(messages: List[Dict[str, Any]],
                               *others: List[Dict[str, Any]]) -> int:
    """Remove orphan tool messages (found in `messages`) from every list given."""
    orphans = _orphan_tool_messages(messages)
    if not orphans:
        return 0
    bad = {id(m) for m in orphans}
    for target in (messages, *others):
        target[:] = [m for m in target if id(m) not in bad]
    logger.warning(f"[loop] dropped {len(orphans)} tool message(s) that answered no "
                   "preceding tool call")
    return len(orphans)


def _tool_chain_valid(messages: List[Dict[str, Any]]) -> bool:
    """True if messages form a valid OpenAI-style tool-call chain."""
    if messages and messages[0].get("role") == "tool":
        return False
    open_ids: set = set()
    for msg in messages:
        role = msg.get("role")
        if role == "assistant":
            if open_ids:
                return False
            tool_calls = msg.get("tool_calls") or []
            open_ids = set()
            for call in tool_calls:
                if isinstance(call, dict) and call.get("id"):
                    open_ids.add(call["id"])
        elif role == "tool":
            tid = msg.get("tool_call_id")
            if not tid or tid not in open_ids:
                return False
            open_ids.discard(tid)
        else:
            if open_ids:
                return False
    return not open_ids


def _extract_think_blocks(content: str) -> Tuple[str, str]:
    """Return (think_text, content_with_think_blocks_removed)."""
    if not content:
        return "", ""
    thinks: List[str] = []
    for pattern in (_THINK_RE, _THINK_ALT_RE, _THOUGHT_RE):
        thinks.extend(m.strip() for m in pattern.findall(content) if m and m.strip())
        content = pattern.sub("", content)
    # "reasoning…</think>answer": the template opened the block, not the model.
    match = _THINK_CLOSE_ONLY_RE.match(content)
    if match:
        if match.group(1).strip():
            thinks.insert(0, match.group(1).strip())
        content = content[match.end():]
    think_text = "\n\n".join(thinks).strip()
    rest = re.sub(r"\n{3,}", "\n\n", content).strip()
    return think_text, rest


def _reasoning_field(message: Dict[str, Any]) -> str:
    """
    Reasoning a server returns beside the answer: vLLM and other
    OpenAI-compatible servers with a reasoning parser ("reasoning_content",
    or "reasoning" in newer ones).
    """
    for key in ("reasoning_content", "reasoning"):
        value = message.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _join_thinking(*parts: str) -> str:
    seen: List[str] = []
    for part in parts:
        if part and part not in seen:
            seen.append(part)
    return "\n\n".join(seen)


def _compose_thinking(
    think_text: str,
    visible: str,
    phase: Optional[str],
) -> str:
    """Build a user-visible thinking/status string (no control tags)."""
    parts: List[str] = []
    if think_text:
        parts.append(think_text)
    if visible:
        # Skip if visible is already fully covered by think_text
        if not think_text or visible not in think_text:
            parts.append(visible)
    body = "\n\n".join(p for p in parts if p).strip()
    if not body:
        return ""
    label = _PHASE_LABELS.get(phase or "", "")
    if label:
        return f"[{label}] {body}"
    return body


def _parse_control_tags(content: str) -> Tuple[str, Optional[str], Optional[str]]:
    """Return (visible_text, decision, phase)."""
    if not content:
        return "", None, None
    decision = None
    phase = None
    m = _DECISION_RE.search(content)
    if m:
        decision = m.group(1).lower()
    m = _PHASE_RE.search(content)
    if m:
        phase = m.group(1).lower()
    visible = _DECISION_RE.sub("", content)
    visible = _PHASE_RE.sub("", visible)
    visible = re.sub(r"\n{3,}", "\n\n", visible).strip()
    return visible, decision, phase


def _tool_result_failed(output: str) -> bool:
    if not output:
        return True
    lower = output.strip().lower()
    if lower.startswith("error"):
        return True
    if '"success": false' in lower or "'success': false" in lower:
        return True
    if "traceback (most recent call last)" in lower:
        return True
    if "command not found" in lower:
        return True
    if "command timed out" in lower or "timed out" in lower:
        return True
    if "permission denied" in lower and "error" in lower:
        return True
    return False


def _content_to_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") in (
                None,
                "text",
                "output_text",
            ):
                t = block.get("text")
                if isinstance(t, str):
                    parts.append(t)
        return "\n".join(parts).strip()
    return str(content)
