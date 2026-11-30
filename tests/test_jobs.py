"""
Long jobs (ROUTER-JOB-1..6): past the reply timeout the board keeps following,
posts the result when it comes, and a job can be checked, cancelled, found lost
or picked up again after the board restarts.
"""

import asyncio
from types import SimpleNamespace

import pytest
from a2a.types import TaskState
from starlette.testclient import TestClient

import declarative_agent_sdk.agent_board.router as router_mod
from declarative_agent_sdk.agent_board.router import ChannelRouter, EventBus
from declarative_agent_sdk.agent_board.server import ControlPlane
from declarative_agent_sdk.agent_board.store import Store

AUTH = {"Authorization": "Bearer t0ken"}
STATES = {"working": TaskState.TASK_STATE_WORKING, "completed": TaskState.TASK_STATE_COMPLETED,
          "canceled": TaskState.TASK_STATE_CANCELED, "failed": TaskState.TASK_STATE_FAILED}


class TaskNotFoundError(Exception):
    """Named like the A2A SDK's, which is how the router recognises it."""


def task(state, text="", task_id="task-1"):
    part = SimpleNamespace(text=text)
    return SimpleNamespace(id=task_id, context_id="ctx",
                           status=SimpleNamespace(state=STATES[state],
                                                  message=SimpleNamespace(parts=[part])),
                           artifacts=[])


class Agent:
    """A scripted A2A agent: each poll takes the next answer (a task or an exception)."""

    def __init__(self, polls, first=None):
        self.first = first or task("working", "starting")
        self.polls = list(polls)
        self.calls = []

    def client(self, *args, **kwargs):
        agent = self

        class Client:
            async def submit(self, prompt, context_id):
                agent.calls.append("submit")
                return agent.first

            async def get_task(self, task_id, history_length=0):
                agent.calls.append("poll")
                answer = agent.polls.pop(0) if agent.polls else task("working", "still at it")
                if isinstance(answer, BaseException):
                    raise answer
                return answer

            async def cancel_task(self, task_id):
                agent.calls.append("cancel")
                agent.polls[:0] = [task("canceled")]
                return task("canceled")

        return Client()


@pytest.fixture
def board(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "b.db"))
    store.update_settings({"agent_timeout_seconds": 0, "poll_interval_seconds": 1,
                           "poll_max_interval_seconds": 1, "job_poll_seconds": 1})
    router = ChannelRouter(store, EventBus())
    machine = store.add_machine("box", "h")
    agent = store.upsert_agent(machine["id"], {"name": "coder", "url": "http://coder:8000/"})
    channel = store.add_channel("dev")
    store.join(channel["id"], agent["id"])
    monkeypatch.setattr(router_mod, "_part_text",
                        lambda parts: " ".join(p.text for p in parts if getattr(p, "text", "")))
    monkeypatch.setattr(router_mod, "_artifact_text", lambda t: "")
    return store, router, channel["id"], store.agent(agent["id"])


def use(monkeypatch, scripted):
    monkeypatch.setattr(router_mod, "AIAgentClient", scripted.client)


def texts(store, channel_id):
    return [m["text"] for m in store.messages(channel_id)]


