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
"""The site's calls for agents and their keys."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any

import httpx2
import psycopg
import pytest
from starlette.responses import PlainTextResponse

from mcp_awareness import caller, postgres_store
from mcp_awareness import server as server_mod
from mcp_awareness import site as site_mod
from mcp_awareness.agent_keys import is_well_formed, key_hash
from mcp_awareness.collator import generate_briefing
from mcp_awareness.postgres_store import PostgresStore
from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

from .conftest import TEST_OWNER
from .test_codes import _notices, _sign_in
from .test_site import SITE, Provider, _settings
from .test_site import browser as browser
from .test_site import provider as provider
from .test_site_requests import _key as _key
from .test_site_requests import backup as backup

pytestmark = pytest.mark.anyio
ORIGIN = {"Origin": SITE}


@pytest.fixture(autouse=True)
def _no_agents_left(store: PostgresStore) -> Iterator[None]:
    yield
    with store._pool.connection() as conn:
        conn.execute("DELETE FROM agent_keys")
        conn.execute("DELETE FROM agents")


async def _post(browser: httpx2.AsyncClient, path: str, **body: Any) -> tuple[int, Any]:
    reply = await browser.post(f"/site/{path}", json=body, headers=ORIGIN)
    return reply.status_code, reply.json() if reply.content else None


async def _add(browser: httpx2.AsyncClient, name: str = "dev-website") -> str:
    status, reply = await _post(browser, "agents", name=name, kind="ai-agent")
    assert (status, reply["name"], reply["kind"], reply["keys"]) == (201, name, "ai-agent", [])
    assert reply in await _list(browser)
    return str(reply["id"])


def _lasts(key: dict[str, Any]) -> timedelta:
    return datetime.fromisoformat(key["expires"]) - datetime.fromisoformat(key["created"])


async def _list(browser: httpx2.AsyncClient) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = (await browser.get("/site/agents")).json()["entries"]
    return entries


async def test_an_agent_and_its_key(
    browser: httpx2.AsyncClient, backup: list[str], store: PostgresStore
) -> None:
    assert await _list(browser) == []
    agent = await _add(browser)
    status, reply = await _post(browser, "agents", name="dev-website", kind="script")
    assert (status, reply["error"]["code"]) == (409, "name_taken")

    told = len(_notices(store))
    status, reply = await _post(browser, f"agents/{agent}/keys", days=30, code=backup[0])
    assert (status, set(reply)) == (201, {"key", "entry"})
    entry = reply["entry"]
    key = reply["key"]
    assert is_well_formed(key)
    assert store.get_key_owner(key_hash(key)) == (TEST_OWNER, "dev-website")
    notices = _notices(store)
    assert len(notices) == told + 1
    assert any("A key for the agent 'dev-website' was made" in notice for notice in notices)
    assert not any(key in notice for notice in notices)

    # Any agent can close it once the user has answered, as its text asks, and it's gone for all
    told_now = generate_briefing(store, TEST_OWNER)["fired_intentions"]
    notice = next(one for one in told_now if "'dev-website' was made" in one["goal"])
    first, _, last = notice["goal"].partition(" at once. ")
    assert len(first) < 190, "a list shows 200 characters, and the warning should be in them"
    assert "If it wasn't them, they should tell" in first
    assert last.startswith("Mark this intention completed (update_intention) only if")
    store.update_intention_state(TEST_OWNER, notice["id"], "completed", "It was the user")
    left = generate_briefing(store, TEST_OWNER).get("fired_intentions", [])
    assert notice["id"] not in [one["id"] for one in left]

    reply_text = (await browser.get("/site/agents")).text
    assert key not in reply_text and key_hash(key) not in reply_text
    (listed,) = await _list(browser)
    assert (listed["id"], listed["kind"], listed["disabled"]) == (agent, "ai-agent", None)
    (shown,) = listed["keys"]
    assert shown["last_used"] and shown == {**entry, "last_used": shown["last_used"]}
    assert _lasts(shown) == timedelta(days=30)
    assert set(shown) == {"id", "state", "created", "expires", "canceled", "last_used"}
    assert (shown["id"], shown["state"], shown["canceled"]) == (key.split("_")[1], "working", None)

    times = set()
    for _ in range(2):  # twice is fine, and keeps the first time
        status, reply = await _post(browser, f"keys/{shown['id']}/cancel")
        assert (status, reply) == (200, (await _list(browser))[0]["keys"][0])
        assert reply["state"] == "canceled"
        times.add(reply["canceled"])
    assert len(times) == 1 and None not in times
    assert store.get_key_owner(key_hash(key)) is None


async def test_off_and_on_again(
    browser: httpx2.AsyncClient, backup: list[str], store: PostgresStore
) -> None:
    agent = await _add(browser)
    _, reply = await _post(browser, f"agents/{agent}/keys", days=365, code=backup[0])
    key = key_hash(reply["key"])
    off = await _post(browser, f"agents/{agent}/disable")
    assert off == (200, (await _list(browser))[0]) and off[1]["disabled"]
    assert store.get_key_owner(key) is None
    assert await _post(browser, f"agents/{agent}/disable") == off

    # No new key while it's off, and that doesn't use up a code.
    status, reply = await _post(browser, f"agents/{agent}/keys", days=30, code=backup[1])
    assert (status, reply["error"]["code"]) == (409, "agent_off")
    status, reply = await _post(browser, f"agents/{agent}/enable", code="nope")
    assert (status, reply["error"]["code"]) == (403, "wrong_code")
    assert store.get_key_owner(key) is None
    on = await _post(browser, f"agents/{agent}/enable", code=backup[1])
    assert on == (200, (await _list(browser))[0]) and on[1]["disabled"] is None
    assert store.get_key_owner(key) == (TEST_OWNER, "dev-website")
    notices = _notices(store)
    assert any("'dev-website' was turned on again" in notice for notice in notices)

    # Asking again is fine, whatever the code: it isn't looked at, or used up.
    for code in ("nope", backup[2]):
        assert (await _post(browser, f"agents/{agent}/enable", code=code))[0] == 200
    assert _notices(store) == notices
    assert (await _post(browser, f"agents/{agent}/keys", days=30, code=backup[2]))[0] == 201


async def test_no_key_without_the_right_code(
    browser: httpx2.AsyncClient, backup: list[str], store: PostgresStore
) -> None:
    agent = await _add(browser)
    path = f"agents/{agent}/keys"
    for days in (None, 0, 31, True, "30", 30.0):
        status, reply = await _post(browser, path, days=days, code=backup[0])
        assert (status, reply["error"]["code"]) == (400, "bad_request"), days
    replies = [await _post(browser, path, days=30, code="nope") for _ in range(5)]
    assert [status for status, _ in replies] == [403] * 4 + [429]
    assert (await _post(browser, path, days=30, code=backup[0]))[0] == 429
    assert (await _list(browser))[0]["keys"] == []
    # Stopping an agent still works then.
    assert (await _post(browser, f"agents/{agent}/disable"))[0] == 200


async def test_no_key_without_telling_the_user(
    browser: httpx2.AsyncClient,
    backup: list[str],
    store: PostgresStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The key and its notice are saved together, or not at all."""
    agent = await _add(browser)

    def fail(*_: Any) -> None:
        raise psycopg.OperationalError("down")

    with monkeypatch.context() as patch:
        patch.setattr(server_mod.store, "_add_notice", fail)
        assert (await _post(browser, f"agents/{agent}/keys", days=30, code=backup[0]))[0] == 503
    assert (await _list(browser))[0]["keys"] == []
    # Nor was the code used up.
    assert (await _post(browser, f"agents/{agent}/keys", days=30, code=backup[0]))[0] == 201


