"""Unit tests for the lean deliberative runtime (no network)."""

import json
import pytest
from pathlib import Path
from unittest.mock import MagicMock, patch

from declarative_agent_sdk.agents.lean.runtime.loop import (
    LeanLoop,
    _close_open_tool_calls,
    _fill_missing_tool_responses,
    _parse_control_tags,
    _tool_chain_valid,
    _tool_result_failed,
)
from declarative_agent_sdk.agents.lean.runtime.skills import SkillRegistry, parse_frontmatter
from declarative_agent_sdk.agents.lean.runtime.tools import LeanToolRegistry
from declarative_agent_sdk.core.agent_factory import resolve_agent_framework, AgentFactory


class TestParseFrontmatter:
    def test_basic(self):
        text = "---\nname: led\ndescription: Control LED\n---\n\n# Body\nHello"
        meta, body = parse_frontmatter(text)
        assert meta["name"] == "led"
        assert meta["description"] == "Control LED"
        assert "Hello" in body


class TestControlTags:
    def test_decision_done(self):
        visible, decision, phase = _parse_control_tags(
            "All set.\n[[decision:done]]\n[[phase:done]]"
        )
        assert decision == "done"
        assert phase == "done"
        assert "[[" not in visible
        assert "All set" in visible

    def test_tool_failure_detect(self):
        assert _tool_result_failed("Error: boom")
        assert _tool_result_failed('{"success": false, "stderr": "x"}')
        assert not _tool_result_failed('{"success": true, "stdout": "ok"}')


class TestSkillRegistry:
    def test_discover(self, tmp_path: Path):
        skill_dir = tmp_path / "disk-space"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\nname: disk-space\ndescription: Check disk free space.\n---\n\n# Disk\nUse df -h.\n",
            encoding="utf-8",
        )
        reg = SkillRegistry(root=str(tmp_path))
        assert "disk-space" in reg.skills
        assert "disk free" in reg.catalog().lower() or "disk" in reg.catalog().lower()
        body = reg.render("disk-space")
        assert "df -h" in body


class TestLeanToolRegistry:
    def test_skill_tool(self, tmp_path: Path):
        skill_dir = tmp_path / "demo"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\nname: demo\ndescription: Demo skill.\n---\n\nDo the thing.\n",
            encoding="utf-8",
        )
        skills = SkillRegistry(root=str(tmp_path))
        tools = LeanToolRegistry(skills, workspace=str(tmp_path / "ws"))
        out = tools.invoke("Skill", {"name": "demo"})
        assert "Do the thing" in out
        assert "Skill" in tools.names()


