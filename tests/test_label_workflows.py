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

"""The scripts in the label workflows, run with a stand-in for gh."""

import json
import os
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")

WORKFLOWS = Path(__file__).parent.parent / ".github" / "workflows"

# Writes down each call, and answers from replies.json: the first key that's in the call.
GH = """#!/usr/bin/env python3
import json, pathlib, subprocess, sys
here = pathlib.Path(__file__).parent
call = " ".join(sys.argv[1:])
with (here / "calls").open("a") as calls:
    calls.write(call + "\\n")
replies = json.loads((here / "replies.json").read_text())
reply = next((value for key, value in replies.items() if key in call), None)
if reply is not None and "--jq" in sys.argv:
    jq = sys.argv[sys.argv.index("--jq") + 1]
    subprocess.run(["jq", "-r", jq], input=json.dumps(reply), text=True, check=True)
"""


def _run(tmp_path: Path, workflow: str, step: str, replies: dict[str, object], **env: str) -> str:
    """Runs one step's script, and returns the calls to gh that it made."""
    text = (WORKFLOWS / workflow).read_text()
    found = re.search(
        rf"- name: {re.escape(step)}\n.*?run: \|\n((?: {{10}}[^\n]*\n|\n)+)", text, re.S
    )
    assert found
    gh = tmp_path / "gh"
    gh.write_text(GH)
    gh.chmod(0o755)
    (tmp_path / "calls").write_text("")
    (tmp_path / "replies.json").write_text(json.dumps(replies))
    path = f"{tmp_path}:{os.environ['PATH']}"
    subprocess.run(
        ["bash", "-e", "-c", textwrap.dedent(found.group(1))],
        env={"PATH": path, "REPO": "o/r", "PR": "7", "HEAD_SHA": "new", **env},
        check=True,
        timeout=60,
    )
    return (tmp_path / "calls").read_text()


@pytest.mark.parametrize(
    ("action", "labels", "state"),
    [
        ("labeled", ["QA Approved"], "success"),
        ("unlabeled", ["QA Approved", "bug"], "success"),
        ("unlabeled", ["bug"], "pending"),
        ("labeled", ["Not QA Approved"], "pending"),
        ("synchronize", ["QA Approved"], "pending"),
        ("opened", ["QA Approved"], "pending"),
        ("reopened", ["QA Approved"], "pending"),
    ],
)
def test_only_a_label_change_approves(
    tmp_path: Path, action: str, labels: list[str], state: str
) -> None:
    calls = _run(
        tmp_path, "qa-gate.yml", "Set QA status", {}, ACTION=action, PR_LABELS=json.dumps(labels)
    )
    assert calls.count("\n") == 1
    assert f"statuses/new --method POST -f state={state} " in calls


@pytest.mark.parametrize("step", ["Promote to Ready for QA", "Set CI Failed"])
@pytest.mark.parametrize("head", ["new", "newer"])
def test_a_result_for_an_older_commit_moves_no_label(tmp_path: Path, step: str, head: str) -> None:
    view = {"headRefOid": head, "labels": [{"name": "Awaiting CI"}]}
    replies = {"pull_requests": [{"number": 7}], "pr view": view}
    calls = _run(tmp_path, "pr-labels-ci.yml", step, replies, RUN_ID="1", HEAD_BRANCH="b")
    assert ("--remove-label Awaiting CI" in calls) == (head == "new")
    assert ("--add-label" in calls) == (head == "new")


@pytest.mark.parametrize(
    ("newest", "label"), [("success", "Ready for QA"), ("failure", None), (None, None)]
)
def test_dev_active_removed_long_after_the_checks(
    tmp_path: Path, newest: str | None, label: str | None
) -> None:
    def page(*runs: tuple[str, str | None]) -> dict[str, object]:
        return {"workflow_runs": [{"head_sha": sha, "conclusion": end} for sha, end in runs]}

    replies = {
        "&page=1": page(("other", "success")),
        "&page=2": page(("new", newest), ("new", "success")),
    }
    calls = _run(
        tmp_path,
        "pr-labels.yml",
        "Transition after Dev Active removed",
        replies,
        PR_LABELS='["Awaiting CI"]',
    )
    assert "&page=2" in calls and "&page=3" not in calls
    assert re.findall("--add-label (.*)", calls) == ([label] if label else [])
