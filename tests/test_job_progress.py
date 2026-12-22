"""
The Jobs window shows what each running job is doing now: the agent says which
tool it runs and on what (or that it waits on the model), the board records
each change and tells the window at once, and a progress line is never taken
for the agent speaking.
"""

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from a2a.types import Message, Part, Role, Task, TaskState, TaskStatus

import declarative_agent_sdk.agent_board.router as router_mod
from declarative_agent_sdk.agent_board.router import ChannelRouter, EventBus
from declarative_agent_sdk.agent_board.store import Store
from declarative_agent_sdk.agents.lean.runtime.loop import LeanLoop, _call_preview
from declarative_agent_sdk.agents.lean.runtime.skills import SkillRegistry
from declarative_agent_sdk.agents.lean.runtime.tools import LeanToolRegistry

WORKING, DONE = TaskState.TASK_STATE_WORKING, TaskState.TASK_STATE_COMPLETED


# Kept here, not imported from test_thinking: CI does not put the repo root on
# sys.path, so `from tests.… import` fails to collect there.
def said(message_id: str, text: str) -> Message:
    return Message(message_id=message_id, role=Role.ROLE_AGENT, parts=[Part(text=text)])


def task(state, status: Message) -> Task:
    return Task(id="t1", context_id="ctx", status=TaskStatus(state=state, message=status))


class Agent:
    def __init__(self, first, polls):
        self.first, self.polls = first, list(polls)

    def client(self, *args, **kwargs):
        agent = self

        class Client:
            async def submit(self, prompt, context_id):
                return agent.first

            async def get_task(self, task_id, history_length=0):
                return agent.polls.pop(0)

        return Client()


@pytest.fixture
def board(tmp_path):
    store = Store(str(tmp_path / "b.db"))
    store.update_settings({"agent_timeout_seconds": 60, "poll_interval_seconds": 0.01,
                           "poll_max_interval_seconds": 0.01})
    router = ChannelRouter(store, EventBus())
    machine = store.add_machine("box", "h")
    coder = store.upsert_agent(machine["id"], {"name": "coder", "url": "http://coder:8000/"})
    scout = store.upsert_agent(machine["id"], {"name": "scout", "url": "http://scout:8000/"})
    channel = store.add_channel("dev")
    store.join(channel["id"], coder["id"])
    store.join(channel["id"], scout["id"])
    return store, router, channel["id"], store.agent(coder["id"])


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