class TestFollowing:
    @pytest.mark.asyncio
    async def test_a_quick_turn_is_a_completed_job(self, board, monkeypatch):
        store, router, channel_id, agent = board
        store.update_settings({"agent_timeout_seconds": 60})
        use(monkeypatch, Agent([task("completed", "All done.")]))
        await router.dispatch(channel_id, agent, "do it", "you")
        (job,) = store.jobs(channel_id)
        assert job["state"] == "completed" and job["request"] == "do it"
        assert not any(t.startswith("↳") for t in texts(store, channel_id))

    @pytest.mark.asyncio
    async def test_past_the_timeout_it_keeps_following_and_posts_the_result(
            self, board, monkeypatch):
        store, router, channel_id, agent = board
        use(monkeypatch, Agent([task("working", "step 2"), task("completed", "Report ready.")]))
        await router.dispatch(channel_id, agent, "write the report", "you")
        said = texts(store, channel_id)
        assert any("still working after 0s" in t and "job #1" in t for t in said)
        late = next(i for i, t in enumerate(said) if t.startswith("↳ @coder.box finished job #1"))
        assert "“write the report”" in said[late] and said[late + 1] == "Report ready."
        assert store.job(1)["state"] == "completed"

    @pytest.mark.asyncio
    async def test_a_restarted_agent_is_a_lost_job(self, board, monkeypatch):
        store, router, channel_id, agent = board
        use(monkeypatch, Agent([TaskNotFoundError("Task not found")]))
        await router.dispatch(channel_id, agent, "go", "you")
        assert store.job(1)["state"] == "lost"
        assert "is gone" in texts(store, channel_id)[-1]

    @pytest.mark.asyncio
    async def test_followed_too_long_it_stops_without_cancelling(self, board, monkeypatch):
        store, router, channel_id, agent = board
        store.update_settings({"job_follow_hours": 0})
        scripted = Agent([task("working", "x")] * 3)
        use(monkeypatch, scripted)
        await router.dispatch(channel_id, agent, "go", "you")
        assert store.job(1)["state"] == "expired"
        assert "was not cancelled" in texts(store, channel_id)[-1]
        assert "cancel" not in scripted.calls

    @pytest.mark.asyncio
    async def test_an_unreachable_agent_in_the_background_is_retried(self, board, monkeypatch):
        store, router, channel_id, agent = board
        use(monkeypatch, Agent([task("working", "x"), ConnectionError("refused"),
                                task("completed", "Back and done.")]))
        await router.dispatch(channel_id, agent, "go", "you")
        assert store.job(1)["state"] == "completed"
        assert "Back and done." in texts(store, channel_id)

    @pytest.mark.asyncio
    async def test_stop_marks_the_job_stopped(self, board, monkeypatch):
        store, router, channel_id, agent = board
        store.update_settings({"job_poll_seconds": 60})
        use(monkeypatch, Agent([task("working", "x")] * 10))
        running = asyncio.ensure_future(router.dispatch(channel_id, agent, "go", "you"))
        router._tasks.setdefault(channel_id, set()).add(running)
        await asyncio.sleep(1.5)
        router.halt(channel_id, True)
        with pytest.raises(asyncio.CancelledError):
            await running
        assert store.job(1)["state"] == "stopped"


class TestCheckAndCancel:
    @pytest.mark.asyncio
    async def test_check_now_polls_at_once(self, board, monkeypatch):
        store, router, channel_id, agent = board
        store.update_settings({"job_poll_seconds": 60})
        # The 0 s budget sends it to the background before its first poll; that
        # poll, woken by Check now, finds it done.
        scripted = Agent([task("completed", "Done early.")])
        use(monkeypatch, scripted)
        running = asyncio.ensure_future(router.dispatch(channel_id, agent, "go", "you"))
        await asyncio.sleep(1.5)                       # now in the 60 s background wait
        polls = scripted.calls.count("poll")
        assert router.check_job(1)["followed"] is True
        await asyncio.wait_for(running, timeout=5)     # not 60 s
        assert scripted.calls.count("poll") > polls
        assert store.job(1)["state"] == "completed"

    @pytest.mark.asyncio
    async def test_cancel_asks_the_agent_and_says_so(self, board, monkeypatch):
        store, router, channel_id, agent = board
        store.update_settings({"job_poll_seconds": 60})
        scripted = Agent([task("working", "x")])
        use(monkeypatch, scripted)
        running = asyncio.ensure_future(router.dispatch(channel_id, agent, "go", "you"))
        await asyncio.sleep(1.5)
        await router.cancel_job(1)
        await asyncio.wait_for(running, timeout=5)
        assert "cancel" in scripted.calls
        assert store.job(1)["state"] == "canceled"
        assert "job #1 was cancelled" in texts(store, channel_id)[-1]

    @pytest.mark.asyncio
    async def test_a_finished_job_cannot_be_cancelled(self, board, monkeypatch):
        store, router, channel_id, agent = board
        store.update_settings({"agent_timeout_seconds": 60})
        use(monkeypatch, Agent([task("completed", "ok")]))
        await router.dispatch(channel_id, agent, "go", "you")
        with pytest.raises(ValueError, match="already completed"):
            await router.cancel_job(1)


