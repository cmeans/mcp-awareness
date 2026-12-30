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

"""mcp-awareness-key: an agent's key in the computer's password store."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import keyring
import pytest
from keyring.backend import KeyringBackend
from keyring.errors import KeyringLocked, PasswordDeleteError

from mcp_awareness import key_store
from mcp_awareness.agent_keys import new_key

RUN = "from mcp_awareness.key_store import main; main()"
SERVER = "https://aware.example.com/mcp"
KEY = new_key()[1]
# Some programs read these as evil.example, others as the real server.
TRICKS = [
    "https://aware.example.com@evil.example/mcp",
    "https://evil.example\\@aware.example.com/mcp",
    "https://evil.example\\.aware.example.com/mcp",
    "https://aware.example.com\t.evil.example/mcp",
]


class Memory(KeyringBackend):
    """A password store that forgets everything afterwards."""

    priority = 1  # type: ignore[assignment]

    def __init__(self) -> None:
        super().__init__()
        self.kept: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.kept.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.kept[service, username] = password

    def delete_password(self, service: str, username: str) -> None:
        if self.kept.pop((service, username), None) is None:
            raise PasswordDeleteError


@pytest.fixture
def memory() -> Iterator[Memory]:
    before, store = keyring.get_keyring(), Memory()
    keyring.set_keyring(store)
    yield store
    keyring.set_keyring(before)


class Tool:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        self._monkeypatch, self._capsys = monkeypatch, capsys

    def __call__(self, *args: str, typed: str = "") -> tuple[int, str, str]:
        """Run the command: (exit code, stdout, stderr)."""
        self._monkeypatch.setattr(sys, "argv", ["mcp-awareness-key", *args])
        self._monkeypatch.setattr(sys, "stdin", io.StringIO(typed))
        code = 0
        try:
            key_store.main()
        except SystemExit as exc:
            code = int(exc.code or 0)
        shown = self._capsys.readouterr()
        return code, shown.out, shown.err


@pytest.fixture
def tool(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Tool:
    monkeypatch.delenv("CLAUDE_CODE_MCP_SERVER_URL", raising=False)
    return Tool(monkeypatch, capsys)


def test_save_use_and_remove(tool: Tool, memory: Memory, monkeypatch: pytest.MonkeyPatch) -> None:
    code, out, err = tool("save", "--agent", "dev", "--server", SERVER, typed=KEY + "\r\n")
    assert (code, err) == (0, "") and KEY not in out
    assert memory.kept == {("mcp-awareness", "dev@https://aware.example.com"): KEY}

    signed_in = {"Authorization": f"Bearer {KEY}"}
    assert json.loads(tool("headers", "--agent", "dev", "--server", SERVER)[1]) == signed_in
    # As Claude Code runs it, which says itself where it's connecting.
    monkeypatch.setenv("CLAUDE_CODE_MCP_SERVER_URL", "HTTPS://Aware.Example.com:443/mcp/")
    assert json.loads(tool("headers", "--agent", "dev")[1]) == signed_in

    # Named by hand, but connecting elsewhere.
    monkeypatch.setenv("CLAUDE_CODE_MCP_SERVER_URL", "https://evil.example/mcp")
    code, out, err = tool("headers", "--agent", "dev", "--server", SERVER)
    assert (code, out) == (1, "") and "another server" in err

    code, out, _ = tool("remove", "--agent", "dev", "--server", SERVER)
    assert code == 0 and "until you revoke it" in out and memory.kept == {}
    code, _, err = tool("remove", "--agent", "dev", "--server", SERVER)
    assert code == 1 and "no key stored" in err


@pytest.mark.parametrize(
    ("agent", "server"),
    [
        ("qa", SERVER),
        ("dev", "https://aware.example.com.evil.example/mcp"),
        ("dev", "http://aware.example.com/mcp"),
        ("dev", "https://aware.example.com:8443/mcp"),
    ],
)
def test_a_key_is_only_for_its_agent_and_server(
    tool: Tool, memory: Memory, agent: str, server: str
) -> None:
    assert tool("save", "--agent", "dev", "--server", SERVER, typed=KEY)[0] == 0
    code, out, err = tool("headers", "--agent", agent, "--server", server)
    assert (code, out) == (1, "") and "no key stored" in err


@pytest.mark.parametrize(
    "server", ["aware.example.com", "ftp://x/mcp", "https://x:port/", "https://", *TRICKS]
)
def test_not_an_address(tool: Tool, memory: Memory, server: str) -> None:
    code, _, err = tool("save", "--agent", "dev", "--server", server, typed=KEY)
    assert code == 1 and "address must look like" in err and memory.kept == {}


def test_an_ipv6_address(tool: Tool, memory: Memory) -> None:
    assert tool("save", "--agent", "dev", "--server", "http://[::1]:8420/mcp", typed=KEY)[0] == 0
    assert list(memory.kept) == [("mcp-awareness", "dev@http://[::1]:8420")]


def test_checking_the_store(tool: Tool, memory: Memory, monkeypatch: pytest.MonkeyPatch) -> None:
    assert tool("check", "--server", SERVER)[0] == 0
    assert memory.kept == {}
    # An agent may have the command's name: its key stays.
    assert tool("save", "--agent", "check", "--server", SERVER, typed=KEY)[0] == 0
    kept = dict(memory.kept)
    assert tool("check", "--server", SERVER)[0] == 0
    assert kept and memory.kept == kept
    memory.kept.clear()
    monkeypatch.setattr(memory, "set_password", lambda *args: None)
    code, _, err = tool("check", "--server", SERVER)
    assert code == 1 and "doesn't keep" in err


def test_a_locked_store_does_not_hold_up_claude_code(tmp_path: Path) -> None:
    """The process has to end by itself before Claude Code's 10 seconds, whatever the store does."""
    (tmp_path / "stuck.py").write_text(
        "import time\nfrom keyring.backend import KeyringBackend\n"
        "class Stuck(KeyringBackend):\n"
        "    priority = 1\n"
        "    def get_password(self, *args): time.sleep(30)\n"
        "    set_password = delete_password = get_password\n"
    )
    paths = [str(tmp_path), *filter(None, sys.path)]
    began = time.monotonic()
    done = subprocess.run(
        [sys.executable, "-c", RUN, "headers", "--agent", "dev", "--server", SERVER],
        env=os.environ
        | {"PYTHON_KEYRING_BACKEND": "stuck.Stuck", "PYTHONPATH": os.pathsep.join(paths)},
        capture_output=True,
        text=True,
        timeout=25,
    )
    assert (done.returncode, done.stdout) == (1, "") and "Is it locked?" in done.stderr
    assert time.monotonic() - began < 10