class TestLeanLoop:
    def _loop(self, tmp_path: Path, client, approval: bool = True, **kwargs) -> LeanLoop:
        skills = SkillRegistry(root=str(tmp_path / "skills"))
        (tmp_path / "skills").mkdir(exist_ok=True)
        tools = LeanToolRegistry(skills, workspace=str(tmp_path / "ws"))

        def add(x: int, y: int) -> int:
            """Add two integers."""
            return x + y

        tools.add_callable(add)
        return LeanLoop(
            client=client,
            tools=tools,
            skills=skills,
            tools_approval_required=approval,
            max_tool_iterations=kwargs.get("max_tool_iterations", 8),
            max_step_retries=kwargs.get("max_step_retries", 3),
            max_no_tool_continues=kwargs.get("max_no_tool_continues", 4),
        )

    def test_explicit_done_exits(self, tmp_path: Path):
        client = MagicMock()
        client.chat.return_value = {
            "role": "assistant",
            "content": "Hello there.\n[[decision:done]]",
        }
        loop = self._loop(tmp_path, client, approval=False)
        events = list(loop.run("hi", "s1"))
        assert any(e.kind == "final" and "Hello" in e.text for e in events)
        assert client.chat.call_count == 1

    def test_no_tool_without_decision_continues_then_done(self, tmp_path: Path):
        client = MagicMock()
        client.chat.side_effect = [
            {"role": "assistant", "content": "I will plan to greet you."},
            {
                "role": "assistant",
                "content": "Hello after reflecting.\n[[decision:done]]",
            },
        ]
        loop = self._loop(tmp_path, client, approval=False)
        events = list(loop.run("hi", "s1"))
        assert client.chat.call_count == 2
        assert any(e.kind == "status" and "plan" in e.text.lower() for e in events)
        assert any(e.kind == "final" and "Hello after" in e.text for e in events)

    def test_think_blocks_are_thinking_and_phase_is_status(self, tmp_path: Path):
        """THINK-1: reasoning is its own event; the plan is status."""
        client = MagicMock()
        client.chat.side_effect = [
            {
                "role": "assistant",
                "content": (
                    "<think>Need disk free space first.</think>\n"
                    "[[phase:plan]] Check df then summarize.\n"
                    "[[decision:continue]]"
                ),
            },
            {
                "role": "assistant",
                "content": (
                    "<think>Have enough info.</think>\n"
                    "Root is 22% used.\n[[decision:done]]"
                ),
            },
        ]
        loop = self._loop(tmp_path, client, approval=False)
        events = list(loop.run("disk?", "think1"))
        thinking = [e.text for e in events if e.kind == "thinking"]
        status_texts = [e.text for e in events if e.kind == "status"]
        assert thinking == ["Need disk free space first.", "Have enough info."]
        assert not any("Need disk free space" in t for t in status_texts)
        assert any(t.startswith("[Planning]") and "Check df" in t for t in status_texts)
        finals = [e for e in events if e.kind == "final"]
        assert finals and "Root is 22%" in finals[0].text
        assert "<think>" not in finals[0].text

    def _sent_history(self, client) -> str:
        """Everything the model was sent, on every call, as one string."""
        return json.dumps([call.args[0] for call in client.chat.call_args_list])

    def test_thinking_is_never_sent_back_to_the_model(self, tmp_path: Path):
        """THINK-1: neither tagged nor separate reasoning stays in the history."""
        client = MagicMock()
        client.chat.side_effect = [
            {"role": "assistant", "content": "<think>SECRET-A</think>Plan: look.\n[[decision:continue]]"},
            {"role": "assistant", "content": "Done: 42.\n[[decision:done]]",
             "reasoning_content": "SECRET-B"},
            {"role": "assistant", "content": "Again 42.\n[[decision:done]]"},
        ]
        loop = self._loop(tmp_path, client, approval=False)
        events = list(loop.run("q1", "nothink")) + list(loop.run("q2", "nothink"))
        assert [e.text for e in events if e.kind == "thinking"] == ["SECRET-A", "SECRET-B"]
        sent = self._sent_history(client)
        assert "SECRET-A" not in sent and "SECRET-B" not in sent
        assert "Done: 42." in sent                 # the answer itself is kept

    @pytest.mark.parametrize("message, thought, answer", [
        ({"content": "weighing options</think>Use B."}, "weighing options", "Use B."),
        ({"content": "<thought>gemini thinks</thought>Use C."}, "gemini thinks", "Use C."),
        ({"content": "Use D.", "reasoning": "newer vllm field"}, "newer vllm field", "Use D."),
    ])
    def test_every_reasoning_shape_is_recognised(self, tmp_path, message, thought, answer):
        client = MagicMock()
        client.chat.side_effect = [{"role": "assistant", **message}]
        loop = self._loop(tmp_path, client, approval=False)
        events = list(loop.run("q", "shapes"))
        assert [e.text for e in events if e.kind == "thinking"] == [thought]
        assert [e.text for e in events if e.kind == "final"] == [answer]

    def test_reasoning_alone_is_not_the_answer(self, tmp_path: Path):
        """Asked once for the answer; the reasoning is never posted as one."""
        client = MagicMock()
        client.chat.side_effect = [
            {"role": "assistant", "content": "<think>only musing</think>"},
            {"role": "assistant", "content": "The answer is 7."},
        ]
        loop = self._loop(tmp_path, client, approval=False)
        events = list(loop.run("q", "musing"))
        finals = [e.text for e in events if e.kind == "final"]
        assert finals == ["The answer is 7."]
        assert client.chat.call_count == 2

    def test_tool_approval_pause_and_resume(self, tmp_path: Path):
        client = MagicMock()
        client.chat.side_effect = [
            {
                "role": "assistant",
                "content": "[[phase:act]]",
                "tool_calls": [
                    {
                        "id": "tc1",
                        "type": "function",
                        "function": {
                            "name": "add",
                            "arguments": '{"x": 2, "y": 3}',
                        },
                    }
                ],
            },
            {
                "role": "assistant",
                "content": "Sum is 5.\n[[decision:done]]",
            },
        ]
        loop = self._loop(tmp_path, client, approval=True)
        events = list(loop.run("add 2 and 3", "s1"))
        assert any(e.kind == "tool_approval" and e.tool_name == "add" for e in events)
        assert "s1" in loop._pending

        events2 = list(loop.resume("s1", approved=True))
        assert any(e.kind == "final" and "5" in e.text for e in events2)

    def test_auto_approve_skill_tool(self, tmp_path: Path):
        skills_root = tmp_path / "skills"
        skill_dir = skills_root / "demo"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: demo\ndescription: Demo.\n---\n\nBody.\n",
            encoding="utf-8",
        )
        client = MagicMock()
        client.chat.side_effect = [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "tc1",
                        "function": {
                            "name": "Skill",
                            "arguments": '{"name": "demo"}',
                        },
                    }
                ],
            },
            {
                "role": "assistant",
                "content": "Loaded skill.\n[[decision:done]]",
            },
        ]
        skills = SkillRegistry(root=str(skills_root))
        tools = LeanToolRegistry(skills, workspace=str(tmp_path / "ws"))
        loop = LeanLoop(
            client=client,
            tools=tools,
            skills=skills,
            tools_approval_required=True,
            max_tool_iterations=5,
        )
        events = list(loop.run("use demo", "s2"))
        kinds = [e.kind for e in events]
        assert "tool_approval" not in kinds
        assert "final" in kinds

    def test_step_failures_force_ask(self, tmp_path: Path):
        client = MagicMock()

        def boom(**kwargs):
            return "Error: always fails"

        skills = SkillRegistry(root=str(tmp_path / "skills"))
        (tmp_path / "skills").mkdir(exist_ok=True)
        tools = LeanToolRegistry(skills, workspace=str(tmp_path / "ws"))
        tools.add(
            "boom",
            "Always fails",
            {},
            [],
            lambda a: boom(),
        )
        # 3 failing tool rounds then model must ask
        fail_call = {
            "role": "assistant",
            "content": "[[phase:act]]",
            "tool_calls": [
                {
                    "id": "t1",
                    "function": {"name": "boom", "arguments": "{}"},
                }
            ],
        }
        client.chat.side_effect = [
            fail_call,
            fail_call,
            fail_call,
            {
                "role": "assistant",
                "content": "I need help with boom.\n[[decision:ask]]",
            },
        ]
        loop = LeanLoop(
            client=client,
            tools=tools,
            skills=skills,
            tools_approval_required=False,
            max_tool_iterations=10,
            max_step_retries=3,
        )
        events = list(loop.run("do boom", "s3"))
        assert any(e.kind == "final" and "help" in e.text.lower() for e in events)
        assert any("Step failed" in (e.text or "") for e in events if e.kind == "status")

    def test_partial_tool_batch_is_closed_before_next_chat(self, tmp_path: Path):
        """
        If a multi-tool batch stops early (max step retries), remaining
        tool_call_ids must still get tool messages before the next model call.
        """
        client = MagicMock()
        skills = SkillRegistry(root=str(tmp_path / "skills"))
        (tmp_path / "skills").mkdir(exist_ok=True)
        tools = LeanToolRegistry(skills, workspace=str(tmp_path / "ws"))

        def boom(**kwargs):
            return "Error: always fails"

        tools.add("boom", "Always fails", {}, [], lambda a: boom())
        tools.add("second", "Would run second", {}, [], lambda a: "ok")

        # One assistant turn with TWO tool calls; first fails and hits
        # max_step_retries=1 so the second must be synthetically closed.
        multi = {
            "role": "assistant",
            "content": "[[phase:act]]",
            "tool_calls": [
                {
                    "id": "call_AXIbSl0R4zsQ2Ci7BKO601VS",
                    "function": {"name": "boom", "arguments": "{}"},
                },
                {
                    "id": "call_SECOND_TOOL_ID_0001",
                    "function": {"name": "second", "arguments": "{}"},
                },
            ],
        }
        client.chat.side_effect = [
            multi,
            {
                "role": "assistant",
                "content": "I need help after failures.\n[[decision:ask]]",
            },
        ]
        loop = LeanLoop(
            client=client,
            tools=tools,
            skills=skills,
            tools_approval_required=False,
            max_tool_iterations=5,
            max_step_retries=1,
        )
        events = list(loop.run("do things", "batch1"))
        assert client.chat.call_count == 2
        # Second chat request must include tool responses for BOTH ids.
        second_msgs = client.chat.call_args_list[1].kwargs.get("messages")
        if second_msgs is None:
            second_msgs = client.chat.call_args_list[1].args[0]
        tool_ids = {
            m.get("tool_call_id")
            for m in second_msgs
            if m.get("role") == "tool"
        }
        assert "call_AXIbSl0R4zsQ2Ci7BKO601VS" in tool_ids
        assert "call_SECOND_TOOL_ID_0001" in tool_ids
        assert _tool_chain_valid([m for m in second_msgs if m.get("role") != "system"])
        assert any(e.kind == "final" for e in events)

    def test_abandoned_approval_closes_tool_ids(self, tmp_path: Path):
        client = MagicMock()
        client.chat.side_effect = [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_pending_1",
                        "function": {
                            "name": "add",
                            "arguments": '{"x": 1, "y": 2}',
                        },
                    }
                ],
            },
            {
                "role": "assistant",
                "content": "Fresh turn.\n[[decision:done]]",
            },
        ]
        loop = self._loop(tmp_path, client, approval=True)
        events = list(loop.run("add", "ab1"))
        assert any(e.kind == "tool_approval" for e in events)
        # User ignores approval and sends a new message.
        events2 = list(loop.run("never mind, just say hi", "ab1"))
        assert any(e.kind == "final" and "Fresh" in e.text for e in events2)
        second_msgs = client.chat.call_args_list[1].kwargs.get("messages")
        if second_msgs is None:
            second_msgs = client.chat.call_args_list[1].args[0]
        tool_ids = {
            m.get("tool_call_id")
            for m in second_msgs
            if m.get("role") == "tool"
        }
        assert "call_pending_1" in tool_ids

    def test_tool_failure_surfaces_reflection_and_retries(self, tmp_path: Path):
        client = MagicMock()
        skills = SkillRegistry(root=str(tmp_path / "skills"))
        (tmp_path / "skills").mkdir(exist_ok=True)
        tools = LeanToolRegistry(skills, workspace=str(tmp_path / "ws"))

        def slow_cmd() -> str:
            return "Error: Command timed out after 30 seconds"

        def fast_cmd() -> str:
            return "success: folder sizes 10G, 5G, 2G"

        tools.add_callable(slow_cmd)
        tools.add_callable(fast_cmd)

        client.chat.side_effect = [
            {
                "role": "assistant",
                "content": "Executing slow command to check sizes.",
                "tool_calls": [
                    {
                        "id": "tc1",
                        "function": {"name": "slow_cmd", "arguments": "{}"},
                    }
                ],
            },
            {
                "role": "assistant",
                "content": "The previous command timed out. Retrying with faster command.",
                "tool_calls": [
                    {
                        "id": "tc2",
                        "function": {"name": "fast_cmd", "arguments": "{}"},
                    }
                ],
            },
            {
                "role": "assistant",
                "content": "Here are the top 3 folders: 10G, 5G, 2G.",
            },
        ]

        loop = LeanLoop(
            client=client,
            tools=tools,
            skills=skills,
            tools_approval_required=True,
            max_step_retries=3,
        )

        events1 = list(loop.run("check disk", "s_fail"))
        assert any(e.kind == "tool_approval" and e.tool_name == "slow_cmd" for e in events1)

        events2 = list(loop.resume("s_fail", approved=True))
        status_texts = [e.text for e in events2 if e.kind == "status"]
        assert any("Step failed" in t and "Command timed out" in t for t in status_texts)
        assert any("previous command timed out" in t for t in status_texts)
        assert any(e.kind == "tool_approval" and e.tool_name == "fast_cmd" for e in events2)

        events3 = list(loop.resume("s_fail", approved=True))
        assert any(e.kind == "final" and "10G, 5G, 2G" in e.text for e in events3)


