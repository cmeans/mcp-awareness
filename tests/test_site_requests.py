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
"""Seeing, approving and declining requests on the site."""

from __future__ import annotations

from typing import Any, cast

import httpx2
import psycopg
import pytest

from mcp_awareness import approvals, caller
from mcp_awareness import server as server_mod
from mcp_awareness import site as site_mod
from mcp_awareness.postgres_store import PostgresStore
from mcp_awareness.schema import now_utc

from .conftest import TEST_OWNER
from .test_approvals import _ask, _expire
from .test_codes import KEY, _app_code, _notices, _post, _sign_in
from .test_site import SITE, Provider, _app
from .test_site import browser as browser
from .test_site import provider as provider

pytestmark = pytest.mark.anyio
HERE = {"id": "site", "basis": "site"}


@pytest.fixture(autouse=True)
def _key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server_mod, "SITE_CODES_KEY", KEY)


@pytest.fixture
async def backup(browser: httpx2.AsyncClient, provider: Provider) -> list[str]:
    """Signed in, with codes set up: the backup codes."""
    await _sign_in(browser, provider)
    secret = (await _post(browser, "setup")).json()["secret"]
    done = await _post(browser, "confirm", _app_code(secret, now_utc()))
    codes: list[str] = done.json()["backup_codes"]
    return codes


async def _answer(
    browser: httpx2.AsyncClient, request_id: str, answer: str, code: str = ""
) -> tuple[int, Any]:
    reply = await browser.post(
        f"/site/requests/{request_id}/{answer}", json={"code": code}, headers={"Origin": SITE}
    )
    return reply.status_code, reply.json()


async def _list(browser: httpx2.AsyncClient, query: str) -> tuple[list[int], bool]:
    page = (await browser.get(f"/site/requests?{query}")).json()
    return [entry["number"] for entry in page["entries"]], page["has_more"]


async def test_approving(
    browser: httpx2.AsyncClient, backup: list[str], store: PostgresStore
) -> None:
    with caller.acting_as(caller.Caller("dev", "key")):
        asked = _ask(store)
    one = (await browser.get(f"/site/requests/{asked['id']}")).json()
    assert (one["title"], one["state"], one["destructive"]) == ("Test request", "waiting", False)
    assert one["requested_by"] == {"id": "dev", "basis": "key"}
    assert "owner_id" not in one

    status, reply = await _answer(browser, asked["id"], "approve", "nope")
    assert (status, reply["error"]["code"], reply["error"]["tries_left"]) == (403, "wrong_code", 4)
    assert store.get_approval_requests(TEST_OWNER)[0]["state"] == "waiting"
    status, reply = await _answer(browser, asked["id"], "approve", backup[0])
    assert (status, reply["state"], reply["decided_by"]) == (200, "approved", HERE)
    assert reply["decided"] is not None

    # Again: it isn't done twice, and that doesn't use up a code.
    for answer in ("approve", "decline"):
        status, reply = await _answer(browser, asked["id"], answer, backup[1])
        assert (status, reply["error"]["code"]) == (409, "not_waiting")
        assert reply["error"]["message"] == "That request is no longer waiting."
        assert reply["error"]["request"]["state"] == "approved"
    status, reply = await _answer(browser, _ask(store)["id"], "approve", backup[0])
    assert (status, reply["error"]["code"]) == (403, "wrong_code")  # used up
    assert (await _answer(browser, _ask(store)["id"], "approve", backup[1]))[0] == 200


async def test_a_code_still_on_the_phone(
    browser: httpx2.AsyncClient, provider: Provider, store: PostgresStore
) -> None:
    await _sign_in(browser, provider)
    code = _app_code((await _post(browser, "setup")).json()["secret"], now_utc())
    assert (await _post(browser, "confirm", code)).status_code == 200
    status, reply = await _answer(browser, _ask(store)["id"], "approve", code)
    assert (status, reply["error"]["code"]) == (403, "code_used")
    assert "Wait for the next one" in reply["error"]["message"]
    assert store.get_approval_requests(TEST_OWNER)[0]["state"] == "waiting"


