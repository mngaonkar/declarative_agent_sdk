"""
A self-contained install (DEPLOY-INST-15) and the macOS firewall (DEPLOY-INST-16).

These run the installer's own shell functions, cut out of
packaging/deploy/install.sh, against fake runtime folders and fake firewall
listings — the real thing needs uv downloads and a Mac with its firewall on.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "packaging" / "deploy" / "install.sh"


def function(name: str, indent: str = "") -> str:
    text = SCRIPT.read_text(encoding="utf-8")
    match = re.search(rf"^{indent}{name}\(\) {{\n.*?^{indent}}}\n", text, re.M | re.S)
    assert match, f"{name} not found in install.sh"
    return match.group(0)


def bash(script: str, **env) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", "set -euo pipefail\n" + script],
                          capture_output=True, text=True, env={"PATH": "/usr/bin:/bin", **env})


class TestRuntimePython:
    def pick(self, tmp_path: Path, builds) -> str:
        for build in builds:
            exe = tmp_path / build / "bin" / "python3.14"
            exe.parent.mkdir(parents=True)
            exe.write_text("")
        out = bash(function("stable_python_in") + f'stable_python_in "{tmp_path}"\necho "exit=$?"',
                   PYTHON_VERSION="3.14")
        assert out.returncode == 0, out.stderr
        lines = out.stdout.splitlines()
        assert lines[-1] == "exit=0"
        return lines[-2].replace(str(tmp_path) + "/", "") if len(lines) > 1 else ""

    def test_the_newest_stable_build_wins(self, tmp_path):
        assert self.pick(tmp_path, [
            "cpython-3.14.4-macos-x86_64-none",
            "cpython-3.14.10-macos-x86_64-none",        # 10 > 4: version order
            "cpython-3.14.10+freethreaded-macos-x86_64-none",
            "cpython-3.14.11rc1-macos-x86_64-none",
        ]) == "cpython-3.14.10-macos-x86_64-none/bin/python3.14"

    def test_a_pre_release_alone_is_not_used(self, tmp_path):
        """uv 0.7 installs 3.14.0a6, which crashed the install; the script asks for a newer uv."""
        assert self.pick(tmp_path, ["cpython-3.14.0a6-macos-aarch64-none"]) == ""

    def test_nothing_installed_is_an_empty_answer_not_a_crash(self, tmp_path):
        """Under set -euo pipefail, grep finding nothing used to end the script silently."""
        assert self.pick(tmp_path, []) == ""


# `socketfilterfw --listapps` as macOS prints it: recent versions (this Mac)
# and older ones (the iMac, two spaces and spaced parentheses).
LISTING = """Total number of apps = 4
1 : /Applications/Claude.app/Contents/MacOS/Claude
             (Allow incoming connections)
2 : /Applications/Visual Studio Code.app/Contents/Frameworks/Code Helper.app
             (Allow incoming connections)
30 :  /Users/mahadev/.declarative-agent/imac/python/cpython-3.14.10-macos-x86_64-none/bin/python3.14
 \t ( Allow incoming connections )
31 : /Users/mahadev/blocked/python3.14
             (Block incoming connections)