class TestToolChainHelpers:
    def test_fill_missing(self):
        msgs = [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "a", "function": {"name": "t1", "arguments": "{}"}},
                    {"id": "b", "function": {"name": "t2", "arguments": "{}"}},
                ],
            },
            {"role": "tool", "tool_call_id": "a", "content": "ok"},
        ]
        _fill_missing_tool_responses(
            msgs,
            msgs[0]["tool_calls"],
            reason="skipped",
        )
        assert [m.get("tool_call_id") for m in msgs if m.get("role") == "tool"] == [
            "a",
            "b",
        ]
        assert _tool_chain_valid(msgs)

    def test_close_open_before_user(self):
        msgs = [
            {
                "role": "assistant",
                "tool_calls": [
                    {"id": "x", "function": {"name": "t", "arguments": "{}"}},
                ],
            },
        ]
        _close_open_tool_calls(msgs, reason="fix")
        msgs.append({"role": "user", "content": "nudge"})
        assert _tool_chain_valid(msgs)


class TestFactoryLean:
    def test_default_is_lean(self):
        assert resolve_agent_framework({}) == "lean"
        assert resolve_agent_framework({"agent_framework": "simple"}) == "lean"

    def test_routes_to_lean(self):
        fake = MagicMock(name="lean")
        with patch.object(AgentFactory, "_create_lean_agent", return_value=fake) as c:
            agent = AgentFactory.from_dict({"name": "n", "agent_framework": "lean"})
        c.assert_called_once()
        assert agent is fake


# ---------------------------------------------------------------------------
# a model call that times out
# ---------------------------------------------------------------------------

class TestLLMTimeout:
    """
    A read timeout used to escape `chat()` as a bare TimeoutError. The loop
    only catches LLMError, so the exception tore through the generator and
    ended the turn with a generic "could not complete this request" — losing
    both the reason and anything the agent had already said.
    """

    @staticmethod
    def _client(timeout=300):
        from declarative_agent_sdk.agents.lean.runtime.llm import LeanLLMClient
        return LeanLLMClient(model="m", api_key="k",
                             base_url="http://127.0.0.1:9/v1", timeout=timeout)

    def test_a_read_timeout_becomes_a_readable_llm_error(self, monkeypatch):
        from declarative_agent_sdk.agents.lean.runtime import llm

        def boom(*args, **kwargs):
            raise TimeoutError("timed out")

        monkeypatch.setattr(llm.urllib.request, "urlopen", boom)
        with pytest.raises(llm.LLMError) as excinfo:
            self._client(300).chat([{"role": "user", "content": "hi"}])

        message = str(excinfo.value)
        assert "timed out after 300s" in message
        assert "request_timeout" in message          # says what to change

    def test_it_is_not_retried(self, monkeypatch):
        """Three attempts would spend the budget three times over."""
        from declarative_agent_sdk.agents.lean.runtime import llm

        calls = []

        def boom(*args, **kwargs):
            calls.append(1)
            raise TimeoutError("timed out")

        monkeypatch.setattr(llm.urllib.request, "urlopen", boom)
        with pytest.raises(llm.LLMError):
            self._client().chat([{"role": "user", "content": "hi"}])
        assert len(calls) == 1

    def test_a_connect_timeout_is_distinguished(self, monkeypatch):
        from declarative_agent_sdk.agents.lean.runtime import llm

        def boom(*args, **kwargs):
            raise llm.urllib.error.URLError(TimeoutError("timed out"))

        monkeypatch.setattr(llm.urllib.request, "urlopen", boom)
        with pytest.raises(llm.LLMError, match="connection timed out"):
            self._client(120).chat([{"role": "user", "content": "hi"}])

    def test_the_loop_ends_the_turn_cleanly(self, monkeypatch, tmp_path):
        """
        The point of wrapping it: the turn finishes with an error event instead
        of the exception escaping, so the transcript keeps what came before.
        """
        from declarative_agent_sdk.agents.lean.runtime.llm import LLMError
        from declarative_agent_sdk.agents.lean.runtime.loop import LeanLoop
        from declarative_agent_sdk.agents.lean.runtime.skills import SkillRegistry
        from declarative_agent_sdk.agents.lean.runtime.tools import LeanToolRegistry

        skills = SkillRegistry(root=str(tmp_path / "skills"))
        tools = LeanToolRegistry(skills, workspace=str(tmp_path / "ws"))

        class TimingOutClient:
            def chat(self, messages, tools=None):
                raise LLMError("the model call timed out after 300s. …")

        loop = LeanLoop(client=TimingOutClient(), tools=tools, skills=skills,
                        instruction="", tools_approval_required=False)
        events = list(loop.run("write the paper", "session-1"))

        assert events, "the turn produced nothing at all"
        assert events[-1].kind == "error"
        assert "timed out after 300s" in events[-1].text