class TestResume:
    @pytest.mark.asyncio
    async def test_a_restarted_board_follows_open_jobs_without_resubmitting(
            self, board, monkeypatch):
        store, router, channel_id, agent = board
        job = store.add_job(channel_id, agent, "task-1", "ctx", None, "long one", "you", 0)
        store.update_job(job["id"], state="background")
        scripted = Agent([task("completed", "Finished while you were away.")])
        use(monkeypatch, scripted)
        fresh = ChannelRouter(store, EventBus())       # a new board process
        assert fresh.resume_jobs() == 1
        await asyncio.gather(*fresh._tasks[channel_id])
        assert "submit" not in scripted.calls
        said = texts(store, channel_id)
        assert any(t.startswith("↳ @coder.box finished job #1") for t in said)
        assert "Finished while you were away." in said
        assert store.job(job["id"])["state"] == "completed"

    def test_a_job_whose_agent_is_gone_is_lost(self, board):
        store, router, channel_id, agent = board
        job = store.add_job(channel_id, agent, "task-1", "ctx", None, "x", "you", 0)
        store._write("UPDATE jobs SET agent_id = NULL WHERE id = ?", (job["id"],))
        assert router.resume_jobs() == 0
        assert store.job(job["id"])["state"] == "lost"


class TestRoutes:
    def test_list_check_and_cancel(self, tmp_path):
        plane = ControlPlane(db_path=str(tmp_path / "p.db"), token="t0ken")
        machine = plane.store.add_machine("box", "h")
        agent = plane.store.upsert_agent(machine["id"], {"name": "coder", "url": "http://c/"})
        channel = plane.store.add_channel("dev")
        done = plane.store.add_job(channel["id"], plane.store.agent(agent["id"]), "t", "c",
                                   None, "old job", "you", 0)
        plane.store.update_job(done["id"], state="completed")
        client = TestClient(plane.app)
        listed = client.get(f"/api/channels/{channel['id']}/jobs", headers=AUTH).json()["jobs"]
        assert listed[0]["request"] == "old job" and listed[0]["followed"] is False
        assert client.post(f"/api/jobs/{done['id']}/check", headers=AUTH).status_code == 200
        assert client.post(f"/api/jobs/{done['id']}/cancel", headers=AUTH).status_code == 400
        assert client.post("/api/jobs/999/check", headers=AUTH).status_code == 404


class TestAgentSideCancel:
    @pytest.mark.asyncio
    async def test_the_executor_marks_the_task_cancelled(self, monkeypatch):
        import declarative_agent_sdk.transports.a2a.base_executor as executor_mod
        seen = {}

        class Updater:
            def __init__(self, queue, task_id, context_id):
                seen.update(task_id=task_id, context_id=context_id)

            async def cancel(self, message=None):
                seen["cancelled"] = True

        class Executor(executor_mod.BaseExecutor):
            async def _execute_implementation(self, *args, **kwargs):
                pass

        monkeypatch.setattr(executor_mod, "TaskUpdater", Updater)
        context = SimpleNamespace(task_id="t1", context_id="c1")
        await Executor().cancel(context, object())
        assert seen == {"task_id": "t1", "context_id": "c1", "cancelled": True}


def test_the_board_resumes_jobs_when_it_starts(tmp_path):
    """AC-SERVER-16: the app's lifespan asks the router to follow open jobs again."""
    plane = ControlPlane(db_path=str(tmp_path / "p.db"), token="t0ken")
    calls = []
    plane.router.resume_jobs = lambda: calls.append("resumed") or 0
    with TestClient(plane.app) as client:
        assert client.get("/healthz").status_code == 200
    assert calls == ["resumed"]
