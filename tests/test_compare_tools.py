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

"""scripts/compare-tools.py, which says whether people have to refresh their connector."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts/compare-tools.py"
OLD: dict[str, dict[str, Any]] = {
    "Tools": {
        "same": {"name": "same", "description": "a"},
        "gone": {"name": "gone"},
        "edited": {"name": "edited", "description": "a", "inputSchema": {"x": 1}},
    },
    "Prompts": {},
    "Instructions": {"instructions": {"text": "a"}},
}


@pytest.fixture
def script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("compare_tools", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _output(
    script: ModuleType,
    new: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> str:
    monkeypatch.setattr(script, "offered", {"v1": OLD, "HEAD": new}.__getitem__)
    monkeypatch.setattr(sys, "argv", ["compare-tools.py", "v1"])
    script.main()
    return capsys.readouterr().out


def test_nothing_changed(
    script: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = _output(script, OLD, monkeypatch, capsys)
    assert "No tool, prompt or instruction changed" in out and "reconnect" not in out


def test_tools_changed(
    script: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    edited = {"name": "edited", "description": "b", "inputSchema": {"x": 2}}
    tools = {"same": OLD["Tools"]["same"], "edited": edited, "new": {"name": "new"}}
    out = _output(script, OLD | {"Tools": tools}, monkeypatch, capsys)
    assert "`edited` changed (description, inputSchema)" in out
    assert "`gone` was removed" in out and "`new` was added" in out
    assert "`same`" not in out
    assert "reconnect the Awareness connector" in out


def test_only_the_instructions_changed(
    script: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    new = OLD | {"Instructions": {"instructions": {"text": "b"}}}
    out = _output(script, new, monkeypatch, capsys)
    assert "Instructions: `instructions` changed (text)" in out
    assert "reconnect" not in out


def test_what_a_version_offers(script: ModuleType) -> None:
    """The code sent to each version runs, here in this one."""
    done = subprocess.run(
        [sys.executable, "-c", script.LIST], capture_output=True, text=True, check=True
    )
    found = json.loads(done.stdout.splitlines()[-1])
    assert found["Tools"]["search"]["description"]
    assert found["Tools"]["search"]["inputSchema"]["properties"]
    assert found["Prompts"] and found["Instructions"]["instructions"]["text"]


def test_each_version_runs_its_own_code(
    script: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def run(command: list[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append((command, options))
        return subprocess.CompletedProcess(command, 0, stdout=b'a log line\n{"Tools": {}}\n')

    monkeypatch.setattr(script.subprocess, "run", run)
    for name in (
        "AWARENESS_APPROVALS",
        "PYTHONPATH",
        "UV_ENV_FILE",
        "UV_WORKING_DIR",
        "UV_PROJECT",
        "VIRTUAL_ENV",
    ):
        monkeypatch.setenv(name, "ours")
    assert script.offered("v1") == {"Tools": {}}
    assert calls[0][0][-1] == "v1"
    command, options = calls[-1]
    assert command[:2] == ["uv", "run"] and "--locked" in command
    unpacked = calls[1][0]
    assert unpacked[0] == "tar" and options["cwd"] == unpacked[-1] != ""
    assert "ours" not in options["env"].values() and "PATH" in options["env"]


def test_a_version_that_cant_be_read(script: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["compare-tools.py", "no-such-version"])
    with pytest.raises(SystemExit, match="git failed: see the error above"):
        script.main()
    monkeypatch.setenv("PATH", "")
    with pytest.raises(SystemExit, match="needs git, which isn't installed"):
        script.main()
