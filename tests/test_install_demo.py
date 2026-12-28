# mcp-awareness — ambient system awareness for AI agents
# Copyright (C) 2026 Chris Means
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Tests for install-demo.sh, with stand-ins for docker and curl on the PATH."""

import os
import pty
import select
import signal
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "install-demo.sh"
NAME = "docker-compose-demo.yaml"
OLD = "    image: ghcr.io/cmeans/mcp-awareness:latest # old\n"
NEW = "    image: ghcr.io/cmeans/mcp-awareness:1.2.3\n"

DOCKER = """#!/bin/bash
echo "docker $*" >> "$LOG"
case "$*" in
  *NCPU*) echo 4 ;;
  pull*) [ -z "$PULL_FAILS" ] ;;
  "image inspect"*org.opencontainers.image.version*) echo "$IMAGE_VERSION" ;;
  *"logs tunnel"*) echo https://made-up-name.trycloudflare.com ;;
esac
"""

CURL = """#!/bin/bash
echo "curl $*" >> "$LOG"
[[ "$*" == *docker-compose* ]] || exit 0
while [ $# -gt 0 ]; do [ "$1" = -o ] && out="$2"; shift; done
echo "    image: ghcr.io/cmeans/mcp-awareness:latest" > "$out"
[ -z "$CURL_FAILS" ]
"""


@pytest.fixture
def demo(tmp_path):
    """A home folder, and an environment with the stand-ins for docker and curl."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, text in (("docker", DOCKER), ("curl", CURL)):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    (tmp_path / "log").touch()
    env = os.environ | {
        "HOME": str(tmp_path),
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "LOG": str(tmp_path / "log"),
        "IMAGE_VERSION": "1.2.3",
        "CURL_FAILS": "",
        "PULL_FAILS": "",
    }
    return tmp_path, env


def _run(env, answers):
    """Run the script from its file, with the answers on stdin."""
    return subprocess.run(
        ["bash", str(SCRIPT)], input=answers, env=env, capture_output=True, text=True, timeout=30
    )


def _run_in_terminal(env, keys):
    """Run it as `curl … | bash` does: stdin is the script, and the answers are typed."""
    pid, terminal = pty.fork()
    if pid == 0:
        os.execvpe("bash", ["bash", "-c", f"cat '{SCRIPT}' | bash"], env)
    os.write(terminal, keys)
    output, deadline = b"", time.monotonic() + 20
    try:
        while select.select([terminal], [], [], max(0, deadline - time.monotonic()))[0]:
            chunk = os.read(terminal, 4096)
            if not chunk:
                break
            output += chunk
        else:
            os.kill(pid, signal.SIGKILL)  # still waiting for an answer
    except OSError:  # Linux reports a closed terminal this way
        pass
    os.close(terminal)
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), output.decode()


def _existing(home):
    folder = home / "mcp-awareness-demo"
    folder.mkdir()
    (folder / NAME).write_text(OLD)
    return folder / NAME


def test_compose_file_matches_the_image_version(demo):
    home, env = demo
    result = _run(env, "\n")
    assert result.returncode == 0, result.stdout + result.stderr
    log = (home / "log").read_text()
    # -f, or a "not found" page would be saved as the Compose file
    url = "https://raw.githubusercontent.com/cmeans/mcp-awareness/v1.2.3/docker-compose.demo.yaml"
    assert f"curl -sfL {url} -o" in log
    assert log.index("docker pull ghcr.io/cmeans/mcp-awareness:latest") < log.index(url)
    assert "https://made-up-name.trycloudflare.com/mcp" in result.stdout
    folder = home / "mcp-awareness-demo"
    assert (folder / NAME).read_text() == NEW
    assert [p.name for p in folder.iterdir()] == [NAME]


def test_the_demo_file_runs_the_image_the_installer_reads():
    line = next(li for li in SCRIPT.read_text().splitlines() if li.startswith("IMAGE="))
    image = line.removeprefix("IMAGE=").strip('"')
    assert f"image: {image}\n" in (SCRIPT.parent / "docker-compose.demo.yaml").read_text()


@pytest.mark.parametrize(("answer", "content"), [("y", NEW), ("n", OLD), ("", OLD)])
def test_replace_answer_is_followed(demo, answer, content):
    home, env = demo
    path = _existing(home)
    result = _run(env, f"\n{answer}\n")
    assert result.returncode == 0, result.stdout + result.stderr
    assert path.read_text() == content


def test_failed_download_keeps_the_old_file(demo):
    home, env = demo
    path = _existing(home)
    result = _run(env | {"CURL_FAILS": "1"}, "\ny\n")
    assert result.returncode == 1
    assert path.read_text() == OLD
    assert [p.name for p in path.parent.iterdir()] == [NAME]


@pytest.mark.parametrize(
    ("broken", "message"),
    [
        ({"IMAGE_VERSION": ""}, "Can't tell which version"),
        ({"PULL_FAILS": "1"}, "Failed to download ghcr.io"),
    ],
)
def test_stops_when_the_image_is_unusable(demo, broken, message):
    home, env = demo
    result = _run(env | broken, "\n")
    assert result.returncode == 1
    assert message in result.stdout
    assert " up -d" not in (home / "log").read_text()


def test_piped_script_asks_on_the_terminal(demo):
    home, env = demo
    path = _existing(home)
    code, output = _run_in_terminal(env, b"\ny\n")
    assert code == 0, output
    assert path.read_text() == NEW


def test_ctrl_d_cancels(demo):
    home, env = demo
    code, output = _run_in_terminal(env, b"\x04")
    assert code == 1, output
    assert "Cancelled." in output
    assert "docker pull" not in (home / "log").read_text()


def test_piped_script_without_a_terminal_uses_the_defaults(demo):
    home, env = demo
    result = subprocess.run(
        ["bash"],
        input=SCRIPT.read_text(),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        start_new_session=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (home / "mcp-awareness-demo" / NAME).read_text() == NEW
