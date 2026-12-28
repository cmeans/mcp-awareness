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
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "install-demo.sh"
NAME = "docker-compose-demo.yaml"

DOCKER = """#!/bin/bash
echo "docker $*" >> "$LOG"
case "$*" in
  *NCPU*) echo 4 ;;
  "image inspect"*) echo "$IMAGE_VERSION" ;;
  *"logs tunnel"*) echo https://made-up-name.trycloudflare.com ;;
esac
"""

CURL = """#!/bin/bash
echo "curl $*" >> "$LOG"
[[ "$*" == *docker-compose* ]] || exit 0
while [ $# -gt 0 ]; do [ "$1" = -o ] && out="$2"; shift; done
echo new > "$out"
[ -z "$CURL_FAILS" ]
"""


@pytest.fixture
def demo(tmp_path):
    """A home folder, stand-ins for docker and curl, and the environment to use them."""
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
    }
    return tmp_path, env


def _run(env, answers):
    """Run the script from its file, with the answers on stdin."""
    return subprocess.run(
        ["bash", str(SCRIPT)], input=answers, env=env, capture_output=True, text=True, timeout=30
    )


def _existing(home):
    folder = home / "mcp-awareness-demo"
    folder.mkdir()
    (folder / NAME).write_text("old\n")
    return folder / NAME


def test_compose_file_matches_the_image_version(demo):
    home, env = demo
    result = _run(env, "\n")
    assert result.returncode == 0, result.stdout + result.stderr
    log = (home / "log").read_text()
    assert "/mcp-awareness/v1.2.3/docker-compose.demo.yaml" in log
    assert log.index("docker pull ghcr.io/cmeans/mcp-awareness:latest") < log.index("v1.2.3")
    assert "https://made-up-name.trycloudflare.com/mcp" in result.stdout
    assert (home / "mcp-awareness-demo" / NAME).read_text() == "new\n"


def test_the_demo_file_runs_the_image_the_installer_reads(demo):
    image = next(li for li in SCRIPT.read_text().splitlines() if li.startswith("IMAGE="))
    compose = (SCRIPT.parent / "docker-compose.demo.yaml").read_text()
    assert f"image: {image.split('=')[1].strip(chr(34))}\n" in compose


@pytest.mark.parametrize(("answer", "content"), [("y", "new\n"), ("n", "old\n"), ("", "old\n")])
def test_overwrite_answer_is_followed(demo, answer, content):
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
    assert path.read_text() == "old\n"
    assert [p.name for p in path.parent.iterdir()] == [NAME]


def test_unknown_image_version_stops(demo):
    home, env = demo
    result = _run(env | {"IMAGE_VERSION": ""}, "\n")
    assert result.returncode == 1
    assert "Can't tell which version" in result.stdout
    assert " up -d" not in (home / "log").read_text()


def test_piped_script_asks_on_the_terminal(demo):
    """As in `curl … | bash`: stdin is the script, and the answers come from the terminal."""
    home, env = demo
    path = _existing(home)
    pid, terminal = pty.fork()
    if pid == 0:
        os.execvpe("bash", ["bash", "-c", f"cat '{SCRIPT}' | bash"], env)
    os.write(terminal, b"\ny\n")
    output = b""
    try:
        while chunk := os.read(terminal, 4096):
            output += chunk
    except OSError:  # Linux reports the closed terminal this way
        pass
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0, output.decode()
    assert path.read_text() == "new\n"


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
    assert (home / "mcp-awareness-demo" / NAME).read_text() == "new\n"
