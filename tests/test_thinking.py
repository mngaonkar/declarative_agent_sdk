"""
An agent's reasoning on the board (THINK-1..4): sent by the agent as a marked
WORKING update, stored as "thinking" rows, shown only when asked for, and
never part of anything that becomes a model's prompt.
"""

import asyncio

import pytest
from a2a.types import Message, Part, Role, Task, TaskState, TaskStatus
from starlette.testclient import TestClient

import declarative_agent_sdk.agent_board.router as router_mod
from declarative_agent_sdk.agent_board.router import ChannelRouter, EventBus
from declarative_agent_sdk.agent_board.server import ControlPlane
from declarative_agent_sdk.agent_board.store import Store
from declarative_agent_sdk.core.agent_event import AgentEvent
from declarative_agent_sdk.transports.a2a.executor import AIAgentExecutor
from declarative_agent_sdk.transports.a2a.utils import THINKING_KEY, _data_part

AUTH = {"Authorization": "Bearer t0ken"}


def thought(message_id: str, text: str) -> Message:
    return Message(message_id=message_id, role=Role.ROLE_AGENT,
                   parts=[_data_part({THINKING_KEY: text})])


def said(message_id: str, text: str) -> Message:
    return Message(message_id=message_id, role=Role.ROLE_AGENT, parts=[Part(text=text)])


def task(state, status: Message, history=()) -> Task:
    return Task(id="t1", context_id="ctx",
                status=TaskStatus(state=state, message=status), history=list(history))


class Agent:
    def __init__(self, first, polls):
        self.first, self.polls = first, list(polls)

    def client(self, *args, **kwargs):
        agent = self

        class Client:
            async def submit(self, prompt, context_id):
                return agent.first

            async def get_task(self, task_id, history_length=0):
                assert history_length > 0, "the board must read recent history"
                return agent.polls.pop(0)

        return Client()


@pytest.fixture
def board(tmp_path, monkeypatch):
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


WORKING, DONE = TaskState.TASK_STATE_WORKING, TaskState.TASK_STATE_COMPLETED


class TestBoard:
    @pytest.mark.asyncio
    async def test_thinking_is_stored_once_and_before_the_answer(self, board, monkeypatch):
        """THINK-2: one between two polls is still found, in the task history."""
        store, router, channel_id, agent = board
        first = task(WORKING, said("m0", "starting"))
        polls = [
            # Two thoughts since the last poll; only the latest is the status.
            task(WORKING, thought("m2", "second idea"), [thought("m1", "first idea")]),
            # Seen again in the history: not posted twice.
            task(DONE, said("m3", "The answer is 42."),
                 [thought("m1", "first idea"), thought("m2", "second idea")]),
        ]
        monkeypatch.setattr(router_mod, "AIAgentClient", Agent(first, polls).client)
        await router.dispatch(channel_id, agent, "think hard", "you")

        rows = store.messages(channel_id, thinking=True)
        kinds = [(m["sender_kind"], m["text"]) for m in rows]
        assert kinds == [("thinking", "first idea"), ("thinking", "second idea"),
                         ("agent", "The answer is 42.")]
        assert rows[0]["sender"] == "coder.box"

    @pytest.mark.asyncio
    async def test_a_mention_in_thinking_is_not_relayed(self, board, monkeypatch):
        """Reasoning that names another agent is not that agent being addressed."""
        store, router, channel_id, agent = board
        long_thought = "maybe ask @scout.box about it " + "x" * 400   # over SUBSTANTIVE_CHARS
        polls = [task(DONE, said("m2", "Done."), [thought("m1", long_thought)])]
        monkeypatch.setattr(router_mod, "AIAgentClient",
                            Agent(task(WORKING, said("m0", "go")), polls).client)
        spawned = []
        monkeypatch.setattr(router, "_spawn", lambda channel, coro: (spawned.append(coro),
                                                                     coro.close()))
        await router.dispatch(channel_id, agent, "q", "you")
        assert not spawned                                   # nobody was dispatched to
        assert [m["sender_kind"] for m in store.messages(channel_id)] == ["agent"]

    def test_hidden_unless_asked_and_never_in_the_transcript(self, board):
        """THINK-3: the default read, and the prompt's transcript, leave it out."""
        store, _, channel_id, _ = board
        store.add_message(channel_id, "human", "you", "what is 6*7?")
        store.add_message(channel_id, "thinking", "coder.box", "SECRET reasoning")
        store.add_message(channel_id, "agent", "coder.box", "42")
        assert [m["text"] for m in store.messages(channel_id)] == ["what is 6*7?", "42"]
        assert len(store.messages(channel_id, thinking=True)) == 3
        transcript = store.recent_transcript(channel_id, limit=8)
        assert "SECRET" not in transcript and "42" in transcript

    def test_the_messages_route_returns_it_only_when_asked(self, tmp_path):
        plane = ControlPlane(db_path=str(tmp_path / "board.db"), token="t0ken")
        channel = plane.store.add_channel("dev")
        plane.store.add_message(channel["id"], "thinking", "coder.box", "hmm")
        plane.store.add_message(channel["id"], "agent", "coder.box", "ok")
        client = TestClient(plane.app)
        url = f"/api/channels/{channel['id']}/messages"
        plain = client.get(url, headers=AUTH).json()["messages"]
        full = client.get(url + "?thinking=1", headers=AUTH).json()["messages"]
        assert [m["text"] for m in plain] == ["ok"]
        assert [m["text"] for m in full] == ["hmm", "ok"]


class TestExecutor:
    def test_thinking_goes_out_as_a_marked_data_part(self):
        """THINK-1: a data part, not text, so no client reads it as the answer."""
        class FakeAgent:
            async def invoke(self, context):
                yield AgentEvent.thinking("pondering")
                yield AgentEvent.final_text("Answer.")

        class Updater:
            def __init__(self):
                self.working, self.states = [], []

            def new_agent_message(self, parts):
                return parts

            async def start_work(self, message=None):
                self.working.append(message)

            async def update_status(self, state, message=None):
                self.states.append(state)

        updater = Updater()
        context = type("Ctx", (), {"message": None})()
        asyncio.run(AIAgentExecutor(FakeAgent())._execute_implementation(context, updater))
        (parts,) = updater.working
        assert router_mod._thinking_text(parts) == "pondering"
        assert not any(getattr(p, "text", "") for p in parts)
        assert updater.states == [TaskState.TASK_STATE_COMPLETED]