def test_what_is_refused(tool: Tool, memory: Memory) -> None:
    for typed in ("", "password", KEY[:-1], KEY + " " + KEY):
        code, _, err = tool("save", "--agent", "dev", "--server", SERVER, typed=typed)
        assert code == 1 and "isn't a named key" in err and memory.kept == {}
    # No name: a session whose AGENT_ID isn't set.
    code, out, err = tool("headers", "--agent", "", "--server", SERVER)
    assert (code, out) == (1, "") and "agent's name must be" in err
    code, _, err = tool("headers", "--agent", "dev")
    assert code == 1 and "--server" in err


def test_typed_in_without_showing_it(
    tool: Tool, memory: Memory, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(io, "StringIO", Terminal)
    monkeypatch.setattr(key_store.getpass, "getpass", lambda prompt: KEY)
    assert tool("save", "--agent", "dev", "--server", SERVER)[0] == 0
    assert KEY in memory.kept.values()


def test_when_the_store_fails(tool: Tool, memory: Memory, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: str) -> None:
        raise KeyringLocked(f"can't store {KEY}")

    monkeypatch.setattr(memory, "set_password", broken)
    code, out, err = tool("save", "--agent", "dev", "--server", SERVER, typed=KEY)
    assert code == 1 and "refused (KeyringLocked)" in err and KEY not in out + err

    monkeypatch.setattr(memory, "set_password", lambda *args: None)
    code, _, err = tool("save", "--agent", "dev", "--server", SERVER, typed=KEY)
    assert code == 1 and "didn't keep the key" in err

    done = threading.Event()
    monkeypatch.setattr(key_store, "HEADERS_TIMEOUT", 0.1)
    monkeypatch.setattr(memory, "get_password", lambda *args: done.wait(10))
    code, out, err = tool("headers", "--agent", "dev", "--server", SERVER)
    done.set()
    assert (code, out) == (1, "") and "Is it locked?" in err

    monkeypatch.setitem(sys.modules, "keyring", None)
    code, _, err = tool("headers", "--agent", "dev", "--server", SERVER)
    assert code == 1 and "mcp-awareness-server[keys]" in err


@pytest.mark.skipif("TEST_REAL_KEYRING" not in os.environ, reason="uses the real password store")
def test_the_real_store() -> None:
    """Keychain, Credential Manager or Secret Service. CI runs it on macOS and Windows."""
    where = ["--agent", f"test-{uuid.uuid4().hex[:8]}", "--server", SERVER]

    def run(command: str, typed: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", RUN, command, *where],
            input=typed,
            capture_output=True,
            text=True,
            timeout=60,
        )

    saved = run("save", KEY + "\n")
    assert saved.returncode == 0, saved.stderr
    try:
        assert json.loads(run("headers").stdout) == {"Authorization": f"Bearer {KEY}"}
    finally:
        assert run("remove").returncode == 0
    assert "no key stored" in run("headers").stderr
