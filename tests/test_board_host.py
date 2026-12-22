"""
--host is both where the board listens and what agents are told to call back
on: an IP or a name that resolves to an address of this machine, never "every
interface"; and a board on 127.0.0.1 refuses to set up an agent elsewhere.
"""

import socket

import pytest
from starlette.testclient import TestClient

import declarative_agent_sdk.agent_board.server as server_module
from declarative_agent_sdk.agent_board import board_host
from declarative_agent_sdk.agent_board.server import ControlPlane

AUTH = {"Authorization": "Bearer t0ken"}


class TestHost:
    @pytest.mark.parametrize("host", ["0.0.0.0", "::", "", "[::]"])
    def test_every_interface_is_refused_at_once(self, tmp_path, host):
        with pytest.raises(ValueError, match="every interface"):
            ControlPlane(db_path=str(tmp_path / "a.db"), token="t", host=host)

    def test_agents_get_the_host_as_typed(self, tmp_path):
        named = ControlPlane(db_path=str(tmp_path / "a.db"), token="t",
                             host="board.tail1234.ts.net", port=8900)
        assert named.agent_env("coder")["AGENT_BOARD_URL"] == \
            "http://board.tail1234.ts.net:8900"
        ip = ControlPlane(db_path=str(tmp_path / "b.db"), token="t", host="100.64.0.7")
        assert ip.public_url == "http://100.64.0.7:8900"
        assert board_host.board_url("fd7a::1", 8900) == "http://[fd7a::1]:8900"

    def test_loopback_and_names_resolve_to_this_machine(self):
        assert board_host.resolve_bind("127.0.0.1") == "127.0.0.1"
        assert board_host.resolve_bind("localhost") in ("127.0.0.1", "::1")

    def test_a_name_resolving_elsewhere_is_refused_with_the_choices(self, monkeypatch):
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.9", 0))])
        monkeypatch.setattr(board_host, "local_addresses",
                            lambda: [("100.100.133.22", "utun4"), ("192.168.1.20", "en0")])
        with pytest.raises(board_host.BoardHostError) as caught:
            board_host.resolve_bind("proxy.example.com")
        message = str(caught.value)
        assert "203.0.113.9" in message and "not an address of this machine" in message
        assert "100.100.133.22 (utun4)" in message

    def test_a_name_that_does_not_resolve_says_so(self, monkeypatch):
        def fail(*a, **k):
            raise socket.gaierror("nodename nor servname provided")
        monkeypatch.setattr(socket, "getaddrinfo", fail)
        with pytest.raises(board_host.BoardHostError, match="does not resolve"):
            board_host.resolve_bind("typo.example")

    def test_ipv4_is_preferred_for_a_name_with_both(self, monkeypatch):
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 0, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))])
        assert board_host.resolve_bind("both.example") == "127.0.0.1"

    def test_run_refuses_a_host_it_cannot_listen_on(self, tmp_path, monkeypatch):
        def refuse(host):
            raise board_host.BoardHostError("--host x resolves to 203.0.113.9")
        monkeypatch.setattr(board_host, "resolve_bind", refuse)
        plane = ControlPlane(db_path=str(tmp_path / "a.db"), token="t", host="x")
        with pytest.raises(RuntimeError, match="203.0.113.9"):
            plane.run()


class TestRemoteAgentsNeedAReachableBoard:
    @pytest.fixture
    def plane(self, tmp_path, monkeypatch):
        monkeypatch.setattr(server_module, "running_from_checkout", lambda: False)
        return ControlPlane(db_path=str(tmp_path / "a.db"), token="t0ken")   # 127.0.0.1

    def test_creating_on_another_machine_is_refused(self, plane, monkeypatch):
        machine = plane.store.add_machine("gpu", "100.107.201.102")
        called = []
        monkeypatch.setattr(plane.driver, "create_agent",
                            lambda *a, **k: called.append(k) or {"ready": True})
        response = TestClient(plane.app).post(
            "/api/agents", json={"machine_id": machine["id"], "name": "coder"},
            headers=AUTH)
        assert response.status_code == 400
        assert "cannot reach" in response.json()["error"] and "--host" in response.json()["error"]
        assert not called

    def test_this_machine_is_fine(self, plane):
        here = plane.store.add_machine("here", "localhost", is_local=True)
        assert plane.unreachable_from(here) == ""

    def test_a_reachable_board_is_fine_anywhere(self, tmp_path):
        plane = ControlPlane(db_path=str(tmp_path / "b.db"), token="t", host="100.100.133.22")
        machine = plane.store.add_machine("gpu", "100.107.201.102")
        assert plane.unreachable_from(machine) == ""
