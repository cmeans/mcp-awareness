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

"""Tests for the checks that run in a separate process, with limits."""

from __future__ import annotations

import asyncio
import io
import json
import runpy
import sys
from unittest.mock import Mock

import pytest
from jsonschema.exceptions import SchemaError

from mcp_awareness import bounded_check
from mcp_awareness.bounded_check import (
    CheckLimitError,
    ChecksBusyError,
    check_record_content,
    check_schema_body,
)
from mcp_awareness.validation import SchemaReferenceError, validate_record_content

# Takes several seconds to check.
_LARGE = {"$defs": {f"d{i}": {"type": "string"} for i in range(40_000)}}


@pytest.mark.anyio
async def test_record_errors_are_the_same_as_without_the_process():
    schema = {"properties": {"é": {"type": "integer"}}, "required": ["b"]}
    content = {"é": "\ud800 text", "c": None}
    errors = await check_record_content("me", schema, content)
    assert len(errors) == 2
    assert errors == validate_record_content(schema, content)
    assert await check_record_content("me", schema, {"é": 1, "b": 2}) == []


@pytest.mark.anyio
async def test_a_null_content_is_checked_as_content():
    assert await check_record_content("me", {"type": "string"}, None) != []


@pytest.mark.anyio
async def test_a_missing_reference_is_reported():
    with pytest.raises(SchemaReferenceError, match="'#/x' doesn't point to"):
        await check_record_content("me", {"$ref": "#/x"}, 1)


@pytest.mark.anyio
async def test_schemas_are_checked():
    await check_schema_body("me", {"type": "string"})
    with pytest.raises(SchemaError) as excinfo:
        await check_schema_body("me", {"type": "strng"})
    assert "strng" in excinfo.value.message


@pytest.mark.anyio
async def test_a_slow_check_is_ended_while_other_work_goes_on(monkeypatch):
    monkeypatch.setattr(bounded_check, "_TIME_LIMIT_S", 1.0)
    check = asyncio.create_task(check_schema_body("me", _LARGE))
    turns = 0
    while not check.done():
        await asyncio.sleep(0.01)
        turns += 1
    with pytest.raises(CheckLimitError, match="longer than 1 second"):
        await check
    assert turns > 20


@pytest.mark.anyio
@pytest.mark.parametrize("stop", ["cancel", "time limit"])
async def test_no_process_is_left_running(monkeypatch, stop):
    started = []
    create = asyncio.create_subprocess_exec

    async def record(*args, **kwargs):
        assert "-P" in args  # or a file in the current directory could replace a module
        started.append(await create(*args, **kwargs))
        return started[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    monkeypatch.setattr(bounded_check, "_TIME_LIMIT_S", 0.5 if stop == "time limit" else 60)
    check = asyncio.create_task(check_schema_body("me", _LARGE))
    while not started:
        await asyncio.sleep(0.01)
    if stop == "cancel":
        check.cancel()
    with pytest.raises((asyncio.CancelledError, CheckLimitError)):
        await check
    assert started[0].returncode is not None


@pytest.mark.anyio
@pytest.mark.skipif(sys.platform != "linux", reason="other systems may not enforce the limit")
async def test_a_check_that_needs_too_much_memory_is_ended(monkeypatch):
    # The check runs at low priority: on a busy computer, the usual time limit ends it first.
    monkeypatch.setattr(bounded_check, "_TIME_LIMIT_S", 300)
    levels = 17  # 2**17 errors
    defs = {f"d{i}": {"allOf": [{"$ref": f"#/$defs/d{i + 1}"}] * 2} for i in range(levels)}
    defs[f"d{levels}"] = {"type": "string"}
    with pytest.raises(CheckLimitError, match="memory"):
        await check_record_content("me", {"$ref": "#/$defs/d0", "$defs": defs}, 1)


@pytest.fixture
def running(monkeypatch):
    """The owners whose check is running. Checks run until the "finish" event is set."""
    owners: list[str] = []
    finish = asyncio.Event()

    async def run(job):
        owner = json.loads(job)["schema"]
        owners.append(owner)
        await finish.wait()
        owners.remove(owner)
        return {}

    monkeypatch.setattr(bounded_check, "_run", run)
    monkeypatch.setattr(bounded_check, "_places", asyncio.Semaphore(bounded_check._MAX_CHECKS))
    return owners, finish


@pytest.mark.anyio
async def test_an_owner_has_one_place_and_the_server_two(running):
    owners, finish = running
    checks = [asyncio.create_task(check_schema_body(o, o)) for o in ["a", "a", "a", "b", "c"]]
    await asyncio.sleep(0.05)
    assert owners == ["a", "b"]
    finish.set()
    await asyncio.gather(*checks)
    assert owners == []


@pytest.mark.anyio
@pytest.mark.parametrize("busy", [["a", "b"], ["c"]], ids=["the server", "the owner"])
async def test_a_check_waits_for_a_place_but_not_forever(monkeypatch, running, busy):
    _, finish = running
    checks = [asyncio.create_task(check_schema_body(o, o)) for o in busy]
    await asyncio.sleep(0.05)
    monkeypatch.setattr(bounded_check, "_WAIT_LIMIT_S", 0.05)
    with pytest.raises(ChecksBusyError):
        await check_schema_body("c", "c")
    finish.set()
    await asyncio.gather(*checks)
    await check_schema_body("c", "c")  # every place was given back


@pytest.mark.anyio
async def test_a_process_that_cannot_start_can_be_retried(monkeypatch):
    async def refuse(*args, **kwargs):
        raise BlockingIOError("Resource temporarily unavailable")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", refuse)
    with pytest.raises(ChecksBusyError):
        await check_record_content("me", {}, 1)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("ending", "expected"),
    [
        ("import os; os.abort()", CheckLimitError),
        ("raise SystemExit(3)", RuntimeError),
        ("raise MemoryError", CheckLimitError),
        ("""print('{"error": "broken"}')""", RuntimeError),
        ("""print('{"limit": "too much memory"}')""", CheckLimitError),
    ],
)
async def test_a_process_that_fails_is_an_error(monkeypatch, ending, expected):
    create = asyncio.create_subprocess_exec
    monkeypatch.setattr(
        asyncio,
        "create_subprocess_exec",
        lambda *args, **kwargs: create(sys.executable, "-c", ending, **kwargs),
    )
    with pytest.raises(expected):
        await check_record_content("me", {}, 1)