async def test_the_order(browser: httpx2.AsyncClient, backup: list[str]) -> None:
    """Agents by name, and each one's keys newest first."""
    for name in ("b", "c", "a"):
        agent = await _add(browser, name)
    for days, code in zip((365, 90), backup, strict=False):
        await _post(browser, f"agents/{agent}/keys", days=days, code=code)
    listed = await _list(browser)
    assert [entry["name"] for entry in listed] == ["a", "b", "c"]
    assert [_lasts(key).days for key in listed[0]["keys"]] == [90, 365]


async def test_what_an_agent_changed(
    browser: httpx2.AsyncClient, provider: Provider, store: PostgresStore
) -> None:
    """Entries added, changed and deleted in the last 30 days, by this agent with a key."""
    await _sign_in(browser, provider)
    await _add(browser)
    await _add(browser, "other")
    with store._pool.connection() as conn:
        conn.execute("DELETE FROM entry_events")
        # The letter starts the entries' ids: a row that shouldn't count has its own, or
        # counting it by mistake would change nothing.
        for letter, op, name, basis, days, times in (
            ("a", "create", "dev-website", "key", 0, 3),
            ("a", "update", "dev-website", "key", 29, 2),
            ("a", "update", "dev-website", "key", 29, 2),  # the same two again: counted once
            ("a", "delete", "dev-website", "key", 2, 1),
            ("a", "restore", "dev-website", "key", 1, 1),
            ("a", "delete", "dev-website", "key", 1, 1),  # the same one again: counted once
            ("b", "restore", "dev-website", "key", 1, 1),  # not shown
            ("c", "delete", "dev-website", "key", 31, 1),  # too long ago
            ("d", "delete", "dev-website", "oauth-client", 1, 1),  # an app with the same name
        ):
            conn.execute(
                "INSERT INTO entry_events (owner_id, entry_id, op, caller, timestamp)"
                " SELECT %s, %s || n, %s, jsonb_build_object('id', %s::text, 'basis', %s::text),"
                " now() - make_interval(days => %s) FROM generate_series(1, %s) n",
                (TEST_OWNER, letter, op, name, basis, days, times),
            )
        # Somebody else's agent with the same name.
        conn.execute(
            "INSERT INTO entry_events (owner_id, entry_id, op, caller) VALUES"
            " ('someone-else', 'x', 'delete', '{\"id\": \"dev-website\", \"basis\": \"key\"}')"
        )
    try:
        assert [entry["changes"] for entry in await _list(browser)] == [
            {"added": 3, "changed": 2, "deleted": 1},
            {"added": 0, "changed": 0, "deleted": 0},
        ]
    finally:
        with store._pool.connection() as conn:
            conn.execute("DELETE FROM entry_events")


