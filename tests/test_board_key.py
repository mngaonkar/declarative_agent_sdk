"""
The board's SSH public key, for authorizing it on a machine (AC-MACH-17, AC-UI-MACH-3).

The Machines page copies it; the board reads it from the identity files its own
ssh would offer (``ssh -G``), and only ever the ``.pub`` half.
"""

import subprocess
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from declarative_agent_sdk.agent_board import machines
from declarative_agent_sdk.agent_board.server import ControlPlane

AUTH = {"Authorization": "Bearer t0ken"}
ROOT = Path(__file__).resolve().parents[1]
# Public-key shaped text; not a real key.
PUBLIC = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeFakeFakeFakeFakeFakeFakeFakeFakeFake agent-board@test"


def _ssh_g(*files):
    """A fake ``ssh -G`` result listing these identity files."""
    out = "user someone\nport 22\n" + "".join(f"identityfile {f}\n" for f in files)
    return subprocess.CompletedProcess(["ssh", "-G"], 0, stdout=out, stderr="")


class _Keys:
    """A folder of identity files that a fake ``ssh -G`` points at."""

    def __init__(self, folder: Path, monkeypatch) -> None:
        self.folder, self._monkeypatch = folder, monkeypatch
        self.use("id_ed25519")

    def use(self, *names: str) -> None:
        files = [str(self.folder / n) for n in names]
        self._monkeypatch.setattr(machines.subprocess, "run", lambda *a, **k: _ssh_g(*files))

    def __truediv__(self, name: str) -> Path:
        return self.folder / name


@pytest.fixture
def keys(tmp_path, monkeypatch) -> _Keys:
    return _Keys(tmp_path, monkeypatch)


class TestBoardPublicKey:
    def test_reads_the_pub_beside_the_identity_ssh_offers(self, keys):
        (keys / "id_ed25519.pub").write_text(PUBLIC + "\n")
        info = machines.board_public_key()
        assert info["key"] == PUBLIC
        assert info["path"] == str(keys / "id_ed25519.pub")
        assert info["comment"] == "agent-board@test"

    def test_takes_the_first_identity_that_has_a_pub(self, keys):
        keys.use("id_rsa", "id_ed25519")
        (keys / "id_ed25519.pub").write_text(PUBLIC)
        assert machines.board_public_key()["path"].endswith("id_ed25519.pub")

    def test_never_opens_the_private_key(self, keys, monkeypatch):
        (keys / "id_ed25519").write_text("PRIVATE")
        (keys / "id_ed25519.pub").write_text(PUBLIC)
        opened = []
        real = Path.read_text
        monkeypatch.setattr(Path, "read_text",
                            lambda self, *a, **k: opened.append(self.name) or real(self, *a, **k))
        machines.board_public_key()
        assert opened == ["id_ed25519.pub"]

    def test_a_pub_that_is_not_a_key_is_skipped(self, keys):
        keys.use("id_rsa", "id_ed25519")
        (keys / "id_rsa.pub").write_text("not a key")
        (keys / "id_ed25519.pub").write_text(PUBLIC)
        assert machines.board_public_key()["key"] == PUBLIC

    def test_no_key_says_where_it_looked_and_how_to_make_one(self, keys):
        info = machines.board_public_key()
        assert info["key"] == ""
        assert info["tried"] == [str(keys / "id_ed25519.pub")]
        assert "ssh-keygen" in info["hint"]

    def test_no_ssh_means_no_key_not_a_crash(self, monkeypatch):
        def missing(*a, **k):
            raise FileNotFoundError("ssh")
        monkeypatch.setattr(machines.subprocess, "run", missing)
        assert machines.board_public_key()["key"] == ""

    def test_the_real_ssh_g_lists_identity_files(self):
        # The parsing matches what ssh actually prints.
        assert machines._identity_files(), "ssh -G printed no identityfile lines"


class TestRoute:
    @pytest.fixture
    def client(self, tmp_path):
        return TestClient(ControlPlane(db_path=str(tmp_path / "k.db"), token="t0ken").app)

    def test_answers_the_key(self, client, keys):
        (keys / "id_ed25519.pub").write_text(PUBLIC)
        got = client.get("/api/board-key", headers=AUTH)
        assert got.status_code == 200
        assert got.json()["key"] == PUBLIC

    def test_needs_the_token(self, client, keys):
        assert client.get("/api/board-key").status_code == 401


class TestMachinesPage:
    def test_the_machines_page_has_the_copy_button(self):
        page = (ROOT / "agent_board/static/index.html").read_text()
        assert 'id="copy-board-key"' in page

    def test_the_button_asks_the_route_and_has_a_fallback(self):
        script = (ROOT / "agent_board/static/app.js").read_text()
        assert "'/api/board-key'" in script
        assert "execCommand('copy')" in script     # plain-http boards