async def test_declining_takes_no_code(
    browser: httpx2.AsyncClient, provider: Provider, store: PostgresStore
) -> None:
    await _sign_in(browser, provider)
    asked = _ask(store)
    status, reply = await _answer(browser, asked["id"], "approve", "123456")
    assert (status, reply["error"]["code"]) == (409, "codes_not_set_up")
    status, reply = await _answer(browser, asked["id"], "decline")
    assert (status, reply["state"], reply["decided_by"]) == (200, "declined", HERE)


async def test_the_lists(
    browser: httpx2.AsyncClient,
    provider: Provider,
    store: PostgresStore,
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _sign_in(browser, provider)
    asked = [_ask(store) for _ in range(5)]
    store.decide_approval_request(TEST_OWNER, asked[0]["id"], "canceled")
    _expire(pg_dsn, asked[1]["id"])
    assert await _list(browser, "state=waiting") == ([5, 4, 3], False)
    assert await _list(browser, "state=answered") == ([2, 1], False)
    assert await _list(browser, "state=waiting&limit=2") == ([5, 4], True)
    assert await _list(browser, "state=waiting&limit=2&offset=2") == ([3], False)
    for query in ("", "state=all", "state=waiting&limit=-1", "state=waiting&offset=x"):
        reply = await browser.get(f"/site/requests?{query}")
        assert (reply.status_code, reply.json()["error"]["code"]) == (400, "bad_request")
    # An expired one can't be answered.
    for answer in ("approve", "decline"):
        status, reply = await _answer(browser, asked[1]["id"], answer, "123456")
        assert (status, reply["error"]["request"]["state"]) == (409, "expired")
    monkeypatch.setattr(approvals, "MAX_WAITING", 200)
    for _ in range(105):
        _ask(store)
    numbers, more = await _list(browser, "state=waiting")
    assert (len(numbers), more) == (10, True)
    numbers, more = await _list(browser, "state=waiting&limit=999")
    assert (len(numbers), more) == (100, True)


async def test_five_wrong_codes(
    browser: httpx2.AsyncClient, backup: list[str], store: PostgresStore
) -> None:
    asked = _ask(store)
    told = len(_notices(store))
    replies = [await _answer(browser, asked["id"], "approve", "nope") for _ in range(5)]
    assert [status for status, _ in replies] == [403] * 4 + [429]
    status, reply = await _answer(browser, asked["id"], "approve", backup[0])
    assert (status, reply["error"]["code"]) == (429, "locked")
    assert len(_notices(store)) == told + 1
    assert (await _answer(browser, asked["id"], "decline"))[0] == 200


async def test_the_action_fails(
    browser: httpx2.AsyncClient,
    backup: list[str],
    store: PostgresStore,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(cur: psycopg.Cursor[Any], owner: str) -> None:
        cur.execute("SELECT 1 / 0")

    asked = _ask(store)
    with monkeypatch.context() as broken:
        broken.setitem(approvals.ACTIONS, "test", approvals.Action("t", "d", fail))
        status, reply = await _answer(browser, asked["id"], "approve", backup[0])
    assert (status, reply["error"]["code"]) == (500, "action_failed")
    assert store.get_approval_requests(TEST_OWNER)[0]["state"] == "waiting"
    # The code was used all the same.
    assert (await _answer(browser, asked["id"], "approve", backup[0]))[0] == 403
    assert "approved action 'test' failed" in caplog.text
    assert (await _answer(browser, asked["id"], "approve", backup[1]))[0] == 200


async def test_the_connection_is_lost_during_the_action(
    browser: httpx2.AsyncClient,
    backup: list[str],
    store: PostgresStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def cut(cur: psycopg.Cursor[Any], owner: str) -> None:
        cur.execute("SELECT pg_terminate_backend(pg_backend_pid())")

    asked = _ask(store)
    with monkeypatch.context() as broken:
        broken.setitem(approvals.ACTIONS, "test", approvals.Action("t", "d", cut))
        status, reply = await _answer(browser, asked["id"], "approve", backup[0])
    assert (status, reply["error"]["code"]) == (503, "unavailable")
    # Everything is undone, so the same code still works.
    assert (await _answer(browser, asked["id"], "approve", backup[0]))[0] == 200


async def test_a_server_without_codes(
    provider: Provider,
    browser: httpx2.AsyncClient,
    store: PostgresStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server_mod, "SITE_CODES_KEY", "")
    transport = httpx2.ASGITransport(app=_app(provider, monkeypatch))
    asked = _ask(store)
    async with httpx2.AsyncClient(transport=transport, base_url=SITE) as client:
        await _sign_in(client, provider)
        status, reply = await _answer(client, asked["id"], "approve", "123456")
        assert (status, reply["error"]["code"]) == (409, "codes_not_set_up")
        assert (await _answer(client, asked["id"], "decline"))[0] == 200


async def test_canceled_at_the_same_moment(store: PostgresStore) -> None:
    asked = _ask(store)

    def cancel(codes: dict[str, Any]) -> None:
        store.decide_approval_request(TEST_OWNER, asked["id"], "canceled")

    refused, row = store.approve_request(TEST_OWNER, asked["id"], cancel)
    assert refused is not None and row is not None
    assert (refused.code, row["state"]) == ("not_waiting", "canceled")

    # Or deleted, with the user.
    asked = _ask(store)

    def delete(codes: dict[str, Any]) -> None:
        with store._pool.connection() as conn:
            conn.execute("DELETE FROM approval_requests WHERE id = %s", (asked["id"],))

    refused, row = store.approve_request(TEST_OWNER, asked["id"], delete)
    assert refused is not None and (refused.code, row) == ("not_found", None)
    with pytest.raises(ValueError, match="takes a code"):
        store.decide_approval_request(TEST_OWNER, asked["id"], cast(Any, "approved"))


async def test_somebody_elses(
    browser: httpx2.AsyncClient, backup: list[str], store: PostgresStore
) -> None:
    other = _ask(store, owner="someone-else")
    try:
        for request_id in (other["id"], "none"):
            reply = await browser.get(f"/site/requests/{request_id}")
            assert (reply.status_code, reply.json()["error"]["code"]) == (404, "not_found")
            for answer in ("approve", "decline"):
                status, body = await _answer(browser, request_id, answer, backup[0])
                assert (status, body["error"]["code"]) == (404, "not_found")
        assert await _list(browser, "state=waiting") == ([], False)
        assert store.get_approval_requests("someone-else")[0]["state"] == "waiting"
    finally:
        store.clear("someone-else")


async def test_who_may_ask(browser: httpx2.AsyncClient, store: PostgresStore) -> None:
    """Signed out, from another site, or by a link: nothing is shown or changed."""
    asked = _ask(store)
    path = f"/site/requests/{asked['id']}"
    for reply in (
        await browser.get("/site/requests?state=waiting"),
        await browser.get(path),
        await browser.post(f"{path}/approve", headers={"Origin": SITE}),
        await browser.post(f"{path}/decline", headers={"Origin": SITE}),
    ):
        assert (reply.status_code, reply.json()["error"]["code"]) == (401, "signed_out")
    for answer in ("approve", "decline"):
        assert (await browser.post(f"{path}/{answer}")).status_code == 403
        assert (await browser.get(f"{path}/{answer}")).status_code == 405
    assert (await browser.get(f"{path}/undo")).status_code == 404
    assert store.get_approval_requests(TEST_OWNER)[0]["state"] == "waiting"


async def test_the_database_is_down(
    browser: httpx2.AsyncClient,
    backup: list[str],
    store: PostgresStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = f"/site/requests/{_ask(store)['id']}"

    def fail(*_: Any) -> None:
        raise psycopg.OperationalError("down")

    for name in ("get_approval_requests", "decide_approval_request", "approve_request"):
        monkeypatch.setattr(server_mod.store, name, fail)
    origin = {"Origin": SITE}
    for reply in (
        await browser.get("/site/requests?state=waiting"),
        await browser.get(path),
        await browser.post(f"{path}/approve", headers=origin),
        await browser.post(f"{path}/decline", headers=origin),
    ):
        assert (reply.status_code, reply.json()["error"]["code"]) == (503, "unavailable")
    monkeypatch.setattr(site_mod, "_BODY_SECONDS", 0)
    assert (await browser.post(f"{path}/approve", headers=origin)).status_code == 400
