"""
The Jobs window shows what each running job is doing now: the agent says which
tool it runs and on what (or that it waits on the model), the board records
each change and tells the window at once, and a progress line is never taken
for the agent speaking.
"""

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from a2a.types import TaskState

import declarative_agent_sdk.agent_board.router as router_mod
from declarative_agent_sdk.agents.lean.runtime.loop import LeanLoop, _call_preview
from declarative_agent_sdk.agents.lean.runtime.skills import SkillRegistry
from declarative_agent_sdk.agents.lean.runtime.tools import LeanToolRegistry
from tests.test_thinking import Agent, board, said, task  # noqa: F401 - fixture

WORKING, DONE = TaskState.TASK_STATE_WORKING, TaskState.TASK_STATE_COMPLETED


class TestPreview:
    def test_names_what_the_call_works_on(self):
        assert _call_preview({"command": "pytest -q\n  tests/"}) == "pytest -q tests/"
        assert _call_preview({"path": "/w/a.py", "content": "x" * 5000}) == "/w/a.py"
        assert _call_preview({"path": "/w/run.py", "args": ["--fast", 2]}) == \
            "/w/run.py --fast 2"
        assert _call_preview({"q": "weather in Pune"}) == "weather in Pune"

    def test_is_one_short_line_or_nothing(self):
        long = _call_preview({"command": "echo " + "y" * 500})
        assert len(long) == 160 and long.endswith("…")
        assert _call_preview({}) == ""
        assert _call_preview({"content": "z" * 1000}) == ""      # bodies are not shown
        assert _call_preview("not a dict") == ""


def _loop(tmp_path: Path, client) -> LeanLoop:
    skills = SkillRegistry(root=str(tmp_path / "skills"))
    (tmp_path / "skills").mkdir(exist_ok=True)
    tools = LeanToolRegistry(skills, workspace=str(tmp_path / "ws"))

    def run_shell(command: str) -> str:
        """Run a shell command."""
        return "ok"

    tools.add_callable(run_shell)
    return LeanLoop(client=client, tools=tools, skills=skills,
                    tools_approval_required=False)


class TestLoopProgress:
    def test_status_says_which_command_runs_and_when_the_model_is_asked(self, tmp_path):
        client = MagicMock()
        client.chat.side_effect = [
            {"role": "assistant", "content": "", "tool_calls": [{
                "id": "c1", "type": "function",
                "function": {"name": "run_shell", "arguments": '{"command": "make test"}'},
            }]},
            {"role": "assistant", "content": "All green.\n[[decision:done]]"},
        ]
        statuses = [e.text for e in _loop(tmp_path, client).run("test it", "s1")
                    if e.kind == "status"]
        assert "Running tool: run_shell — make test" in statuses
        waits = [s for s in statuses if s.startswith("Waiting for the model")]
        assert waits == ["Waiting for the model (call 1)", "Waiting for the model (call 2)"]
        # Each wait comes before the call it announces: the tool runs between.
        assert statuses.index(waits[1]) > statuses.index("Running tool: run_shell — make test")


class TestBoardProgress:
    @pytest.mark.asyncio
    async def test_each_step_is_recorded_and_the_window_told(self, board, monkeypatch):
        store, router, channel_id, agent = board
        polls = [task(WORKING, said("m1", "Running tool: run_shell — make test")),
                 task(DONE, said("m2", "All green."))]
        monkeypatch.setattr(router_mod, "AIAgentClient",
                            Agent(task(WORKING, said("m0", "Waiting for the model (call 1)")),
                                  polls).client)
        seen = []
        real = router.store.update_job

        def spy(job_id, state=None, status=None, task_id=None):
            if status:
                seen.append(status)
            real(job_id, state=state, status=status, task_id=task_id)

        monkeypatch.setattr(router.store, "update_job", spy)
        events = router.bus.subscribe()
        await router.dispatch(channel_id, agent, "test it", "you")

        assert seen[:2] == ["Waiting for the model (call 1)",
                            "Running tool: run_shell — make test"]
        published = []
        while not events.empty():
            published.append(events.get_nowait())
        jobs_events = [e for e in published if e["type"] == "jobs"]
        assert len(jobs_events) >= 4          # created, two steps, finished
        # Progress is status, not channel messages.
        assert [m["text"] for m in store.messages(channel_id)] == ["All green."]

    def test_a_progress_line_is_never_the_agent_talking(self, board):
        store, router, channel_id, _ = board
        members = store.members(channel_id)
        command = "Running tool: run_shell — git log --author=@scout.box " + "x" * 400
        assert not router._is_agent_talking(command, members)
        assert not router._is_agent_talking("Step failed (1/3): run_shell @scout.box", members)
        assert router._is_agent_talking("@scout.box over to you", members)
