"""
Which code this process is running: the SDK version and, where it can be
known, the commit it was built from and whether it carried uncommitted changes.

The version alone says little: pyproject pins it, so every wheel built from a
working tree is "0.9.3" whether or not it has today's changes. Three sources,
in order:

  - ``_build_info.py`` at the package root, written into a working-tree wheel
    by the board just before it builds it (agent_board/machines.py);
  - pip's ``direct_url.json``, which records the commit of a git install;
  - the git checkout this module sits in, for a process run from source (the
    board itself, or an agent started from the repository).

Nothing here may fail: an unknown answer is an empty field, never an error.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Optional

from declarative_agent_sdk.__version__ import __version__

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
STAMP_FILE = "_build_info.py"
DIST_NAME = "declarative-agent-sdk"


def _git(root: Path, *args: str) -> Optional[str]:
    try:
        proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                              timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.decode("utf-8", "replace") if proc.returncode == 0 else None


def source_info(root: Path = PACKAGE_ROOT) -> Dict[str, Any]:
    """
    The checkout at ``root``: its commit, whether it has changes, and a short
    fingerprint of those changes (tracked diffs plus untracked files), so two
    builds from one commit with different edits can be told apart. Empty when
    ``root`` is not a git checkout or git is missing.
    """
    commit = (_git(root, "rev-parse", "HEAD") or "").strip()
    if not commit:
        return {}
    info: Dict[str, Any] = {"commit": commit, "dirty": False, "changes": ""}
    diff = _git(root, "diff", "HEAD", "--binary") or ""
    untracked = [line for line in (_git(root, "ls-files", "--others", "--exclude-standard")
                                   or "").splitlines() if line.strip()]
    if diff or untracked:
        digest = hashlib.sha256(diff.encode("utf-8", "replace"))
        for name in sorted(untracked):
            digest.update(name.encode())
            try:
                digest.update((root / name).read_bytes())
            except OSError:
                pass
        info.update(dirty=True, changes=digest.hexdigest()[:8])
    branch = (_git(root, "rev-parse", "--abbrev-ref", "HEAD") or "").strip()
    if branch and branch != "HEAD":
        info["branch"] = branch
    return info


def stamp(root: Path = PACKAGE_ROOT) -> Path:
    """Write ``_build_info.py`` for a wheel about to be built from ``root``."""
    info = {"source": "wheel", **source_info(root),
            "built": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    path = root / STAMP_FILE
    path.write_text('"""Written by the board when it built this wheel; not in git."""\n'
                    f"BUILD = {json.dumps(info, sort_keys=True)}\n", encoding="utf-8")
    return path


def _from_stamp() -> Dict[str, Any]:
    try:
        from declarative_agent_sdk import _build_info  # type: ignore[attr-defined]
    except Exception:                                  # noqa: BLE001
        return {}
    build = getattr(_build_info, "BUILD", None)
    return dict(build) if isinstance(build, dict) else {}


def _from_pip() -> Dict[str, Any]:
    try:
        from importlib.metadata import distribution
        raw = distribution(DIST_NAME).read_text("direct_url.json") or ""
        data = json.loads(raw) if raw else {}
    except Exception:                                  # noqa: BLE001
        return {}
    vcs = data.get("vcs_info") or {}
    if not vcs.get("commit_id"):
        return {}
    info = {"source": "git", "commit": vcs["commit_id"], "dirty": False, "changes": ""}
    if vcs.get("requested_revision"):
        info["branch"] = vcs["requested_revision"]
    return info


@lru_cache(maxsize=1)
def build_info() -> Dict[str, Any]:
    """This process's code, read once: what was loaded at start is what runs."""
    info = _from_stamp() or _from_pip()
    if not info:
        info = source_info()
        if info:
            info["source"] = "source"
    return {"version": __version__, **info}


def label(info: Optional[Dict[str, Any]] = None) -> str:
    """'0.9.3 · c7366f7 +changes 1a2b3c4d' — short enough for a table cell."""
    info = build_info() if info is None else info
    text = str(info.get("version") or "?")
    if info.get("commit"):
        text += f" · {str(info['commit'])[:7]}"
        if info.get("dirty"):
            text += f" +changes {info.get('changes') or ''}".rstrip()
    return text
