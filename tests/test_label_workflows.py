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

"""The scripts in the label workflows, run with stand-ins for gh and sleep."""

import json
import os
import re
import shutil
import subprocess
import textwrap
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")

WORKFLOWS = Path(__file__).parent.parent / ".github" / "workflows"

# Writes down each call, and answers from replies.json: the first key that's in the call. A
# list gives one answer per call, the last one again after that. "error" fails as gh does,
# with the error's body on standard output.
GH = """#!/usr/bin/env python3
import json, pathlib, subprocess, sys
here = pathlib.Path(__file__).parent
call = " ".join(sys.argv[1:])
earlier = (here / "calls").read_text().splitlines()
with (here / "calls").open("a") as calls:
    calls.write(call.replace("\\n", " ") + "\\n")
replies = json.loads((here / "replies.json").read_text())
key = next((key for key in replies if key in call), None)
if key is None:
    sys.exit()
reply = replies[key]
if isinstance(reply, list):
    reply = reply[min(sum(key in line for line in earlier), len(reply) - 1)]
if reply == "error":
    print('{"message":"Server Error","status":"502"}')
    sys.exit(1)
if "--jq" in sys.argv:
    jq = sys.argv[sys.argv.index("--jq") + 1]
    subprocess.run(["jq", "-r", jq], input=json.dumps(reply), text=True, check=True)
"""

Run = Callable[..., tuple[bool, list[str]]]


@pytest.fixture
def run(tmp_path: Path) -> Run:
    """Runs one step's script. Says whether it succeeded, and the calls to gh that it made."""

    def run_step(
        workflow: str, step: str, replies: dict[str, Any], **env: str
    ) -> tuple[bool, list[str]]:
        text = (WORKFLOWS / workflow).read_text()
        pattern = rf"- name: {re.escape(step)}\n.*?run: \|\n((?: {{10}}[^\n]*\n|\n)+)"
        found = re.search(pattern, text, re.S)
        assert found
        for name, script in (("gh", GH), ("sleep", "#!/bin/sh\n")):
            (tmp_path / name).write_text(script)
            (tmp_path / name).chmod(0o755)
        (tmp_path / "calls").write_text("")
        (tmp_path / "replies.json").write_text(json.dumps(replies))
        done = subprocess.run(
            ["bash", "--norc", "--noprofile", "-e", "-c", textwrap.dedent(found.group(1))],
            env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "REPO": "o/r", "PR": "7", **env},
            stdin=subprocess.DEVNULL,
            check=False,
            timeout=60,
        )
        return done.returncode == 0, (tmp_path / "calls").read_text().splitlines()

    return run_step


def _states(calls: list[str]) -> list[str]:
    """The states given to QA Gate, all on the commit "new"."""
    posts = [call for call in calls if "/statuses/" in call and "POST" in call]
    assert all("/statuses/new " in call and "context=QA Gate" in call for call in posts)
    return [re.findall(r"state=(\w+)", call)[0] for call in posts]


def _edits(calls: list[str]) -> list[str]:
    return [call.split("o/r ", 1)[1] for call in calls if call.startswith("pr edit")]


def _pull(head: str, *labels: str) -> dict[str, Any]:
    return {"head": {"sha": head}, "labels": [{"name": label} for label in labels]}


APPROVED = _pull("new", "QA Approved", "bug")


@pytest.mark.parametrize(
    ("action", "label", "pull", "ok", "states"),
    [
        ("opened", "", APPROVED, True, ["pending"]),
        ("synchronize", "", APPROVED, True, ["pending"]),
        ("reopened", "", APPROVED, True, ["pending"]),
        ("labeled", "QA Approved", APPROVED, True, ["success"]),
        ("unlabeled", "QA Approved", _pull("new"), True, ["pending"]),
        # Right after a push the label is still there, which approves nothing.
        ("unlabeled", "Dev Active", APPROVED, True, []),
        ("labeled", "bug", APPROVED, True, []),
        ("labeled", "bug", _pull("new", "bug"), True, ["pending"]),
        # The PR changed since the event, before or while this runs.
        ("labeled", "QA Approved", _pull("newer", "QA Approved"), True, []),
        ("labeled", "QA Approved", _pull("new"), True, ["pending"]),
        ("labeled", "QA Approved", [APPROVED, _pull("new")], True, ["success", "pending"]),
        (
            "labeled",
            "QA Approved",
            [APPROVED, _pull("newer", "QA Approved")],
            True,
            ["success", "pending"],
        ),
        # GitHub doesn't answer.
        ("labeled", "QA Approved", "error", False, []),
        ("labeled", "QA Approved", [APPROVED, "error"], False, ["success", "pending"]),
    ],
)
def test_only_adding_qa_approved_approves(
    run: Run, action: str, label: str, pull: Any, ok: bool, states: list[str]
) -> None:
    done = run(
        "qa-gate.yml",
        "Set QA status",
        {"/pulls/7": pull},
        ACTION=action,
        LABEL=label,
        EVENT_SHA="new",
        PR_LABELS='["QA Approved"]',  # for the version before #507
        HEAD_SHA="new",
    )
    assert (done[0], _states(done[1])) == (ok, states)


def _view(head: str, *labels: str) -> dict[str, Any]:
    return {"headRefOid": head, "labels": [{"name": label} for label in labels]}


APPROVED_VIEW = _view("new", "QA Approved", "QA Active")


