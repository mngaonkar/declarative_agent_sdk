"""
Which code an agent runs (the Agents page's Version column): the build is read
from a stamp in a working-tree wheel, from pip's record of a git install, or
from the checkout itself, and each agent reports it with its context.
"""

import json
import subprocess
from pathlib import Path

import pytest
from starlette.testclient import TestClient

import declarative_agent_sdk.core.build_info as bi


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.email", "t@t")
    git(tmp_path, "config", "user.name", "t")
    (tmp_path / "a.py").write_text("x = 1\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "one")
    return tmp_path


class TestSourceInfo:
    def test_a_clean_checkout_is_its_commit(self, repo):
        info = bi.source_info(repo)
        assert len(info["commit"]) == 40 and info["dirty"] is False and info["changes"] == ""

    def test_different_edits_on_one_commit_are_told_apart(self, repo):
        (repo / "a.py").write_text("x = 2\n")
        first = bi.source_info(repo)
        (repo / "a.py").write_text("x = 3\n")
        second = bi.source_info(repo)
        assert first["dirty"] and second["dirty"]
        assert first["commit"] == second["commit"]
        assert first["changes"] != second["changes"]

    def test_a_new_file_counts_as_a_change(self, repo):
        (repo / "new.py").write_text("y = 1\n")
        assert bi.source_info(repo)["dirty"]

    def test_not_a_checkout_is_empty_not_an_error(self, tmp_path):
        assert bi.source_info(tmp_path) == {}


class TestStampAndLabel:
    def test_the_stamp_records_the_checkout(self, repo):
        (repo / "a.py").write_text("x = 9\n")
        expected = bi.source_info(repo)
        path = bi.stamp(repo)
        build = json.loads(path.read_text().split("BUILD = ", 1)[1])
        assert build["source"] == "wheel" and build["built"]
        assert {k: build[k] for k in ("commit", "dirty", "changes")} == \
            {k: expected[k] for k in ("commit", "dirty", "changes")}

    def test_label(self):
        assert bi.label({"version": "0.9.3"}) == "0.9.3"
        assert bi.label({"version": "0.9.3", "commit": "c7366f7105b7", "dirty": False}) == \
            "0.9.3 · c7366f7"
        assert bi.label({"version": "0.9.3", "commit": "c7366f7105b7", "dirty": True,
                         "changes": "1a2b3c4d"}) == "0.9.3 · c7366f7 +changes 1a2b3c4d"

    def test_a_git_install_is_read_from_pip(self, monkeypatch):
        class Dist:
            def read_text(self, name):
                assert name == "direct_url.json"
                return json.dumps({"url": "https://github.com/x/y",
                                   "vcs_info": {"vcs": "git", "commit_id": "abc123",
                                                "requested_revision": "master"}})

        monkeypatch.setattr("importlib.metadata.distribution", lambda name: Dist())
        assert bi._from_pip() == {"source": "git", "commit": "abc123", "dirty": False,
                                  "changes": "", "branch": "master"}


class TestAgentReport:
    def test_context_reports_the_sdk_build(self, monkeypatch):
        from declarative_agent_sdk.transports.a2a import server as srv

        monkeypatch.setattr(srv, "build_info", lambda: {"version": "9.9.9", "commit": "f00"})

        class Agent:
            name = "a"

        route = srv.AIAgentServer._context_route
        import asyncio
        holder = type("H", (), {"_agent": Agent()})()
        response = asyncio.run(route(holder, None))
        body = json.loads(response.body)
        assert body["sdk"] == {"version": "9.9.9", "commit": "f00"}
        assert body["supported"] is False
