"""
A channel's primary agent (ROUTER-PRIMARY-1/2): a person's message that
mentions no one goes to it; mentions still go only where they point.
"""

import asyncio

import pytest
from starlette.testclient import TestClient

from declarative_agent_sdk.agent_board.router import ChannelRouter, EventBus
from declarative_agent_sdk.agent_board.server import ControlPlane
from declarative_agent_sdk.agent_board.store import Store

AUTH = {"Authorization": "Bearer t0ken"}


@pytest.fixture
def board(tmp_path):
    store = Store(str(tmp_path / "b.db"))
    router = ChannelRouter(store, EventBus())
    machine = store.add_machine("box", "h")
    master = store.upsert_agent(machine["id"], {"name": "master", "url": "http://a"})
    scout = store.upsert_agent(machine["id"], {"name": "scout", "url": "http://b"})
    channel = store.add_channel("dev")
    store.join(channel["id"], master["id"])
    store.join(channel["id"], scout["id"])
    return store, router, channel["id"], master, scout


def record(router, monkeypatch):
    seen = []

    async def fake_dispatch(channel_id, agent, text, sender, **kwargs):
        seen.append(agent["name"])

    monkeypatch.setattr(router, "dispatch", fake_dispatch)
    return seen


class TestRouting:
    @pytest.mark.asyncio
    async def test_no_mention_goes_to_the_primary(self, board, monkeypatch):
        store, router, channel_id, master, _ = board
        store.set_channel_primary(channel_id, master["id"])
        seen = record(router, monkeypatch)
        result = await router.post_human(channel_id, "what is on the agenda?")
        await asyncio.sleep(0)
        assert result["dispatched"] == ["master.box"] and result["primary"] is True
        assert seen == ["master"]

    @pytest.mark.asyncio
    async def test_a_mention_goes_only_where_it_points(self, board, monkeypatch):
        store, router, channel_id, master, _ = board
        store.set_channel_primary(channel_id, master["id"])
        seen = record(router, monkeypatch)
        await router.post_human(channel_id, "@scout look into this")
        await asyncio.sleep(0)
        assert seen == ["scout"]

    @pytest.mark.asyncio
    async def test_without_a_primary_nothing_is_sent(self, board, monkeypatch):
        _, router, channel_id, _, _ = board
        seen = record(router, monkeypatch)
        result = await router.post_human(channel_id, "thinking out loud")
        await asyncio.sleep(0)
        assert result["dispatched"] == [] and seen == []

    @pytest.mark.asyncio
    async def test_a_halted_channel_sends_nothing(self, board, monkeypatch):
        store, router, channel_id, master, _ = board
        store.set_channel_primary(channel_id, master["id"])
        store.set_halted(channel_id, True)
        seen = record(router, monkeypatch)
        result = await router.post_human(channel_id, "hello?")
        await asyncio.sleep(0)
        assert result["dispatched"] == [] and seen == []

    @pytest.mark.asyncio
    async def test_an_agents_reply_without_a_mention_is_not_sent_to_the_primary(
            self, board, monkeypatch):
        """Only people's messages: two agents must not bounce unaddressed replies."""
        store, router, channel_id, master, _ = board
        store.set_channel_primary(channel_id, master["id"])
        seen = record(router, monkeypatch)
        relayed = await router.relay(channel_id, "scout.box", "done, results above")
        await asyncio.sleep(0)
        assert relayed == [] and seen == []


class TestStore:
    def test_only_a_member_can_be_primary(self, board, tmp_path):
        store, _, channel_id, _, _ = board
        outsider = store.upsert_agent(store.machines()[0]["id"], {"name": "outsider"})
        with pytest.raises(ValueError, match="only a member"):
            store.set_channel_primary(channel_id, outsider["id"])

    def test_leaving_clears_it(self, board):
        store, _, channel_id, master, _ = board
        store.set_channel_primary(channel_id, master["id"])
        store.leave(channel_id, master["id"])
        assert store.channel(channel_id)["primary_agent_id"] is None

    def test_clearing(self, board):
        store, _, channel_id, master, _ = board
        store.set_channel_primary(channel_id, master["id"])
        store.set_channel_primary(channel_id, None)
        assert store.channel(channel_id)["primary_agent_id"] is None


class TestPrompt:
    def test_the_primary_is_told(self, board):
        store, router, channel_id, master, _ = board
        store.set_channel_primary(channel_id, master["id"])
        assert "You are this channel's primary agent" in router._roster_block(channel_id, "master.box")

    def test_the_others_are_told_who_it_is(self, board):
        store, router, channel_id, master, _ = board
        store.set_channel_primary(channel_id, master["id"])
        assert "@master.box is this channel's primary agent" in router._roster_block(
            channel_id, "scout.box")

    def test_no_primary_no_line(self, board):
        _, router, channel_id, _, _ = board
        assert "primary" not in router._roster_block(channel_id, "scout.box")


class TestRoute:
    def test_set_and_clear_with_a_note_in_the_channel(self, tmp_path):
        plane = ControlPlane(db_path=str(tmp_path / "p.db"), token="t0ken")
        machine = plane.store.add_machine("box", "h")
        master = plane.store.upsert_agent(machine["id"], {"name": "master"})
        channel = plane.store.add_channel("dev")
        plane.store.join(channel["id"], master["id"])
        client = TestClient(plane.app)
        reply = client.put(f"/api/channels/{channel['id']}/primary",
                           json={"agent_id": master["id"]}, headers=AUTH)
        assert reply.status_code == 200
        assert plane.store.channel(channel["id"])["primary_agent_id"] == master["id"]
        assert "Primary agent: @master.box" in plane.store.messages(channel["id"])[-1]["text"]
        client.put(f"/api/channels/{channel['id']}/primary", json={"agent_id": None},
                   headers=AUTH)
        assert plane.store.channel(channel["id"])["primary_agent_id"] is None
        assert "No primary agent" in plane.store.messages(channel["id"])[-1]["text"]

    def test_a_non_member_is_refused(self, tmp_path):
        plane = ControlPlane(db_path=str(tmp_path / "p.db"), token="t0ken")
        machine = plane.store.add_machine("box", "h")
        outsider = plane.store.upsert_agent(machine["id"], {"name": "outsider"})
        channel = plane.store.add_channel("dev")
        reply = TestClient(plane.app).put(f"/api/channels/{channel['id']}/primary",
                                          json={"agent_id": outsider["id"]}, headers=AUTH)
        assert reply.status_code == 400
