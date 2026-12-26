"""
Files a person attaches on the board, for agents to use as input
(BOARD-UPLOAD-1..4).

The board stores them and serves them at <board>/files/<id>/<name>, the shape
of an agent's own file links, so agents read them with read_shared and save
them with write_link, and the page shows them as chips.
"""

import httpx
import pytest
from starlette.testclient import TestClient

from declarative_agent_sdk.agent_board import uploads
from declarative_agent_sdk.agent_board.server import ControlPlane

AUTH = {"Authorization": "Bearer t0ken"}
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100


@pytest.fixture
def plane(tmp_path) -> ControlPlane:
    plane = ControlPlane(db_path=str(tmp_path / "u.db"), token="t0ken")
    plane.store.add_channel("dev", "")
    return plane


@pytest.fixture
def client(plane) -> TestClient:
    return TestClient(plane.app)


def _channel(plane):
    return plane.store.channel_by_name("dev")["id"]


def _upload(client, plane, name="photo.png", data=PNG, kind="image/png", headers=None):
    return client.post(
        f"/api/channels/{_channel(plane)}/uploads", content=data,
        headers={**AUTH, "X-Filename": name, "Content-Type": kind, **(headers or {})})


def _path(url):
    return "/" + url.split("/", 3)[3]


class TestUpload:
    def test_the_answer_is_a_file_link_on_the_board(self, client, plane):
        answer = _upload(client, plane).json()
        assert answer["url"].startswith(plane.public_url.rstrip("/") + "/files/")
        assert answer["url"].endswith("/photo.png")
        assert answer["kind"] == "image/png" and answer["size"] == len(PNG)

    def test_the_link_serves_the_bytes_with_the_token(self, client, plane):
        url = _upload(client, plane).json()["url"]
        got = client.get(_path(url), headers=AUTH)
        assert got.status_code == 200
        assert got.content == PNG
        assert got.headers["content-type"] == "image/png"
        assert got.headers["x-content-type-options"] == "nosniff"

    def test_without_the_token_it_is_refused(self, client, plane):
        url = _upload(client, plane).json()["url"]
        assert client.get(_path(url)).status_code == 401

    def test_uploading_needs_the_token(self, client, plane):
        answer = client.post(f"/api/channels/{_channel(plane)}/uploads", content=PNG,
                             headers={"X-Filename": "a.png"})
        assert answer.status_code == 401

    def test_the_name_is_made_safe(self, client, plane):
        answer = _upload(client, plane, name="..%2F..%2Fetc%2Fmy%20report%20(v2).pdf",
                         kind="application/pdf").json()
        assert answer["name"] == "my-report-v2.pdf"

    def test_an_active_type_is_served_as_text(self, client, plane):
        """HTML on the board's origin would run as the board's own page."""
        url = _upload(client, plane, name="page.html", data=b"<script>x()</script>",
                      kind="text/html").json()["url"]
        got = client.get(_path(url), headers=AUTH)
        assert got.headers["content-type"].startswith("text/plain")
        assert "sandbox" in got.headers["content-security-policy"]

    def test_an_oversized_file_is_refused(self, client, plane, monkeypatch):
        monkeypatch.setattr(uploads, "MAX_BYTES", 50)
        answer = _upload(client, plane, data=b"x" * 51)
        assert answer.status_code == 400
        assert "limit" in answer.json()["error"]

    def test_an_empty_file_is_refused(self, client, plane):
        assert _upload(client, plane, data=b"").status_code == 400

    def test_an_unknown_channel_is_refused(self, client, plane):
        answer = client.post("/api/channels/999/uploads", content=PNG,
                             headers={**AUTH, "X-Filename": "a.png"})
        assert answer.status_code == 404

    def test_a_wrong_name_for_the_id_is_not_found(self, client, plane):
        url = _upload(client, plane).json()["url"]
        assert client.get(_path(url).rsplit("/", 1)[0] + "/other.png",
                          headers=AUTH).status_code == 404

    def test_the_type_is_guessed_when_the_browser_gives_none(self, client, plane):
        answer = _upload(client, plane, name="notes.md", data=b"# hi",
                         kind="application/octet-stream").json()
        assert answer["kind"] == "text/markdown"

    def test_deleting_the_channel_deletes_its_files(self, client, plane):
        answer = _upload(client, plane).json()
        folder = plane.store.uploads_dir / answer["id"]
        assert folder.is_dir()
        assert client.delete(f"/api/channels/{_channel(plane)}", headers=AUTH).status_code == 200
        assert not folder.exists()
        assert plane.store.upload(answer["id"]) is None

    def test_state_names_the_boards_address(self, client, plane):
        """The page shows links on it as chips."""
        assert client.get("/api/state", headers=AUTH).json()["board_url"] == plane.public_url