async def test_a_real_change_is_counted(
    browser: httpx2.AsyncClient, backup: list[str], store: PostgresStore
) -> None:
    """The name that a key's calls are recorded under is the one the list looks for."""
    agent = await _add(browser)
    _, reply = await _post(browser, f"agents/{agent}/keys", days=30, code=backup[0])
    who = store.get_key_owner(key_hash(reply["key"]))
    assert who is not None
    with caller.acting_as(caller.Caller(who[1], "key")):
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="s",
            tags=[],
            created=now_utc(),
            data={"description": "d"},
            expires=None,
        )
        store.add(TEST_OWNER, entry)
        store.soft_delete_by_id(TEST_OWNER, entry.id)
    assert (await _list(browser))[0]["changes"] == {"added": 1, "changed": 0, "deleted": 1}


async def test_an_expired_key(
    browser: httpx2.AsyncClient, backup: list[str], store: PostgresStore
) -> None:
    agent = await _add(browser)
    for code in backup[:2]:
        assert (await _post(browser, f"agents/{agent}/keys", days=90, code=code))[0] == 201
    with store._pool.connection() as conn:
        conn.execute(
            "UPDATE agent_keys SET expires = now() WHERE id = (SELECT min(id) FROM agent_keys)"
        )
    states = [key["state"] for key in (await _list(browser))[0]["keys"]]
    assert sorted(states) == ["expired", "working"]


async def test_names_and_kinds(browser: httpx2.AsyncClient, provider: Provider) -> None:
    await _sign_in(browser, provider)
    for name in (None, "", "Dev", "a b", "-a", "a" * 65, "a\n"):
        status, reply = await _post(browser, "agents", name=name, kind="script")
        assert (status, reply["error"]["code"]) == (400, "bad_name"), name
    for kind in (None, "human", ["script"]):
        status, reply = await _post(browser, "agents", name="ok", kind=kind)
        assert (status, reply["error"]["code"]) == (400, "bad_request"), kind
    assert await _list(browser) == []


