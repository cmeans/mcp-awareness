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

"""Requests the user has to approve."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any

import psycopg
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from mcp_awareness import approvals, caller
from mcp_awareness import server as server_mod
from mcp_awareness.codes import Refused
from mcp_awareness.postgres_store import PostgresStore

from .conftest import TEST_OWNER

DEV = caller.Caller("dev", "key")


@pytest.fixture(autouse=True)
def _use_store(store: PostgresStore, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(server_mod, "store", store)
    with caller.acting_as(None):  # tests that run the cleanup directly leave one set
        yield


def _ask(store: PostgresStore, owner: str = TEST_OWNER, action: str = "test") -> dict[str, Any]:
    row = store.create_approval_request(owner, action)
    assert row is not None
    return row


def _approve(store: PostgresStore, owner: str, request_id: str) -> dict[str, Any] | None:
    """Approve with a code that's right. None if it wasn't approved."""
    refused, row = store.approve_request(owner, request_id, lambda codes: None)
    return row if refused is None else None


def _expire(dsn: str, request_id: str) -> None:
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "UPDATE approval_requests SET expires = now() - interval '1 second' WHERE id = %s",
            (request_id,),
        )


async def _error(call: Any) -> dict[str, Any]:
    with pytest.raises(ToolError) as exc:
        await call
    error: dict[str, Any] = json.loads(str(exc.value))["error"]
    return error


class TestTools:
    @pytest.mark.anyio
    async def test_ask_see_and_cancel(self) -> None:
        with caller.acting_as(DEV):
            asked = json.loads(await server_mod.request_approval("test"))
        assert asked["number"] == 1
        assert asked["state"] == "waiting"
        assert asked["destructive"] is False
        assert asked["requested_by"] == {"id": "dev", "basis": "key"}
        assert "owner_id" not in asked

        second = json.loads(await server_mod.request_approval("test"))
        assert (second["number"], second["requested_by"]) == (2, None)
        page = json.loads(await server_mod.get_approval_requests(limit=1))
        assert [r["id"] for r in page["entries"]] == [second["id"]]
        assert page["has_more"] is True
        page = json.loads(await server_mod.get_approval_requests(limit=1, offset=1))
        assert [r["id"] for r in page["entries"]] == [asked["id"]]
        page = json.loads(await server_mod.get_approval_requests(request_id=asked["id"]))
        assert page["entries"] == [asked]

        with caller.acting_as(DEV):
            canceled = json.loads(await server_mod.cancel_approval_request(asked["id"]))
        assert canceled["state"] == "canceled"
        assert canceled["decided_by"] == {"id": "dev", "basis": "key"}
        error = await _error(server_mod.cancel_approval_request(asked["id"]))
        assert error["code"] == "not_waiting"

    @pytest.mark.anyio
    async def test_refusals(self, store: PostgresStore, monkeypatch: pytest.MonkeyPatch) -> None:
        error = await _error(server_mod.request_approval("delete everything"))
        assert (error["code"], error["valid"]) == ("invalid_parameter", ["test"])
        error = await _error(server_mod.get_approval_requests(limit=-1))
        assert error["code"] == "invalid_parameter"

        monkeypatch.setattr(approvals, "MAX_WAITING", 2)
        first = _ask(store)
        _ask(store)
        assert (await _error(server_mod.request_approval("test")))["code"] == "too_many_requests"
        # Another user isn't held up, and an answered request makes room.
        assert _ask(store, "someone-else")["number"] == 1  # counted per user
        store.clear("someone-else")
        store.decide_approval_request(TEST_OWNER, first["id"], "declined")
        assert json.loads(await server_mod.request_approval("test"))["number"] == 3

    @pytest.mark.parametrize(
        ("setting", "expected"),
        [
            ({}, []),
            (
                {"AWARENESS_APPROVALS": "true"},
                ["cancel_approval_request", "get_approval_requests", "request_approval"],
            ),
        ],
    )
    def test_offered_only_when_turned_on(
        self, setting: dict[str, str], expected: list[str]
    ) -> None:
        """Off by default. When on, no tool approves or declines."""
        # A separate process: reloading server here would leave it with no tools.
        code = (
            "import json; from mcp_awareness import server;"
            "print(json.dumps(sorted(n for n in server.mcp._tool_manager._tools"
            " if any(w in n for w in ('approv', 'declin', 'confirm')))))"
        )
        env = {k: v for k, v in os.environ.items() if k != "AWARENESS_APPROVALS"}
        out = subprocess.run(
            [sys.executable, "-c", code],
            env={**env, **setting},
            capture_output=True,
            text=True,
            check=True,
        )
        assert json.loads(out.stdout.splitlines()[-1]) == expected


class TestAnswers:
    def test_approving_does_it_once(
        self, store: PostgresStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Of many answers at the same moment, one counts, and the action runs once."""
        runs: list[str] = []
        action = approvals.Action("t", "d", lambda cur, owner: runs.append(owner))
        monkeypatch.setitem(approvals.ACTIONS, "test", action)
        request = _ask(store)
        with ThreadPoolExecutor(8) as pool:
            answers = list(
                pool.map(
                    lambda _: _approve(store, TEST_OWNER, request["id"]),
                    range(8),
                )
            )
        assert sum(a is not None for a in answers) == 1
        assert runs == [TEST_OWNER]
        assert store.decide_approval_request(TEST_OWNER, request["id"], "declined") is None
        (row,) = store.get_approval_requests(TEST_OWNER)
        assert row["state"] == "approved"
        assert row["decided"] is not None

    def test_failed_action_leaves_it_waiting(
        self, store: PostgresStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The action and the approval are one transaction: both happen, or neither."""

        def write_then_fail(cur: psycopg.Cursor[Any], owner: str) -> None:
            cur.execute(
                "INSERT INTO agents (id, owner_id, name, kind) VALUES ('a', %s, 'a', 'script')",
                (owner,),
            )
            raise RuntimeError("no")

        monkeypatch.setitem(approvals.ACTIONS, "test", approvals.Action("t", "d", write_then_fail))
        request = _ask(store)
        refused, _ = store.approve_request(TEST_OWNER, request["id"], lambda codes: None)
        assert refused == Refused("action_failed")
        assert store.get_approval_requests(TEST_OWNER)[0]["state"] == "waiting"
        with store._pool.connection() as conn:
            assert conn.execute("SELECT id FROM agents WHERE id = 'a'").fetchone() is None

    @pytest.mark.parametrize("state", ["declined", "canceled"])
    def test_no_does_nothing(
        self, store: PostgresStore, monkeypatch: pytest.MonkeyPatch, state: Any
    ) -> None:
        def run(cur: psycopg.Cursor[Any], owner: str) -> None:
            raise AssertionError("ran")

        monkeypatch.setitem(approvals.ACTIONS, "test", approvals.Action("t", "d", run))
        row = store.decide_approval_request(TEST_OWNER, _ask(store)["id"], state)
        assert row is not None
        assert row["state"] == state

    def test_expired(self, store: PostgresStore, pg_dsn: str) -> None:
        request = _ask(store)
        _expire(pg_dsn, request["id"])
        assert store.get_approval_requests(TEST_OWNER)[0]["state"] == "expired"
        assert _approve(store, TEST_OWNER, request["id"]) is None

    def test_expired_ones_make_room(
        self, store: PostgresStore, pg_dsn: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(approvals, "MAX_WAITING", 1)
        request = _ask(store)
        assert store.create_approval_request(TEST_OWNER, "test") is None
        _expire(pg_dsn, request["id"])
        _ask(store)

    def test_limits(self, store: PostgresStore) -> None:
        request = _ask(store)
        lifetime = request["expires"] - request["created"]
        assert abs(lifetime - timedelta(hours=24)) < timedelta(minutes=1)
        for _ in range(19):
            _ask(store)
        assert store.create_approval_request(TEST_OWNER, "test") is None

    def test_another_user(self, store: PostgresStore) -> None:
        request = _ask(store)
        assert store.get_approval_requests("someone-else", request["id"]) == []
        assert _approve(store, "someone-else", request["id"]) is None
        assert store.get_approval_requests(TEST_OWNER)[0]["state"] == "waiting"

    def test_numbers_at_the_same_moment(self, store: PostgresStore) -> None:
        with ThreadPoolExecutor(8) as pool:
            rows = list(pool.map(lambda _: _ask(store), range(8)))
        assert sorted(r["number"] for r in rows) == list(range(1, 9))


def test_unclassified_is_destructive(store: PostgresStore) -> None:
    """An action that doesn't say, or that this server doesn't know, shows as destructive."""
    assert approvals.Action("t", "d", lambda cur, owner: None).destructive is True
    request = _ask(store, action="from-a-newer-server")
    shown = approvals.describe(request)
    assert (shown["title"], shown["destructive"]) == ("Unknown action", True)
    assert _approve(store, TEST_OWNER, request["id"]) is None
    assert store.get_approval_requests(TEST_OWNER)[0]["state"] == "waiting"