class TestRelay:
    """The page fetches every file link through the relay; attached files too."""

    def test_the_relay_serves_an_attached_file(self, client, plane):
        url = _upload(client, plane).json()["url"]
        got = client.get("/api/files/relay", params={"url": url}, headers=AUTH)
        assert got.status_code == 200 and got.content == PNG
        assert got.headers["x-shared-by"] == "you"

    def test_a_ticket_opens_an_attached_file(self, client, plane):
        url = _upload(client, plane, name="clip.mp4", kind="video/mp4").json()["url"]
        src = client.post("/api/files/ticket", json={"url": url}, headers=AUTH).json()["src"]
        assert client.get(src).status_code == 200

    def test_a_made_up_board_link_is_still_refused(self, client, plane):
        url = plane.public_url.rstrip("/") + "/files/0123456789abcdef/nope.png"
        got = client.get("/api/files/relay", params={"url": url}, headers=AUTH)
        assert got.status_code in (400, 404)


class TestNames:
    @pytest.mark.parametrize("raw,safe", [
        ("photo.png", "photo.png"),
        ("my photo (1).JPG", "my-photo-1.JPG"),
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\me\\scan.pdf", "scan.pdf"),
        (".hidden", "hidden"),
        ("", "file"),
        ("résumé.docx", "resume.docx"),
    ])
    def test_safe_name(self, raw, safe):
        assert uploads.safe_name(raw) == safe

    def test_a_long_name_keeps_its_extension(self):
        name = uploads.safe_name("a" * 300 + ".pdf")
        assert len(name) <= 120 and name.endswith(".pdf")

    def test_path_for_refuses_traversal(self, tmp_path):
        assert uploads.path_for(tmp_path, "../../x", "a.png") is None
        assert uploads.path_for(tmp_path, "0123456789abcdef", "../a.png") is None


class TestPrompt:
    """BOARD-UPLOAD-3: the agent is told what an attached link is, where it is."""

    def test_a_message_with_an_attachment_says_how_to_use_it(self, client, plane):
        url = _upload(client, plane).json()["url"]
        router = plane.router
        prompt = router._prompt_for(_channel(plane), "alice.here", f"make this 3D\n{url}", "you")
        assert "Attached to this message:" in prompt
        assert url in prompt.split("Attached to this message:")[1]
        assert "write_link" in prompt and "read_shared" in prompt

    def test_a_message_without_one_says_nothing_of_it(self, plane):
        prompt = plane.router._prompt_for(_channel(plane), "alice.here", "hello", "you")
        assert "Attached to this message" not in prompt

    def test_an_agents_link_is_not_an_attachment(self, plane):
        prompt = plane.router._prompt_for(
            _channel(plane), "alice.here", "see http://10.0.0.5:8000/files/x.md", "you")
        assert "Attached to this message" not in prompt


class TestAgentTools:
    """read_shared and write_link send the board token to the board, only."""

    def test_the_token_goes_to_the_board(self, monkeypatch):
        from declarative_agent_sdk.tools.builtin import _links
        monkeypatch.setenv("AGENT_BOARD_URL", "http://board:8900")
        monkeypatch.setenv("AGENT_BOARD_TOKEN", "t0ken")
        assert _links.board_headers("http://board:8900/files/0123456789abcdef/a.png") == {
            "Authorization": "Bearer t0ken"}

    @pytest.mark.parametrize("url", [
        "http://agent:8000/files/a.png",               # another agent
        "http://board:8900.evil.com/files/a.png",      # a look-alike host
        "http://board:8900/api/state",                 # not a file link
    ])
    def test_the_token_goes_nowhere_else(self, monkeypatch, url):
        from declarative_agent_sdk.tools.builtin import _links
        monkeypatch.setenv("AGENT_BOARD_URL", "http://board:8900")
        monkeypatch.setenv("AGENT_BOARD_TOKEN", "t0ken")
        assert _links.board_headers(url) == {}

    def test_write_link_saves_an_attached_file(self, monkeypatch, tmp_path):
        from declarative_agent_sdk.tools.builtin import _links
        monkeypatch.setenv("AGENT_BOARD_URL", "http://board:8900")
        monkeypatch.setenv("AGENT_BOARD_TOKEN", "t0ken")
        seen = {}

        def handler(request):
            seen["auth"] = request.headers.get("authorization")
            return httpx.Response(200, content=PNG, headers={"content-type": "image/png"})

        def stream(method, url, **kw):
            kw.pop("timeout", None)
            client = httpx.Client(transport=httpx.MockTransport(handler))
            return client.stream(method, url, **kw)

        monkeypatch.setattr(_links.httpx, "stream", stream)
        data, kind = _links.download("http://board:8900/files/0123456789abcdef/photo.png")
        assert data == PNG and kind == "image/png"
        assert seen["auth"] == "Bearer t0ken"

    def test_read_shared_points_a_binary_file_at_write_link(self, monkeypatch):
        from declarative_agent_sdk.tools.builtin import read_shared as module
        monkeypatch.setenv("AGENT_BOARD_URL", "http://board:8900")
        monkeypatch.setenv("AGENT_BOARD_TOKEN", "t0ken")

        def handler(request):
            assert request.headers.get("authorization") == "Bearer t0ken"
            return httpx.Response(200, content=PNG, headers={"content-type": "image/png"})

        def stream(method, url, **kw):
            kw.pop("timeout", None)
            kw.pop("follow_redirects", None)
            return httpx.Client(transport=httpx.MockTransport(handler)).stream(method, url, **kw)

        monkeypatch.setattr(module.httpx, "stream", stream)
        answer = module.read_shared("http://board:8900/files/0123456789abcdef/photo.png")
        assert "write_link" in answer