def _run_main(monkeypatch, capsys, job):
    monkeypatch.setattr(bounded_check, "_limit_resources", lambda: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(job)))
    bounded_check.main()
    return json.loads(capsys.readouterr().out)


def test_the_module_runs_main(monkeypatch, capsys):
    # Don't limit the test process.
    monkeypatch.setitem(sys.modules, "resource", None)
    monkeypatch.setattr("builtins.open", Mock(side_effect=OSError))
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"schema": {}, "content": 1}'))
    monkeypatch.delitem(sys.modules, "mcp_awareness.bounded_check")
    runpy.run_module("mcp_awareness.bounded_check", run_name="__main__")
    assert json.loads(capsys.readouterr().out) == {"errors": []}


def test_main_answers_each_kind_of_result(monkeypatch, capsys):
    def run(job):
        return _run_main(monkeypatch, capsys, job)

    assert run({"schema": {}, "content": 1}) == {"errors": []}
    assert run({"schema": {}}) == {}
    assert "strng" in run({"schema": {"type": "strng"}})["invalid_schema"]
    assert "#/x" in run({"schema": {"$ref": "#/x"}, "content": 1})["missing_reference"]


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (MemoryError(), {"limit": "The check needed too much memory."}),
        (SystemError(), {"limit": "The check needed too much memory."}),
        (ValueError("odd"), {"error": "odd"}),
        (ValueError(), {"error": "ValueError"}),
    ],
)
def test_main_reports_failures(monkeypatch, capsys, raised, expected):
    def fail(job):
        raise raised

    monkeypatch.setattr(bounded_check, "_result", fail)
    monkeypatch.setattr(bounded_check, "_limit_resources", lambda: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    bounded_check.main()
    output, log = capsys.readouterr()
    assert json.loads(output) == expected
    assert ("Traceback" in log) == (not isinstance(raised, MemoryError))


@pytest.mark.anyio
@pytest.mark.parametrize("middle", [0, 9000])
async def test_the_log_has_both_ends_of_what_a_process_says(monkeypatch, caplog, middle):
    create = asyncio.create_subprocess_exec
    code = f"""import sys; sys.exit("first" + "." * {middle} + "last")"""
    monkeypatch.setattr(
        asyncio,
        "create_subprocess_exec",
        lambda *args, **kwargs: create(sys.executable, "-c", code, **kwargs),
    )
    with pytest.raises(RuntimeError):
        await check_record_content("me", {}, 1)
    (record,) = [r for r in caplog.records if r.name == "mcp_awareness.bounded_check"]
    message = record.getMessage()
    assert "code 1: first" in message and "last" in message
    assert len(message) < 4200


@pytest.mark.parametrize("hard", [-1, 1 << 40, 1 << 20])
def test_limits_are_set_where_the_system_has_them(monkeypatch, hard):
    resource = pytest.importorskip("resource")
    calls = []
    written = io.StringIO()
    monkeypatch.setattr(written, "close", lambda: None)
    monkeypatch.setattr(bounded_check, "open", lambda *args: written, raising=False)
    monkeypatch.setattr(resource, "getrlimit", lambda _: (hard, hard))
    monkeypatch.setattr(resource, "setrlimit", lambda *args: calls.append(args))
    monkeypatch.setattr(bounded_check.os, "nice", calls.append)
    bounded_check._limit_resources()
    limit = 1 << 20 if hard == 1 << 20 else bounded_check._MEMORY_LIMIT
    assert calls == [(resource.RLIMIT_DATA, (limit, limit)), 10]
    assert written.getvalue() == "1000"

    monkeypatch.setitem(sys.modules, "resource", None)  # as on Windows
    bounded_check._limit_resources()
    assert len(calls) == 2