# ---------------------------------------------------------------------------
# the output cap
# ---------------------------------------------------------------------------

class TestOutputCap:
    """
    agent.yaml without max_tokens left the request with no cap at all: the
    factory passed None explicitly, which beat LeanAIAgent's own default of
    4096, and `_payload` omits the key when it is None. A model then free-ran
    until it chose to stop — seen at 19,672 tokens for a one-line question.
    """

    @staticmethod
    def _agent(tmp_path, **extra):
        from declarative_agent_sdk.core.agent_factory import AgentFactory

        return AgentFactory.from_dict({
            "name": "probe", "agent_framework": "lean", "provider": "vllm",
            "model": "m", "endpoint": {"url": "http://127.0.0.1:9/v1"},
            "skills_directory": str(tmp_path / "skills"),
            "workspace_directory": str(tmp_path / "ws"),
            **extra,
        })

    def test_the_runtime_default_applies_when_yaml_is_silent(self, tmp_path):
        agent = self._agent(tmp_path)
        assert agent._client.max_tokens == 4096

    def test_the_request_carries_a_cap(self, tmp_path):
        agent = self._agent(tmp_path)
        payload = agent._client._payload([{"role": "user", "content": "x"}], None)
        assert payload["max_tokens"] == 4096

    def test_yaml_still_wins(self, tmp_path):
        agent = self._agent(tmp_path, max_tokens=1024)
        assert agent._client.max_tokens == 1024

    def test_endpoint_max_tokens_is_honoured(self, tmp_path):
        agent = self._agent(tmp_path, endpoint={"url": "http://127.0.0.1:9/v1",
                                                "max_tokens": 2048})
        assert agent._client.max_tokens == 2048


# ---------------------------------------------------------------------------
# aged tool payloads
# ---------------------------------------------------------------------------

class TestToolPayloadElision:
    """
    An agent that writes files carries their contents twice: on disk, and in
    write_file's arguments, which are re-sent with every later model call. One
    researcher held the same 25 KB paper in context three times — 23,660 tokens
    of a 97k prompt, and the reason it kept reciting the paper instead of
    answering the question.
    """

    PAPER = "# Small LLMs on Small GPUs\n" + ("Body text. " * 2500)   # ~27 KB

    def _loop(self, tmp_path, **kwargs):
        from declarative_agent_sdk.agents.lean.runtime.loop import LeanLoop
        from declarative_agent_sdk.agents.lean.runtime.skills import SkillRegistry
        from declarative_agent_sdk.agents.lean.runtime.tools import LeanToolRegistry

        skills = SkillRegistry(root=str(tmp_path / "skills"))
        tools = LeanToolRegistry(skills, workspace=str(tmp_path / "ws"))
        return LeanLoop(client=object(), tools=tools, skills=skills,
                        instruction="", tools_approval_required=False, **kwargs)

    def _write_call(self, path, content, call_id="c1"):
        import json
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": call_id,
                "function": {"name": "write_file",
                             "arguments": json.dumps({"path": path, "content": content})},
            }],
        }

    def _history(self, turns=4):
        history = [{"role": "user", "content": "write the paper"}]
        for i in range(turns):
            history.append(self._write_call(f"workspace/p{i}.md", self.PAPER, f"c{i}"))
            history.append({"role": "tool", "tool_call_id": f"c{i}",
                            "content": f"wrote {len(self.PAPER)} bytes"})
        return history

    def test_old_file_contents_are_elided(self, tmp_path):
        loop = self._loop(tmp_path, tool_payload_keep=1, tool_payload_max_chars=2000)
        history = self._history(turns=4)
        before = sum(len(str(m)) for m in history)

        removed = loop._elide_old_payloads(history)

        after = sum(len(str(m)) for m in history)
        assert removed > 0
        assert after < before / 2, f"only shrank from {before} to {after}"

    def test_the_path_survives(self, tmp_path):
        """It is what lets the agent read the file back."""
        import json

        loop = self._loop(tmp_path, tool_payload_keep=0, tool_payload_max_chars=2000)
        history = self._history(turns=2)
        loop._elide_old_payloads(history)

        args = json.loads(history[1]["tool_calls"][0]["function"]["arguments"])
        assert args["path"] == "workspace/p0.md"
        assert "elided" in args["content"]
        assert str(len(self.PAPER)) in args["content"]   # says how much went

    def test_recent_interactions_are_untouched(self, tmp_path):
        """An agent editing a file now still needs to see what it just wrote."""
        import json

        loop = self._loop(tmp_path, tool_payload_keep=2, tool_payload_max_chars=2000)
        history = self._history(turns=4)
        loop._elide_old_payloads(history)

        newest = json.loads(history[-2]["tool_calls"][0]["function"]["arguments"])
        oldest = json.loads(history[1]["tool_calls"][0]["function"]["arguments"])
        assert newest["content"] == self.PAPER
        assert "elided" in oldest["content"]

    def test_it_is_idempotent(self, tmp_path):
        """
        The property that makes it cache-safe: a prefix cache is a prefix match,
        so an elision recomputed each turn would invalidate the cache each turn.
        """
        import copy

        loop = self._loop(tmp_path, tool_payload_keep=1, tool_payload_max_chars=2000)
        history = self._history(turns=4)

        loop._elide_old_payloads(history)
        once = copy.deepcopy(history)
        assert loop._elide_old_payloads(history) == 0, "a second pass changed bytes"
        assert history == once

    def test_the_tool_chain_stays_valid(self, tmp_path):
        from declarative_agent_sdk.agents.lean.runtime.loop import _tool_chain_valid

        loop = self._loop(tmp_path, tool_payload_keep=0, tool_payload_max_chars=2000)
        history = self._history(turns=3)
        loop._elide_old_payloads(history)
        assert _tool_chain_valid(history)
        for message in history:
            for call in message.get("tool_calls") or []:
                assert call["id"]                      # ids are what pair them

    def test_long_tool_results_are_shortened_with_a_head(self, tmp_path):
        loop = self._loop(tmp_path, tool_payload_keep=0, tool_payload_max_chars=500)
        history = [
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "function": {"name": "exec_command",
                                          "arguments": '{"command": "ls"}'}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "x" * 9000},
        ]
        loop._elide_old_payloads(history)
        content = history[1]["content"]
        assert len(content) < 500
        assert content.startswith("xxx")               # a head is kept
        assert "elided" in content

    def test_zero_disables_it(self, tmp_path):
        import copy

        loop = self._loop(tmp_path, tool_payload_max_chars=0)
        history = self._history(turns=4)
        untouched = copy.deepcopy(history)
        assert loop._elide_old_payloads(history) == 0
        assert history == untouched

    def test_small_payloads_are_left_alone(self, tmp_path):
        import copy

        loop = self._loop(tmp_path, tool_payload_keep=0, tool_payload_max_chars=2000)
        history = [
            self._write_call("workspace/note.md", "short note"),
            {"role": "tool", "tool_call_id": "c1", "content": "wrote 10 bytes"},
        ]
        untouched = copy.deepcopy(history)
        assert loop._elide_old_payloads(history) == 0
        assert history == untouched

    def test_arguments_that_are_not_json_still_shrink(self, tmp_path):
        loop = self._loop(tmp_path, tool_payload_keep=0, tool_payload_max_chars=500)
        history = [
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "function": {"name": "odd", "arguments": "y" * 9000}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        ]
        loop._elide_old_payloads(history)
        assert len(history[0]["tool_calls"][0]["function"]["arguments"]) < 500

    def test_conversation_is_never_touched(self, tmp_path):
        """It sheds payload, not dialogue — the opposite of lowering history_limit."""
        import copy

        loop = self._loop(tmp_path, tool_payload_keep=0, tool_payload_max_chars=200)
        long_answer = "Here is my reasoning. " * 200
        history = [
            {"role": "user", "content": "what do you think?"},
            {"role": "assistant", "content": long_answer},
        ]
        untouched = copy.deepcopy(history)
        assert loop._elide_old_payloads(history) == 0
        assert history == untouched