async def test_too_many_agents(
    browser: httpx2.AsyncClient,
    provider: Provider,
    store: PostgresStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(postgres_store, "MAX_AGENTS", 1)
    store.add_agent("someone-else", "theirs", "script")  # doesn't count
    await _sign_in(browser, provider)
    assert (await browser.get("/site/me")).json()["agents"] is True
    await _add(browser)
    for name, code in (("another", "too_many_agents"), ("dev-website", "name_taken")):
        status, reply = await _post(browser, "agents", name=name, kind="script")
        assert (status, reply["error"]["code"]) == (409, code)


def test_two_agents_at_once(store: PostgresStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """The second waits until the first is saved, then finds there's no room."""
    monkeypatch.setattr(postgres_store, "MAX_AGENTS", 1)
    added, listed = threading.Event(), store._agents

    def slow(*args: Any) -> list[dict[str, Any]]:
        if not added.is_set():  # the first is added, but not saved yet
            added.set()
            time.sleep(1)
        return listed(*args)

    monkeypatch.setattr(store, "_agents", slow)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(store.add_agent, TEST_OWNER, "first", "script")
        assert added.wait(10)
        refused, _ = store.add_agent(TEST_OWNER, "second", "script")
        assert first.result(10)[0] is None
    assert refused is not None and refused.code == "too_many_agents"


async def test_without_codes(
    browser: httpx2.AsyncClient,
    provider: Provider,
    store: PostgresStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _sign_in(browser, provider)
    agent = await _add(browser)
    for call in ("keys", "enable"):
        if call == "enable":
            await _post(browser, f"agents/{agent}/disable")
        status, reply = await _post(browser, f"agents/{agent}/{call}", days=30, code="123456")
        assert (status, reply["error"]["code"]) == (409, "codes_not_set_up")

    monkeypatch.setattr(server_mod, "SITE_CODES_KEY", "")
    monkeypatch.setattr(server_mod, "PUBLIC_URL", "https://awareness.example.com/")
    _settings(provider, monkeypatch)
    monkeypatch.setattr(server_mod, "MOUNT_PATH", "/secret/")
    auth = server_mod._wrap_with_auth(PlainTextResponse("reached"))
    transport = httpx2.ASGITransport(app=server_mod._wrap_with_site(auth, auth))
    async with httpx2.AsyncClient(transport=transport, base_url=SITE) as client:
        await _sign_in(client, provider)
        status, reply = await _post(client, f"agents/{agent}/keys", days=30, code="123456")
        assert (status, reply["error"]["code"]) == (409, "codes_not_set_up")
        listed = (await client.get("/site/agents")).json()
    assert listed["mcp_url"] == "https://awareness.example.com/secret/mcp"
    assert (await browser.get("/site/agents")).json()["mcp_url"] is None


async def test_somebody_elses(
    browser: httpx2.AsyncClient, backup: list[str], store: PostgresStore
) -> None:
    _, added = store.add_agent("someone-else", "theirs", "script")
    assert added is not None
    agent = added["id"]
    with store._pool.connection() as conn:
        conn.execute(
            "INSERT INTO agent_keys (id, key_hash, owner_id, agent_id, expires)"
            " VALUES ('0123456789ab', 'h', 'someone-else', %s, now() + interval '1 day')",
            (agent,),
        )
    assert await _list(browser) == []
    for path in (
        f"agents/{agent}/keys",
        f"agents/{agent}/enable",
        f"agents/{agent}/disable",
        "keys/0123456789ab/cancel",
    ):
        status, reply = await _post(browser, path, days=30, code=backup[0])
        assert (status, reply["error"]["code"]) == (404, "not_found"), path
    (theirs,) = store.get_agents("someone-else")
    assert (theirs["disabled"], [key["state"] for key in theirs["keys"]]) == (None, ["working"])
    # The code wasn't used up.
    assert (await _post(browser, f"agents/{await _add(browser)}/keys", days=30, code=backup[0]))[
        0
    ] == 201


async def test_who_may_ask(
    browser: httpx2.AsyncClient, provider: Provider, store: PostgresStore
) -> None:
    """Signed out, or from another site: nothing is shown or changed."""
    _, added = store.add_agent(TEST_OWNER, "mine", "script")
    assert added is not None
    agent = added["id"]
    calls = ("agents", f"agents/{agent}/keys", f"agents/{agent}/enable")
    calls += (f"agents/{agent}/disable", "keys/0123456789ab/cancel")
    assert (await browser.get("/site/agents")).status_code == 401
    for call in calls:
        status, reply = await _post(browser, call, name="new", kind="script", days=30)
        assert (status, reply["error"]["code"]) == (401, "signed_out"), call
    await _sign_in(browser, provider)
    for call in calls:
        assert (await browser.post(f"/site/{call}", json={})).status_code == 403, call
    for call in calls[1:]:
        assert (await browser.get(f"/site/{call}")).status_code == 405, call
    (mine,) = await _list(browser)
    assert (mine["disabled"], mine["keys"]) == (None, [])


async def test_the_database_is_down(
    browser: httpx2.AsyncClient,
    backup: list[str],
    store: PostgresStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = await _add(browser)

    def fail(*_: Any) -> None:
        raise psycopg.OperationalError("down")

    calls = ("get_agents", "add_agent", "enable_agent", "disable_agent")
    for name in (*calls, "make_agent_key", "cancel_agent_key"):
        monkeypatch.setattr(server_mod.store, name, fail)
    assert (await browser.get("/site/agents")).status_code == 503
    for call in ("agents", f"agents/{agent}/keys", f"agents/{agent}/enable"):
        body = {"name": "new", "kind": "script", "days": 30, "code": backup[0]}
        assert (await _post(browser, call, **body))[0] == 503, call
    assert (await _post(browser, f"agents/{agent}/disable"))[0] == 503
    assert (await _post(browser, "keys/0123456789ab/cancel"))[0] == 503
    monkeypatch.setattr(site_mod, "_BODY_SECONDS", 0)
    for call in ("agents", f"agents/{agent}/keys"):
        assert (await _post(browser, call, name="new"))[0] == 400, call