@pytest.mark.parametrize(
    ("labels", "gate", "states"),
    [
        (["QA Approved", "Dev Active"], "pending", ["pending"]),
        (["Dev Active"], "success", ["pending"]),
        (["Dev Active"], "pending", []),
        (["Dev Active"], "error", ["pending"]),
    ],
)
def test_a_push_takes_the_approval_back(
    run: Run, labels: list[str], gate: str, states: list[str]
) -> None:
    replies = {
        "pr view": _view("new", *labels),
        "/status?": "error"
        if gate == "error"
        else {"statuses": [{"context": "QA Gate", "state": gate}]},
    }
    ok, calls = run("pr-labels.yml", "Reset labels on new push", replies)
    assert ok
    assert _states(calls) == states
    removed = ["--remove-label QA Approved"] if "QA Approved" in labels else []
    assert _edits(calls) == [*removed, "--add-label Awaiting CI"]


def test_a_gate_that_cant_be_set_fails_the_job(run: Run) -> None:
    replies = {"--method POST": "error", "pr view": APPROVED_VIEW, "/pulls/7": APPROVED}
    ok, calls = run("pr-labels.yml", "Reset labels on new push", replies)
    assert not ok
    assert _edits(calls) == ["--remove-label QA Approved,QA Active", "--add-label Awaiting CI"]
    env = {"ACTION": "labeled", "LABEL": "QA Approved", "EVENT_SHA": "new", "HEAD_SHA": "new"}
    ok, _ = run("qa-gate.yml", "Set QA status", replies, **env)
    assert not ok


READY = ["--remove-label Awaiting CI", "--add-label Ready for QA"]


def _runs(*runs: tuple[str, str | None]) -> dict[str, Any]:
    return {"workflow_runs": [{"head_sha": sha, "conclusion": end} for sha, end in runs]}


@pytest.mark.parametrize(
    ("newest", "edits"), [("success", READY), ("failure", []), (None, []), ("cancelled", [])]
)
def test_dev_active_removed_long_after_the_checks(
    run: Run, newest: str | None, edits: list[str]
) -> None:
    replies = {
        "pr view": _view("new", "Awaiting CI"),
        "&page=1 ": _runs(("other", "success")),
        "&page=2 ": _runs(("other", "success"), ("new", newest), ("new", "success")),
    }
    ok, calls = run("pr-labels.yml", "Transition after Dev Active removed", replies, HEAD_SHA="new")
    assert ok
    assert _edits(calls) == edits
    assert not any("&page=3 " in call for call in calls)


@pytest.mark.parametrize(
    ("view", "runs", "ok", "edits"),
    [
        (_view("newer", "Awaiting CI"), _runs(("new", "success")), True, []),
        (_view("new", "QA Active"), _runs(("new", "success")), True, []),
        (_view("new", "Ready for QA Signoff"), _runs(("new", "success")), True, []),
        (_view("new", "QA Approved"), _runs(("new", "success")), True, []),
        (_view("new", "QA Failed"), _runs(("new", "success")), True, []),
        (_view("new"), _runs(), True, ["--add-label Awaiting CI"]),
        (_view("new", "Dev Active"), _runs(("new", "success")), True, []),
        (_view("new"), "error", False, ["--add-label Awaiting CI"]),
        ("error", _runs(("new", "success")), False, []),
    ],
)
def test_dev_active_removed(run: Run, view: Any, runs: Any, ok: bool, edits: list[str]) -> None:
    done = run(
        "pr-labels.yml",
        "Transition after Dev Active removed",
        {"pr view": view, "ci.yml/runs": runs},
        HEAD_SHA="new",
        PR_LABELS="[]",
    )
    assert (done[0], _edits(done[1])) == (ok, edits)
    assert sum("ci.yml/runs" in call for call in done[1]) <= 1


@pytest.mark.parametrize(
    ("step", "label"), [("Promote to Ready for QA", "Ready for QA"), ("Set CI Failed", "CI Failed")]
)
@pytest.mark.parametrize(
    ("head", "owner", "moves"), [("new", "o", True), ("newer", "o", False), ("new", "fork", False)]
)
def test_a_result_moves_labels_only_for_the_newest_commit(
    run: Run, step: str, label: str, head: str, owner: str, moves: bool
) -> None:
    pull = {
        "number": 7,
        "headRefOid": head,
        "headRepositoryOwner": {"login": owner},
        "headRepository": {"name": "r"},
    }
    replies = {
        "pull_requests": [[pull]],  # for the version before #507
        "pr list": [[pull]],  # one answer, which is a list
        "pr view": _view(head, "Awaiting CI"),
    }
    env = {"HEAD_SHA": "new", "HEAD_REPO": "o/r", "RUN_ID": "1", "HEAD_BRANCH": "b"}
    ok, calls = run("pr-labels-ci.yml", step, replies, **env)
    assert ok
    moved = ["--remove-label Awaiting CI", f"--add-label {label}"]
    assert _edits(calls) == (moved if moves else [])


@pytest.mark.parametrize(
    "label", ["Dev Active", "QA Active", "Ready for QA Signoff", "QA Approved", "QA Failed"]
)
def test_passing_checks_dont_disturb_work_or_a_review(run: Run, label: str) -> None:
    pull = {
        "number": 7,
        "headRefOid": "new",
        "headRepositoryOwner": {"login": "o"},
        "headRepository": {"name": "r"},
    }
    replies = {"pr list": [[pull]], "pr view": _view("new", "Awaiting CI", label)}
    env = {"HEAD_SHA": "new", "HEAD_REPO": "o/r"}
    ok, calls = run("pr-labels-ci.yml", "Promote to Ready for QA", replies, **env)
    assert (ok, _edits(calls)) == (True, [])


def test_no_answer_about_the_pr_moves_no_label(run: Run) -> None:
    env = {"HEAD_SHA": "new", "HEAD_REPO": "o/r"}
    for step in ("Promote to Ready for QA", "Set CI Failed"):
        ok, calls = run("pr-labels-ci.yml", step, {"pr list": "error"}, **env)
        assert (ok, _edits(calls)) == (False, [])