# ---------------------------------------------------------------------------
# a tool call the model emitted malformed
# ---------------------------------------------------------------------------

MALFORMED_500 = (
    '{"error":{"code":500,"message":"Failed to parse tool call arguments as JSON: '
    '[json.exception.parse_error.101] parse error at line 1, column 11549: syntax '
    'error while parsing value - invalid string: missing closing quote"}}'
)


class TestMalformedToolCall:
    """
    llama.cpp parses tool calls out of the model's own text. Asked for a 25 KB
    document as one escaped JSON string, a 3-bit model lost track of the
    escaping after ~11,549 characters and the server answered 500 — six minutes
    of generation discarded, and the user shown raw server JSON.
    """

    @staticmethod
    def _client(**kwargs):
        from declarative_agent_sdk.agents.lean.runtime.llm import LeanLLMClient
        return LeanLLMClient(model="m", api_key="k",
                             base_url="http://127.0.0.1:9/v1", **kwargs)

    @staticmethod
    def _raiser(monkeypatch, body, calls):
        from declarative_agent_sdk.agents.lean.runtime import llm
        import io

        def boom(*args, **kwargs):
            calls.append(1)
            raise llm.urllib.error.HTTPError(
                "u", 500, "err", {}, io.BytesIO(body.encode()))

        monkeypatch.setattr(llm.urllib.request, "urlopen", boom)

    def test_it_is_recognised(self):
        from declarative_agent_sdk.agents.lean.runtime.llm import _is_malformed_tool_call

        assert _is_malformed_tool_call(MALFORMED_500)
        assert not _is_malformed_tool_call('{"error":{"message":"out of memory"}}')

    def test_the_message_says_what_to_do(self, monkeypatch):
        from declarative_agent_sdk.agents.lean.runtime import llm

        calls = []
        self._raiser(monkeypatch, MALFORMED_500, calls)
        with pytest.raises(llm.LLMError) as excinfo:
            self._client().chat([{"role": "user", "content": "write it"}])

        message = str(excinfo.value)
        assert "11,549 characters" in message          # where it broke
        assert "smaller sections" in message           # what to change
        assert "parse_error" not in message            # not raw server JSON

    def test_it_is_not_retried_by_default(self, monkeypatch):
        """A retry is another full-length generation — minutes, locally."""
        from declarative_agent_sdk.agents.lean.runtime import llm

        calls = []
        self._raiser(monkeypatch, MALFORMED_500, calls)
        with pytest.raises(llm.LLMError):
            self._client().chat([{"role": "user", "content": "x"}])
        assert len(calls) == 1

    def test_opting_in_retries_that_many_times(self, monkeypatch):
        from declarative_agent_sdk.agents.lean.runtime import llm

        calls = []
        self._raiser(monkeypatch, MALFORMED_500, calls)
        with pytest.raises(llm.LLMError):
            self._client(retry_malformed_tool_calls=2).chat(
                [{"role": "user", "content": "x"}])
        assert len(calls) == 3                         # the attempt plus two retries

    def test_a_retry_that_succeeds_returns_the_message(self, monkeypatch):
        from declarative_agent_sdk.agents.lean.runtime import llm
        import io, json as jsonlib

        calls = []

        class Ok:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self):
                return jsonlib.dumps(
                    {"choices": [{"message": {"content": "second time lucky"}}]}
                ).encode()

        def flaky(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise llm.urllib.error.HTTPError(
                    "u", 500, "err", {}, io.BytesIO(MALFORMED_500.encode()))
            return Ok()

        monkeypatch.setattr(llm.urllib.request, "urlopen", flaky)
        message = self._client(retry_malformed_tool_calls=1).chat(
            [{"role": "user", "content": "x"}])
        assert message["content"] == "second time lucky"
        assert len(calls) == 2

    def test_other_server_errors_keep_their_detail(self, monkeypatch):
        from declarative_agent_sdk.agents.lean.runtime import llm

        calls = []
        self._raiser(monkeypatch, '{"error":{"message":"out of memory"}}', calls)
        with pytest.raises(llm.LLMError, match="out of memory"):
            self._client(retry_malformed_tool_calls=2).chat(
                [{"role": "user", "content": "x"}])
        assert len(calls) == 1, "an unrelated 500 must not consume retries"

    def test_the_knob_reaches_the_client(self, tmp_path):
        from declarative_agent_sdk.core.agent_factory import AgentFactory

        agent = AgentFactory.from_dict({
            "name": "p", "agent_framework": "lean", "provider": "vllm",
            "model": "m", "endpoint": {"url": "http://127.0.0.1:9/v1"},
            "retry_malformed_tool_calls": 1,
            "skills_directory": str(tmp_path / "s"),
            "workspace_directory": str(tmp_path / "w"),
        })
        assert agent._client.retry_malformed_tool_calls == 1


class TestContextReport:
    """
    The size of what the agent prefixes to every request.

    A model server can only report the request it was handed; the history that
    makes that request big lives in this process, which is why the agent has to
    answer for it.
    """

    @pytest.fixture(autouse=True)
    def _workspace(self, tmp_path):
        self.tmp_path = tmp_path

    def _loop(self, **kwargs):
        skills = SkillRegistry(root=str(self.tmp_path / "skills"))
        (self.tmp_path / "skills").mkdir(exist_ok=True)
        tools = LeanToolRegistry(skills, workspace=str(self.tmp_path / "ws"))
        return LeanLoop(client=MagicMock(), tools=tools, skills=skills,
                        instruction="be brief", **kwargs)

    def test_a_fresh_agent_reports_its_system_prompt_only(self):
        report = self._loop().context_report()
        assert report["sessions"] == []
        assert report["system_prompt_chars"] > 0

    def test_history_is_measured_per_session(self):
        loop = self._loop()
        loop._history["a"] = [{"role": "user", "content": "x" * 400}]
        loop._history["b"] = [{"role": "user", "content": "y" * 4000}]
        report = loop.context_report()
        # largest first, because that is the one a row should show
        assert [s["session"] for s in report["sessions"]] == ["b", "a"]
        assert report["sessions"][0]["chars"] == 4000
        assert report["sessions"][0]["messages"] == 1

    def test_tool_call_arguments_count_toward_the_prompt(self):
        """
        A write_file call carries the whole file in its arguments. Counting
        only `content` would miss exactly the thing that makes history big.
        """
        loop = self._loop()
        loop._history["s"] = [{
            "role": "assistant", "content": "",
            "tool_calls": [{"function": {"name": "write_file",
                                         "arguments": "{\"content\": \"" + "z" * 5000 + "\"}"}}],
        }]
        assert loop.context_report()["sessions"][0]["chars"] > 5000

    def test_the_prompt_includes_the_system_preamble(self):
        loop = self._loop()
        loop._history["s"] = [{"role": "user", "content": "x" * 100}]
        session = loop.context_report()["sessions"][0]
        assert session["prompt_chars"] == session["chars"] + loop.context_report()[
            "system_prompt_chars"]

    def test_elided_messages_are_counted(self):
        """So a shrinking history is visibly the trimming, not lost work."""
        from declarative_agent_sdk.agents.lean.runtime.loop import _elide_mark
        loop = self._loop()
        loop._history["s"] = [
            {"role": "tool", "content": f"head {_elide_mark(9000)}"},
            {"role": "tool", "content": "small"},
        ]
        assert loop.context_report()["sessions"][0]["elided_messages"] == 1

    def test_the_limits_are_reported_with_the_sizes(self):
        """A number without its limit does not say whether it is a problem."""
        report = self._loop(history_limit=12, tool_payload_keep=2,
                            tool_payload_max_chars=500).context_report()
        assert report["history_limit"] == 12
        assert report["tool_payload_keep"] == 2
        assert report["tool_payload_max_chars"] == 500

    def test_no_message_content_is_returned(self):
        """Sizes are diagnostics; transcripts are not."""
        loop = self._loop()
        loop._history["s"] = [{"role": "user", "content": "the secret is swordfish"}]
        import json as _json
        assert "swordfish" not in _json.dumps(loop.context_report())


class TestSilentFinish:
    """
    A turn that ends with only `[[decision:done]]` used to surface as the
    literal string "(done)", which is indistinguishable from a crash, an empty
    reply, and work that failed without saying so.
    """

    def _loop(self, tmp_path, client):
        skills = SkillRegistry(root=str(tmp_path / "skills"))
        (tmp_path / "skills").mkdir(exist_ok=True)
        tools = LeanToolRegistry(skills, workspace=str(tmp_path / "ws"))
        return LeanLoop(client=client, tools=tools, skills=skills,
                        tools_approval_required=False)

    def test_it_asks_once_for_the_answer(self, tmp_path: Path):
        client = MagicMock()
        client.chat.side_effect = [
            {"role": "assistant", "content": "[[decision:done]]"},
            {"role": "assistant",
             "content": "The PDF is at workspace/paper.pdf. [[decision:done]]"},
        ]
        events = list(self._loop(tmp_path, client).run("make a pdf", "s"))
        final = [e for e in events if e.kind == "final"]
        assert len(final) == 1
        assert "workspace/paper.pdf" in final[0].text
        assert client.chat.call_count == 2

    def test_the_nudge_explains_that_the_user_saw_nothing(self, tmp_path: Path):
        client = MagicMock()
        client.chat.side_effect = [
            {"role": "assistant", "content": "[[decision:done]]"},
            {"role": "assistant", "content": "Here it is. [[decision:done]]"},
        ]
        list(self._loop(tmp_path, client).run("go", "s"))
        sent = client.chat.call_args_list[1].args[0]
        assert any("user saw" in str(m.get("content", "")) for m in sent)

    def test_a_second_empty_answer_names_what_ran(self, tmp_path: Path):
        """So the user knows where to look instead of reading '(done)'."""
        client = MagicMock()
        client.chat.side_effect = [
            {"role": "assistant", "content": "",
             "tool_calls": [{"id": "1", "type": "function",
                             "function": {"name": "list_dir",
                                          "arguments": '{"path": "."}'}}]},
            {"role": "assistant", "content": "[[decision:done]]"},
            {"role": "assistant", "content": "[[decision:done]]"},
        ]
        events = list(self._loop(tmp_path, client).run("go", "s"))
        final = [e for e in events if e.kind == "final"][-1]
        assert "(done)" not in final.text
        assert "list_dir" in final.text
        assert "no final answer" in final.text

    def test_with_no_tools_either_it_says_that(self, tmp_path: Path):
        client = MagicMock()
        client.chat.side_effect = [
            {"role": "assistant", "content": "[[decision:done]]"},
            {"role": "assistant", "content": "[[decision:done]]"},
        ]
        events = list(self._loop(tmp_path, client).run("go", "s"))
        final = [e for e in events if e.kind == "final"][-1]
        assert "without running any tools" in final.text

    def test_an_ask_decision_is_left_alone(self, tmp_path: Path):
        """'[[decision:ask]]' with no text already had a sensible answer."""
        client = MagicMock()
        client.chat.return_value = {"role": "assistant", "content": "[[decision:ask]]"}
        events = list(self._loop(tmp_path, client).run("go", "s"))
        final = [e for e in events if e.kind == "final"][-1]
        assert final.text == "I need your help to proceed."
        assert client.chat.call_count == 1

    def test_a_normal_answer_is_untouched(self, tmp_path: Path):
        client = MagicMock()
        client.chat.return_value = {
            "role": "assistant", "content": "All set. [[decision:done]]"}
        events = list(self._loop(tmp_path, client).run("go", "s"))
        assert [e for e in events if e.kind == "final"][-1].text.startswith("All set")
        assert client.chat.call_count == 1


class TestGeminiThoughts:
    """THINK-1: Gemini is asked for its thoughts, and not again if it refuses."""

    def _run(self, monkeypatch, base_url, refuse=False):
        import io
        from declarative_agent_sdk.agents.lean.runtime import llm
        sent = []

        class Reply(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake(req, timeout=None):
            body = json.loads(req.data)
            sent.append(body)
            if refuse and "extra_body" in body:
                raise llm.urllib.error.HTTPError(
                    "u", 400, "bad", {}, io.BytesIO(b'{"error":"Unknown name \\"extra_body\\""}'))
            return Reply(json.dumps({"choices": [{"message": {"content": "hi"}}]}).encode())

        monkeypatch.setattr(llm.urllib.request, "urlopen", fake)
        client = llm.LeanLLMClient(model="gemini-2.5-pro", api_key="k", base_url=base_url)
        client.chat([{"role": "user", "content": "hi"}])
        return sent

    def test_gemini_is_asked(self, monkeypatch):
        sent = self._run(monkeypatch, "https://generativelanguage.googleapis.com/v1beta/openai")
        assert sent[0]["extra_body"]["google"]["thinking_config"]["include_thoughts"] is True

    def test_others_are_not(self, monkeypatch):
        assert "extra_body" not in self._run(monkeypatch, "http://gpu:8000/v1")[0]

    def test_a_refusal_drops_it_and_retries(self, monkeypatch):
        sent = self._run(monkeypatch, "https://generativelanguage.googleapis.com/v1beta/openai",
                         refuse=True)
        assert len(sent) == 2 and "extra_body" not in sent[1]


class _BudgetClient:
    """
    A model server with a context window that counts what it is sent at
    `ratio` characters per token and reports it in `usage`, as a real one does.
    """

    def __init__(self, window=None, max_tokens=4000, ratio=4.0):
        self.window = window
        self.max_tokens = max_tokens
        self.ratio = ratio
        self.last_prompt_tokens = None
        self.probes = 0
        self.sent = []

    def discover_context_window(self):
        self.probes += 1
        return self.window

    def chat(self, messages, tools=None):
        from declarative_agent_sdk.agents.lean.runtime.loop import _message_chars
        self.sent.append(list(messages))
        chars = sum(_message_chars(m) for m in messages)
        chars += len(json.dumps(tools)) if tools else 0
        self.last_prompt_tokens = int(chars / self.ratio)
        return {"role": "assistant", "content": "ok [[decision:done]]"}


class TestContextBudget:
    """
    LEAN-LOOP-15. history_limit counts messages, so 47 long ones overflowed a
    32k window: "request (33547 tokens) exceeds the available context size
    (32768 tokens)", and every later message in that channel failed the same
    way. The budget drops the oldest history before the request is sent.
    """

    @pytest.fixture(autouse=True)
    def _workspace(self, tmp_path):
        self.tmp_path = tmp_path

    def _loop(self, client, **kwargs):
        skills = SkillRegistry(root=str(self.tmp_path / "skills"))
        (self.tmp_path / "skills").mkdir(exist_ok=True)
        tools = LeanToolRegistry(skills, workspace=str(self.tmp_path / "ws"))
        kwargs.setdefault("history_limit", 1000)
        return LeanLoop(client=client, tools=tools, skills=skills,
                        tools_approval_required=False, **kwargs)

    @staticmethod
    def _chat(count, size):
        return [{"role": "user" if i % 2 == 0 else "assistant",
                 "content": f"m{i} " + "x" * size} for i in range(count)]

    @staticmethod
    def _run(loop, text="next question", session="s"):
        return list(loop.run(text, session))

    def test_a_small_prompt_is_sent_whole(self):
        client = _BudgetClient(window=40000)
        loop = self._loop(client)
        loop._history["s"] = self._chat(10, 1000)
        self._run(loop)
        assert len(client.sent[0]) == 1 + 10 + 1          # system, history, query
        assert loop._history["s"][0]["content"].startswith("m0 ")

    def test_an_oversized_history_loses_its_oldest_messages(self):
        client = _BudgetClient(window=40000, max_tokens=4000)
        loop = self._loop(client)
        loop._history["s"] = self._chat(60, 3500)          # ~60k tokens
        events = self._run(loop)

        notes = [e.text for e in events if e.kind == "status" and "dropped" in e.text]
        assert notes and "of 40,000 tokens" in notes[0]
        sent = client.sent[0]
        assert sent[0]["role"] == "system"
        assert sent[-1]["content"] == "next question"       # the turn's question stays
        assert not any(m["content"].startswith("m0 ") for m in sent[1:])
        assert sent[-2]["content"].startswith("m59 ")       # the newest history stays
        # Fits the window the server will enforce, by its own count.
        assert client.last_prompt_tokens < 40000 - 4000

    def test_it_cuts_deep_so_the_next_turns_keep_their_prefix(self):
        """A prefix cache is a prefix match: trimming every turn re-reads it all."""
        client = _BudgetClient(window=40000, max_tokens=4000, ratio=3.5)
        loop = self._loop(client)
        loop._history["s"] = self._chat(60, 3500)
        self._run(loop)
        first = loop._history["s"][0]
        for n in range(3):
            self._run(loop, text=f"short follow-up {n}")
        assert loop._history["s"][0] is first
        prefix = len(client.sent[1]) - 1
        assert all(a is b for a, b in zip(client.sent[1][1:prefix], client.sent[3][1:prefix]))

    def test_the_cut_is_kept_in_the_stored_history(self):
        client = _BudgetClient(window=40000)
        loop = self._loop(client)
        loop._history["s"] = self._chat(60, 3500)
        self._run(loop)
        assert len(loop._history["s"]) < 30
        assert loop.context_report()["sessions"][0]["prompt_tokens"] < 36000

    def test_the_turns_own_question_is_never_dropped(self):
        client = _BudgetClient(window=40000)
        loop = self._loop(client)
        loop._history["s"] = self._chat(4, 100)
        huge = "q" * 200000                                 # over the window alone
        self._run(loop, text=huge)
        assert client.sent[0][-1]["content"] == huge

    def test_the_kept_history_is_a_valid_tool_chain(self):
        client = _BudgetClient(window=40000)
        loop = self._loop(client)
        history = []
        for i in range(30):
            history.append({"role": "user", "content": f"u{i} " + "x" * 2000})
            history.append({"role": "assistant", "content": "",
                            "tool_calls": [{"id": f"c{i}", "type": "function",
                                            "function": {"name": "read_file",
                                                         "arguments": "{}"}}]})
            history.append({"role": "tool", "tool_call_id": f"c{i}",
                            "content": "y" * 2500})
        loop._history["s"] = history
        self._run(loop)
        sent = client.sent[0]
        assert len(sent) < 1 + len(history) + 1
        assert sent[1]["role"] != "tool"
        assert _tool_chain_valid(sent[1:])

    def test_the_server_is_asked_its_window_once(self):
        client = _BudgetClient(window=40000)
        loop = self._loop(client)
        for n in range(3):
            self._run(loop, text=f"q{n}")
        assert client.probes == 1
        assert loop.context_report()["context_window"] == 40000

    def test_a_server_that_does_not_say_is_not_asked_every_call(self):
        client = _BudgetClient(window=None)
        loop = self._loop(client)
        loop._history["s"] = self._chat(60, 3500)
        for n in range(3):
            self._run(loop, text=f"q{n}")
        assert client.probes == 1
        # No window known: history_limit is the only bound, as before.
        assert len(client.sent[0]) == 1 + 60 + 1

    def test_a_configured_window_wins_and_skips_the_probe(self):
        client = _BudgetClient(window=1000000)
        loop = self._loop(client, context_window=40000)
        loop._history["s"] = self._chat(60, 3500)
        self._run(loop)
        assert client.probes == 0
        assert len(client.sent[0]) < 1 + 60 + 1

    def test_the_tokens_per_character_are_learned_from_the_server(self):
        client = _BudgetClient(window=40000, ratio=2.0)
        loop = self._loop(client)
        self._run(loop)
        assert loop._chars_per_token == pytest.approx(2.0, rel=0.01)
        report = loop.context_report()
        assert report["chars_per_token"] == pytest.approx(2.0, rel=0.01)

    def test_a_dense_tokenizer_trims_earlier(self):
        """At 2 chars/token the same history is twice the tokens."""
        client = _BudgetClient(window=40000, ratio=2.0)
        loop = self._loop(client)
        self._run(loop, text="warm up")                   # learns the ratio
        loop._history["s"] = self._chat(30, 2000)          # ~60k chars: ~30k tokens at 2
        self._run(loop)
        assert len(client.sent[-1]) < 1 + 30 + 1
        assert client.last_prompt_tokens < 36000

    def test_a_backend_without_the_probe_leaves_the_budget_off(self):
        """A MagicMock's discover_context_window() returns a MagicMock, not a size."""
        sent = []
        client = MagicMock()
        client.chat.side_effect = lambda messages, tools=None: (
            sent.append(list(messages))
            or {"role": "assistant", "content": "ok [[decision:done]]"})
        loop = self._loop(client)
        loop._history["s"] = self._chat(60, 3500)
        self._run(loop)
        assert loop.context_report()["context_window"] is None
        assert len(sent[0]) == 1 + 60 + 1

    def test_the_reply_keeps_its_room(self):
        loop = self._loop(_BudgetClient(max_tokens=8000))
        assert loop._budget(32768) == 32768 - 8000
        # but never more than a quarter of the window
        assert loop._budget(16000) == 12000
        loop = self._loop(_BudgetClient(max_tokens=None))
        assert loop._budget(32768) == 32768 - 4096


class TestContextWindowDiscovery:
    """LeanLLMClient.discover_context_window against vLLM and llama.cpp shapes."""

    @staticmethod
    def _client(base="http://srv:8000/v1", model="m"):
        from declarative_agent_sdk.agents.lean.runtime.llm import LeanLLMClient
        return LeanLLMClient(model=model, api_key="k", base_url=base)

    @staticmethod
    def _serve(monkeypatch, routes):
        from declarative_agent_sdk.agents.lean.runtime import llm
        import io
        asked = []

        class _Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def urlopen(req, timeout=None):
            url = req.full_url
            asked.append(url)
            if url not in routes:
                raise llm.urllib.error.HTTPError(url, 404, "nf", {}, io.BytesIO(b""))
            return _Resp(json.dumps(routes[url]).encode())

        monkeypatch.setattr(llm.urllib.request, "urlopen", urlopen)
        return asked

    def test_vllm_reports_max_model_len(self, monkeypatch):
        self._serve(monkeypatch, {"http://srv:8000/v1/models": {"data": [
            {"id": "other", "max_model_len": 8192},
            {"id": "m", "max_model_len": 65536}]}})
        assert self._client().discover_context_window() == 65536

    def test_llama_cpp_reports_the_slot_context(self, monkeypatch):
        """Its /v1/models has only n_ctx_train, which is not the enforced limit."""
        asked = self._serve(monkeypatch, {
            "http://srv:8000/v1/models": {"data": [
                {"id": "m", "meta": {"n_ctx_train": 262144}}]},
            "http://srv:8000/props": {"default_generation_settings": {"n_ctx": 32768}},
        })
        assert self._client().discover_context_window() == 32768
        assert asked[-1] == "http://srv:8000/props"

    def test_a_hosted_api_is_not_known(self, monkeypatch):
        self._serve(monkeypatch, {"http://srv:8000/v1/models": {"data": [{"id": "m"}]}})
        assert self._client().discover_context_window() is None

    def test_an_unreachable_server_is_not_known(self, monkeypatch):
        from declarative_agent_sdk.agents.lean.runtime import llm

        def down(*args, **kwargs):
            raise llm.urllib.error.URLError("refused")

        monkeypatch.setattr(llm.urllib.request, "urlopen", down)
        assert self._client().discover_context_window() is None

    def test_the_prompt_count_comes_from_usage(self, monkeypatch):
        self._serve(monkeypatch, {"http://srv:8000/v1/chat/completions": {
            "choices": [{"message": {"role": "assistant", "content": "hi"}}],
            "usage": {"prompt_tokens": 1234, "completion_tokens": 5}}})
        client = self._client()
        client.chat([{"role": "user", "content": "hi"}])
        assert client.last_prompt_tokens == 1234


class TestNetworkRetry:
    """
    LEAN-LLM-8. The agent's resolver stopped answering for 10-15 s and the
    turn ended with "Temporary failure in name resolution" — one blip, the
    whole turn lost.
    """

    @staticmethod
    def _client():
        from declarative_agent_sdk.agents.lean.runtime.llm import LeanLLMClient
        return LeanLLMClient(model="m", api_key="k", base_url="http://srv:8000/v1")

    @staticmethod
    def _script(monkeypatch, outcomes):
        """Each call to urlopen takes the next outcome: an exception or a reply."""
        from declarative_agent_sdk.agents.lean.runtime import llm
        import io
        calls, pauses = [], []

        class _Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def urlopen(req, timeout=None):
            calls.append(req.full_url)
            outcome = outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return _Resp(json.dumps(outcome).encode())

        monkeypatch.setattr(llm.urllib.request, "urlopen", urlopen)
        monkeypatch.setattr(llm, "_sleep", pauses.append)
        return calls, pauses

    _OK = {"choices": [{"message": {"role": "assistant", "content": "hi"}}]}

    @staticmethod
    def _dns():
        import socket
        from declarative_agent_sdk.agents.lean.runtime import llm
        return llm.urllib.error.URLError(
            socket.gaierror(-3, "Temporary failure in name resolution"))

    def test_a_failed_lookup_is_retried(self, monkeypatch):
        calls, pauses = self._script(monkeypatch, [self._dns(), self._OK])
        assert self._client().chat([{"role": "user", "content": "x"}])["content"] == "hi"
        assert len(calls) == 2
        assert pauses == [2.0]

    def test_a_dropped_connection_is_retried(self, monkeypatch):
        import http.client
        calls, pauses = self._script(monkeypatch, [
            http.client.RemoteDisconnected("closed"), ConnectionResetError(), self._OK])
        assert self._client().chat([{"role": "user", "content": "x"}])["content"] == "hi"
        assert pauses == [2.0, 5.0]

    def test_it_gives_up_with_a_readable_error(self, monkeypatch):
        from declarative_agent_sdk.agents.lean.runtime import llm
        calls, pauses = self._script(monkeypatch, [self._dns(), self._dns(), self._dns()])
        with pytest.raises(llm.LLMError) as excinfo:
            self._client().chat([{"role": "user", "content": "x"}])
        assert "name resolution" in str(excinfo.value)
        assert len(calls) == 3 and pauses == [2.0, 5.0]

    def test_a_dropped_connection_that_persists_is_an_llm_error(self, monkeypatch):
        """It used to escape chat() as a bare ConnectionResetError."""
        from declarative_agent_sdk.agents.lean.runtime import llm
        self._script(monkeypatch, [ConnectionResetError()] * 3)
        with pytest.raises(llm.LLMError):
            self._client().chat([{"role": "user", "content": "x"}])

    def test_a_connect_timeout_is_still_not_retried(self, monkeypatch):
        from declarative_agent_sdk.agents.lean.runtime import llm
        calls, pauses = self._script(monkeypatch, [
            llm.urllib.error.URLError(TimeoutError("timed out")), self._OK])
        with pytest.raises(llm.LLMError):
            self._client().chat([{"role": "user", "content": "x"}])
        assert len(calls) == 1 and pauses == []
