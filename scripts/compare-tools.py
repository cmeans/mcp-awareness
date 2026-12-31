#!/usr/bin/env python3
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

"""Compare what two versions of the server tell a client: tools, prompts and instructions.

Claude.ai keeps its own copy of a connector's tools, so people have to refresh it when they
change (#604). Run this for each release, and put its result in the release pull request.

Each version is run from its own files with the libraries in its own uv.lock, and default
settings, so tools that are off by default are left out. It needs git and uv, no database.

Usage: compare-tools.py OLD [NEW]     (NEW defaults to HEAD), e.g. compare-tools.py v0.20.0
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
# Runs in the version being looked at, so it uses only what every version has.
LIST = """
import asyncio, json
from mcp_awareness.server import mcp

def plain(items):
    return {i.name: i.model_dump(mode="json", by_alias=True, exclude_none=True) for i in items}

async def main():
    tools, prompts = await mcp.list_tools(), await mcp.list_prompts()
    print("\\n" + json.dumps({
        "Tools": plain(tools),
        "Prompts": plain(prompts),
        "Instructions": {"instructions": {"text": mcp.instructions}},
    }))

asyncio.run(main())
"""
ADVICE = """
Add to the release notes, under "Upgrading":

- **Claude.ai:** the tools changed, and Claude.ai keeps its own copy of them. Disconnect and
  reconnect the Awareness connector, then start a new chat."""


def offered(version: str) -> dict[str, dict[str, Any]]:
    """What that version gives a client, by kind and name."""
    # Ours could turn tools on, name a real database, or make it run another version's code.
    ours = ("AWARENESS_", "PYTHON", "VIRTUAL_ENV", "UV_ENV_FILE", "UV_PROJECT", "UV_WORKING")
    env = {name: value for name, value in os.environ.items() if not name.startswith(ours)}
    with tempfile.TemporaryDirectory() as folder:
        files = str(Path(folder) / "files.tar")
        subprocess.run(["git", "-C", str(ROOT), "archive", "-o", files, version], check=True)
        subprocess.run(["tar", "-xf", files, "-C", folder], check=True)
        run = ["uv", "run", "--quiet", "--locked", "--no-dev", "python", "-c", LIST]
        done = subprocess.run(run, cwd=folder, env=env, check=True, stdout=subprocess.PIPE)
    found: dict[str, dict[str, Any]] = json.loads(done.stdout.splitlines()[-1])
    return found


def changes(old: dict[str, dict[str, Any]], new: dict[str, dict[str, Any]]) -> list[str]:
    """One line for each thing that was added, removed or changed."""
    lines = []
    for kind in new:
        before, after = old[kind], new[kind]
        for name in sorted(before.keys() | after.keys()):
            if name not in before:
                lines.append(f"- {kind}: `{name}` was added")
            elif name not in after:
                lines.append(f"- {kind}: `{name}` was removed")
            elif before[name] != after[name]:
                keys = sorted(before[name].keys() | after[name].keys())
                parts = [key for key in keys if before[name].get(key) != after[name].get(key)]
                lines.append(f"- {kind}: `{name}` changed ({', '.join(parts)})")
    return lines


def main() -> None:
    options = argparse.ArgumentParser(description="Compare what two versions tell a client.")
    options.add_argument("old", help="for example the last release's tag, v0.20.0")
    options.add_argument("new", nargs="?", default="HEAD", help="HEAD if left out")
    given = options.parse_args()
    try:
        lines = changes(offered(given.old), offered(given.new))
    except subprocess.CalledProcessError as error:
        sys.exit(f"compare-tools.py: {error.cmd[0]} failed: see the error above")
    except FileNotFoundError as error:
        sys.exit(f"compare-tools.py: needs {error.filename}, which isn't installed")
    print(f"What clients are told, {given.old} to {given.new}, with default settings:\n")
    nothing = "No tool, prompt or instruction changed. Leave the refresh step out of the notes."
    print("\n".join(lines) or nothing)
    if any(line.startswith("- Tools:") for line in lines):
        print(ADVICE)


if __name__ == "__main__":
    main()
