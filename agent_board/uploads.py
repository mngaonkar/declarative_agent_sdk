"""
Files a person attaches to a channel, for agents to use as input.

The board keeps the bytes under ``uploads/<id>/<name>`` beside its database
and serves them at ``<board>/files/<id>/<name>``. That is the same shape as an
agent's own file links (``<agent>/files/<path>``), on purpose: agents already
read those with read_shared and save them with write_link, and the board's
page already shows them as chips with previews. Nothing new to learn on
either side; the only difference is that the board's links need its token,
which every agent it created already holds (AGENT_BOARD_TOKEN).
"""

from __future__ import annotations

import mimetypes
import re
import secrets
import shutil
import unicodedata
from pathlib import Path
from typing import Optional

# Agents save a link with write_link, which refuses anything over 25 MB; an
# upload it could not fetch would be a file no agent can use.
MAX_BYTES = 25 * 1024 * 1024

# Types a browser would run if it opened the file on the board's own origin.
# They are served as plain text: still readable by an agent (read_shared reads
# text/*), never executed as a page of the board.
_ACTIVE = ("text/html", "application/xhtml+xml", "image/svg+xml",
           "text/javascript", "application/javascript", "text/xml",
           "application/xml")

_ID = re.compile(r"^[0-9a-f]{16}$")


def new_id() -> str:
    return secrets.token_hex(8)


def valid_id(upload_id: str) -> bool:
    return bool(_ID.match(upload_id or ""))


def safe_name(name: str) -> str:
    """
    A file name that is one path segment and reads the same in a link.

    Keeps letters, digits, dot, dash and underscore; anything else becomes
    '-'. No leading dot (agents' link checks refuse hidden files), and never
    empty.
    """
    base = Path(str(name or "").replace("\\", "/")).name
    base = unicodedata.normalize("NFKD", base).encode("ascii", "ignore").decode()
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", base)
    base = re.sub(r"-+\.", ".", base).strip("-.")       # "report (v2).pdf" → report-v2.pdf
    stem, dot, ext = base.rpartition(".")
    if dot and len(base) > 120:
        base = stem[: 120 - len(ext) - 1] + "." + ext
    return base[:120] or "file"


def kind_for(name: str, declared: str = "") -> str:
    """The content type to record: the browser's, else guessed from the name."""
    declared = (declared or "").split(";")[0].strip().lower()
    if declared and declared != "application/octet-stream" and "/" in declared:
        return declared
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def served_type(kind: str) -> str:
    """What to send as Content-Type: active types as plain text."""
    kind = (kind or "").lower()
    if kind.startswith(_ACTIVE):
        return "text/plain; charset=utf-8"
    if kind.startswith("text/") and "charset" not in kind:
        return f"{kind}; charset=utf-8"
    return kind or "application/octet-stream"


def path_for(root: Path, upload_id: str, name: str) -> Optional[Path]:
    """The stored file for this id and name, or None if it is not there."""
    if not valid_id(upload_id) or safe_name(name) != name:
        return None
    path = root / upload_id / name
    return path if path.is_file() else None


def save(root: Path, upload_id: str, name: str, data: bytes) -> Path:
    folder = root / upload_id
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(data)
    return path


def remove(root: Path, upload_id: str) -> None:
    if valid_id(upload_id):
        shutil.rmtree(root / upload_id, ignore_errors=True)


def link(board_url: str, upload_id: str, name: str) -> str:
    return f"{board_url.rstrip('/')}/files/{upload_id}/{name}"