"""


class TestFirewallList:
    @pytest.mark.parametrize("path, allowed", [
        ("/Applications/Claude.app/Contents/MacOS/Claude", True),
        ("/Applications/Visual Studio Code.app/Contents/Frameworks/Code Helper.app", True),
        ("/Users/mahadev/.declarative-agent/imac/python/cpython-3.14.10-macos-x86_64-none"
         "/bin/python3.14", True),
        ("/Users/mahadev/blocked/python3.14", False),      # listed, but blocked
        ("/usr/bin/true", False),                           # never listed
        ("/Applications/Claude.app", False),                # a prefix is not a match
    ])
    def test_only_a_listed_and_allowed_program_counts(self, tmp_path, path, allowed):
        listing = tmp_path / "listapps.txt"
        listing.write_text(LISTING)
        fake = tmp_path / "socketfilterfw"
        fake.write_text(f'#!/bin/bash\ncat "{listing}"\n')
        fake.chmod(0o755)
        out = bash(f'FW="{fake}"\n' + function("fw_allows", "  ")
                   + 'if fw_allows "$1"; then echo yes; else echo no; fi'.replace(
                       "$1", path))
        assert out.returncode == 0, out.stderr
        assert out.stdout.strip() == ("yes" if allowed else "no")


def test_the_result_names_the_runtime_and_any_warnings():
    text = SCRIPT.read_text(encoding="utf-8")
    assert '"python":"$(json_escape "$RUNTIME_PY")"' in text
    assert '"warnings":$warnings_json}' in text


class TestOwnUv:
    """The script runs only its own pinned uv, never the machine's."""

    def fake_uv(self, tmp_path: Path, version: str) -> Path:
        uv = tmp_path / "root" / ".uv" / "bin" / "uv"
        uv.parent.mkdir(parents=True)
        uv.write_text(f'#!/bin/bash\n[ "$1" = --version ] && echo "uv {version}" && exit 0\n'
                      'echo "args=$* config=$UV_NO_CONFIG cache=$UV_CACHE_DIR venv=${VIRTUAL_ENV:-none}"\n')
        uv.chmod(0o755)
        return uv

    def run(self, tmp_path: Path, script: str, **env) -> subprocess.CompletedProcess:
        text = SCRIPT.read_text(encoding="utf-8")
        pinned = re.search(r'^UV_VERSION="([^"]+)"', text, re.M).group(1)
        helpers = "info() { echo \"$*\" >&2; }\ndie() { echo \"error: $*\" >&2; exit 1; }\n"
        return bash(helpers + f'UV_VERSION="{pinned}"\nUV_HOME="{tmp_path}/root/.uv"\n'
                    'UV_BIN="$UV_HOME/bin/uv"\nUV_READY=0\n'
                    + function("ensure_uv") + function("uv") + script, **env), pinned

    def test_its_own_uv_is_used_with_the_machine_config_ignored(self, tmp_path):
        text = SCRIPT.read_text(encoding="utf-8")
        pinned = re.search(r'^UV_VERSION="([^"]+)"', text, re.M).group(1)
        self.fake_uv(tmp_path, pinned)
        # A uv on PATH must not be the one that runs.
        decoy = tmp_path / "decoy"
        decoy.mkdir()
        (decoy / "uv").write_text("#!/bin/bash\necho DECOY\n")
        (decoy / "uv").chmod(0o755)
        out, _ = self.run(tmp_path, "uv pip install x",
                          PATH=f"{decoy}:/usr/bin:/bin", VIRTUAL_ENV="/somewhere/.venv")
        assert out.returncode == 0, out.stderr
        assert "DECOY" not in out.stdout
        assert "args=pip install x" in out.stdout
        assert "config=1" in out.stdout                       # UV_NO_CONFIG
        assert f"cache={tmp_path}/root/.uv/cache" in out.stdout
        assert "venv=none" in out.stdout                      # VIRTUAL_ENV dropped

    def test_a_uv_of_another_version_is_replaced(self, tmp_path):
        """No network in tests: the download is attempted, and with no curl or
        wget on PATH it stops with that reason instead of using the old uv."""
        self.fake_uv(tmp_path, "0.7.8")
        # Only what ensure_uv needs besides a downloader. Not "/bin": on
        # merged-/usr Linux (Ubuntu, the CI runner) /bin is /usr/bin and has
        # curl, so the test downloaded a real uv and the install succeeded.
        tools = tmp_path / "nobin"
        tools.mkdir()
        for name in ("bash", "awk"):
            found = shutil.which(name)
            assert found, f"{name} is needed to run this test"
            (tools / name).symlink_to(found)
        out, _ = self.run(tmp_path, "uv --help", PATH=str(tools))
        assert out.returncode != 0
        assert "needs curl or wget" in out.stderr


class TestVenvOn:
    def make_venv(self, tmp_path: Path, base: str) -> Path:
        venv = tmp_path / ".venv"
        (venv / "bin").mkdir(parents=True)
        python = venv / "bin" / "python"
        python.write_text(f'#!/bin/bash\necho "{base}"\n')
        python.chmod(0o755)
        return venv

    def run(self, tmp_path, venv, python):
        helpers = ("info() { echo \"$*\" >&2; }\nensure_uv() { :; }\n"
                   "quiet_or_die() { shift; \"$@\"; }\n"
                   "uv() { echo \"uv $*\"; }\n")
        return bash(helpers + function("venv_on") + f'venv_on "{venv}" "{python}"',
                    PYTHON_VERSION="3.14")

    def test_a_venv_on_its_own_runtime_is_kept(self, tmp_path):
        own = f"{tmp_path}/python/cpython-3.14.10-macos-x86_64-none"
        venv = self.make_venv(tmp_path, own)
        out = self.run(tmp_path, venv, f"{own}/bin/python3.14")
        assert out.returncode == 0 and "uv venv" not in out.stdout
        assert venv.exists()

    def test_a_venv_on_another_python_is_rebuilt(self, tmp_path):
        venv = self.make_venv(tmp_path, "/usr/local/opt/python@3.14/Frameworks/Python.framework")
        out = self.run(tmp_path, venv, f"{tmp_path}/python/cpython-3.14.10/bin/python3.14")
        assert out.returncode == 0, out.stderr
        assert "rebuilding" in out.stderr and "uv venv --python" in out.stdout

    def test_an_unreadable_venv_is_rebuilt_not_trusted(self, tmp_path):
        """An empty base_prefix used to match every path."""
        venv = self.make_venv(tmp_path, "")
        out = self.run(tmp_path, venv, f"{tmp_path}/python/cpython-3.14.10/bin/python3.14")
        assert "rebuilding" in out.stderr and "uv venv --python" in out.stdout
