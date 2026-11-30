"""
Two turns on one conversation (LEAN-LOOP-13/14).

A turn can sit in a long tool call — an ssh upscale ran for two hours — while
the person sends another message. Both ran on the same history: when the old
tool finished, its result landed after the new turn's messages, a `tool`
message answering nothing, and every later request failed with OpenAI's 400
"messages with role 'tool' must be a response to a preceeding message with
'tool_calls'".
"""

import threading
from pathlib import Path

from declarative_agent_sdk.agents.lean.runtime.loop import (
    LeanLoop,
    _drop_orphan_tool_messages,
    _tool_chain_valid,
)
from declarative_agent_sdk.agents.lean.runtime.skills import SkillRegistry
from declarative_agent_sdk.agents.lean.runtime.tools import LeanToolRegistry


def call(call_id, name, args="{}"):
    return {"role": "assistant", "content": "",
            "tool_calls": [{"id": call_id, "type": "function",
                            "function": {"name": name, "arguments": args}}]}


def say(text):
    return {"role": "assistant", "content": f"{text}\n[[decision:done]]"}


class Model:
    """Answers by what the conversation's last user message asked; records validity."""

    def __init__(self):
        self.lock = threading.Lock()
        self.requests = []

    def chat(self, messages, tools=None):
        with self.lock:
            self.requests.append(_tool_chain_valid(messages[1:]))
        last_user = next(m["content"] for m in reversed(messages) if m["role"] == "user")
        answered = messages[-1]["role"] == "tool"
        if "long job" in last_user:
            return say("The job finished.") if answered else call("call_long", "long_job")
        return say(f"Answer to: {last_user}")


def make_loop(tmp_path: Path, model, release: threading.Event, started: threading.Event):
    (tmp_path / "skills").mkdir(exist_ok=True)
    skills = SkillRegistry(root=str(tmp_path / "skills"))
    tools = LeanToolRegistry(skills, workspace=str(tmp_path / "ws"))

    def long_job() -> str:
        """Run something slow."""
        started.set()
        release.wait(10)
        return "frames: 7200/7200, wrote aurora_x2.mp4"

    tools.add_callable(long_job)
    return LeanLoop(client=model, tools=tools, skills=skills, tools_approval_required=False)


class TestOverlappingTurns:
    def test_a_superseded_turn_leaves_the_conversation_alone(self, tmp_path):
        model, release, started = Model(), threading.Event(), threading.Event()
        loop = make_loop(tmp_path, model, release, started)
        first = []
        runner = threading.Thread(
            target=lambda: first.extend(loop.run("start the long job", "s")))
        runner.start()
        assert started.wait(5)

        # While the tool runs, the person asks something else.
        second = list(loop.run("why two processes?", "s"))
        assert second[-1].kind == "final" and "why two processes?" in second[-1].text

        release.set()                       # the old tool finishes now
        runner.join(5)
        final = first[-1]
        assert final.kind == "final" and "newer message arrived" in final.text
        assert "frames: 7200/7200" in final.text     # its output is not lost

        history = loop._history["s"]
        assert _tool_chain_valid(history)
        assert not any("7200" in str(m.get("content")) for m in history)

        # And the conversation keeps working.
        third = list(loop.run("is it done?", "s"))
        assert third[-1].kind == "final" and "is it done?" in third[-1].text
        assert all(model.requests)

    def test_a_reset_also_supersedes_a_running_turn(self, tmp_path):
        model, release, started = Model(), threading.Event(), threading.Event()
        loop = make_loop(tmp_path, model, release, started)
        first = []
        runner = threading.Thread(
            target=lambda: first.extend(loop.run("start the long job", "s")))
        runner.start()
        assert started.wait(5)
        loop.reset("s")
        release.set()
        runner.join(5)
        assert "newer message arrived" in first[-1].text
        assert loop._history.get("s", []) == []

    def test_an_unhurried_turn_is_unchanged(self, tmp_path):
        model, release, started = Model(), threading.Event(), threading.Event()
        release.set()
        loop = make_loop(tmp_path, model, release, started)
        events = list(loop.run("start the long job", "s"))
        assert events[-1].text == "The job finished."


class TestOrphanRepair:
    def test_an_orphan_tool_message_is_dropped_before_the_model_sees_it(self, tmp_path):
        """A session already broken this way (as master's was) heals on its next turn."""
        model, release, started = Model(), threading.Event(), threading.Event()
        loop = make_loop(tmp_path, model, release, started)
        loop._history["s"] = [
            {"role": "user", "content": "check progress"},
            {"role": "assistant", "content": "1269 frames so far."},
            {"role": "tool", "tool_call_id": "call_long", "content": "Command timed out"},
        ]
        events = list(loop.run("is it done?", "s"))
        assert events[-1].kind == "final" and "is it done?" in events[-1].text
        assert model.requests == [True]
        assert not any(m["role"] == "tool" for m in loop._history["s"])

    def test_duplicates_and_strays_go_and_answers_stay(self):
        good = {"role": "tool", "tool_call_id": "a", "content": "ok"}
        dup = {"role": "tool", "tool_call_id": "a", "content": "again"}
        stray = {"role": "tool", "tool_call_id": "zzz", "content": "?"}
        messages = [{"role": "user", "content": "go"}, call("a", "x"), good, dup, stray,
                    say("done")]
        mirror = list(messages)
        assert _drop_orphan_tool_messages(messages, mirror) == 2
        assert good in messages and dup not in mirror and stray not in mirror
        assert _tool_chain_valid(messages)

    def test_trim_keeps_less_rather_than_everything(self, tmp_path):
        model, release, started = Model(), threading.Event(), threading.Event()
        loop = make_loop(tmp_path, model, release, started)
        loop.history_limit = 4
        broken = [{"role": "user", "content": "a"},
                  {"role": "tool", "tool_call_id": "nope", "content": "x"},
                  say("b"), {"role": "user", "content": "c"}, say("d"),
                  {"role": "user", "content": "e"}]
        trimmed = loop._trim(broken)
        assert _tool_chain_valid(trimmed) and trimmed[-1]["content"] == "e"
