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

"""The server records who created and changed each entry (#421)."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import psycopg
import pytest

import mcp_awareness.server as server_mod
from mcp_awareness import caller
from mcp_awareness.agent_keys import key_hash, new_key
from mcp_awareness.caller import SERVER, Caller, acting_as
from mcp_awareness.collator import generate_briefing
from mcp_awareness.middleware import AuthMiddleware
from mcp_awareness.postgres_store import PostgresStore
from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

OWNER = "alice"
DEV = Caller("dev", "key")
QA = Caller("qa", "key")
_DEV = {"id": "dev", "basis": "key"}
_QA = {"id": "qa", "basis": "key"}
_SECRET = "test-secret-for-entry-writers-0123456789"


@pytest.fixture(autouse=True)
def _clean(store: PostgresStore) -> Iterator[None]:
    yield
    store.clear(OWNER)


def _entry(entry_type: EntryType = EntryType.NOTE, **kwargs: Any) -> Entry:
    data = kwargs.pop("data", {"description": "d"})
    return Entry(
        id=make_id(),
        type=entry_type,
        source="s",
        tags=["t"],
        created=now_utc(),
        data=data,
        **kwargs,
    )


def _add(store: PostgresStore, who: Caller | None = DEV, **kwargs: Any) -> str:
    with acting_as(who):
        return store.add(OWNER, _entry(**kwargs)).id


def _get(store: PostgresStore, entry_id: str) -> Entry:
    entry = store.get_entry_by_id(OWNER, entry_id)
    assert entry is not None
    return entry


def _events(dsn: str, entry_id: str | None = None) -> list[tuple[str, str | None]]:
    with psycopg.connect(dsn) as conn:
        rows = conn.execute(
            "SELECT op, caller->>'id' FROM entry_events "
            "WHERE owner_id = %s AND (%s::text IS NULL OR entry_id = %s) ORDER BY id",
            (OWNER, entry_id, entry_id),
        ).fetchall()
    return [(op, who) for op, who in rows]


class TestRecorded:
    def test_create_and_update(self, store: PostgresStore, pg_dsn: str) -> None:
        entry_id = _add(store)
        entry = _get(store, entry_id)
        assert (entry.created_by, entry.updated_by) == (_DEV, None)
        with acting_as(QA):
            store.update_entry(OWNER, entry_id, {"description": "new"})
        entry = _get(store, entry_id)
        assert (entry.created_by, entry.updated_by) == (_DEV, _QA)
        assert entry.to_dict()["updated_by"] == entry.to_list_dict()["updated_by"] == _QA
        assert _events(pg_dsn, entry_id) == [("create", "dev"), ("update", "qa")]

    def test_a_change_by_an_unknown_caller_is_not_credited_to_the_last_one(
        self, store: PostgresStore, pg_dsn: str
    ) -> None:
        entry_id = _add(store)
        with acting_as(QA):
            store.update_entry(OWNER, entry_id, {"description": "2"})
        store.update_entry(OWNER, entry_id, {"description": "3"})
        entry = _get(store, entry_id)
        assert entry.updated_by is None and "updated_by" not in entry.to_dict()
        assert _events(pg_dsn, entry_id)[-1] == ("update", None)

    def test_nothing_changed_nothing_recorded(self, store: PostgresStore, pg_dsn: str) -> None:
        with acting_as(DEV):
            entry, _ = store.upsert_by_logical_key(OWNER, "s", "k", _entry(logical_key="k"))
        with acting_as(QA):
            same, created = store.upsert_by_logical_key(OWNER, "s", "k", _entry(logical_key="k"))
        assert not created and same.id == entry.id
        assert _get(store, entry.id).updated_by is None
        assert _events(pg_dsn, entry.id) == [("create", "dev")]

    def test_upsert_by_logical_key(self, store: PostgresStore, pg_dsn: str) -> None:
        with acting_as(DEV):
            entry, _ = store.upsert_by_logical_key(OWNER, "s", "k", _entry(logical_key="k"))
        with acting_as(QA):
            store.upsert_by_logical_key(
                OWNER, "s", "k", _entry(logical_key="k", data={"description": "new"})
            )
        assert _get(store, entry.id).updated_by == _QA
        assert _events(pg_dsn, entry.id) == [("create", "dev"), ("update", "qa")]

    def test_delete_and_restore_do_not_count_as_edits(
        self, store: PostgresStore, pg_dsn: str
    ) -> None:
        entry_id = _add(store)
        with acting_as(QA):
            store.soft_delete_by_id(OWNER, entry_id)
            store.restore_by_id(OWNER, entry_id)
            store.soft_delete_by_tags(OWNER, ["t"])
        with acting_as(DEV):
            store.restore_by_tags(OWNER, ["t"])
            store.soft_delete_by_source(OWNER, "s")
            store.restore_by_id(OWNER, entry_id)
        entry = _get(store, entry_id)
        assert (entry.created_by, entry.updated_by) == (_DEV, None)
        assert _events(pg_dsn, entry_id) == [
            ("create", "dev"),
            ("delete", "qa"),
            ("restore", "qa"),
            ("delete", "qa"),
            ("restore", "dev"),
            ("delete", "dev"),
            ("restore", "dev"),
        ]

    def test_alert_and_preference_upserts(self, store: PostgresStore, pg_dsn: str) -> None:
        with acting_as(DEV):
            alert = store.upsert_alert(OWNER, "nas", [], "a", {"alert_id": "a", "message": "1"})
            pref = store.upsert_preference(
                OWNER, "k", "global", [], {"key": "k", "scope": "global", "value": "1"}
            )
        with acting_as(QA):
            store.upsert_alert(OWNER, "nas", [], "a", {"alert_id": "a", "message": "2"})
            store.upsert_preference(
                OWNER, "k", "global", [], {"key": "k", "scope": "global", "value": "2"}
            )
        for entry in (alert, pref):
            assert _get(store, entry.id).updated_by == _QA
            assert _events(pg_dsn, entry.id) == [("create", "dev"), ("update", "qa")]

    def test_updated_by_goes_with_updated(self, store: PostgresStore, pg_dsn: str) -> None:
        """An alert reported again unchanged is newer, by whoever sent it, but no change."""
        data = {"alert_id": "a", "message": "1"}
        with acting_as(DEV):
            alert = store.upsert_alert(OWNER, "nas", [], "a", data)
        with acting_as(QA):
            store.upsert_alert(OWNER, "nas", [], "a", data)
        entry = _get(store, alert.id)
        assert entry.updated is not None and entry.updated_by == _QA
        assert _events(pg_dsn, alert.id) == [("create", "dev")]

    def test_language_counts_as_a_change(self, store: PostgresStore, pg_dsn: str) -> None:
        entry_id = _add(store)
        with acting_as(QA):
            store.update_entry(OWNER, entry_id, {"language": "french"})
        assert _get(store, entry_id).updated_by == _QA
        assert _events(pg_dsn, entry_id)[-1] == ("update", "qa")

    def test_status_says_who_reported_it_but_keeps_no_history(
        self, store: PostgresStore, pg_dsn: str
    ) -> None:
        """A status is replaced at every report, often every few minutes."""
        with acting_as(DEV):
            for _ in range(2):
                store.upsert_status(OWNER, "nas", [], {"ttl_sec": 60})
        status = store.get_latest_status(OWNER, "nas")
        assert status is not None and status.created_by == _DEV
        assert _events(pg_dsn) == []

    def test_a_schema_says_who_registered_it(self, store: PostgresStore) -> None:
        with acting_as(DEV):
            store.add(OWNER, _entry(EntryType.SCHEMA, logical_key="s:1"))
        found = store.find_schema(OWNER, "s:1")
        assert found is not None and found.created_by == _DEV

    def test_a_caller_cannot_write_the_name_itself(self, store: PostgresStore, pg_dsn: str) -> None:
        entry_id = _add(store)
        with psycopg.connect(pg_dsn) as conn:
            conn.execute(
                "UPDATE entries SET created_by = '{}', updated_by = '{}' WHERE id = %s", (entry_id,)
            )
        entry = _get(store, entry_id)
        assert (entry.created_by, entry.updated_by) == (_DEV, None)

    def test_the_caller_does_not_stay_on_the_connection(self, store: PostgresStore) -> None:
        for _ in range(5):
            _add(store)
        assert _get(store, _add(store, None)).created_by is None


class TestTheServerItself:
    def test_reading_a_briefing_does_not_make_the_reader_the_writer(
        self, store: PostgresStore, pg_dsn: str
    ) -> None:
        due = {"goal": "g", "state": "pending", "deliver_at": "2020-01-01T00:00:00+00:00"}
        entry_id = _add(store, entry_type=EntryType.INTENTION, data=due)
        with acting_as(QA):
            generate_briefing(store, OWNER)
            assert caller.current.get() == QA
        entry = _get(store, entry_id)
        assert entry.data["state"] == "fired"
        assert entry.updated_by == {"id": SERVER.id, "basis": "server"}

    def test_health_reports(self, store: PostgresStore, monkeypatch: pytest.MonkeyPatch) -> None:
        """They're written in a thread that doesn't know the caller."""
        seen: list[Caller | None] = []
        fake = MagicMock()
        fake.upsert_status.side_effect = lambda *_, **__: seen.append(caller.current.get())
        monkeypatch.setattr(server_mod, "store", fake)
        worker = threading.Thread(
            target=server_mod._write_health, args=((), {"inventory": {}, "metrics": {}})
        )
        worker.start()
        worker.join(10)
        assert seen == [SERVER]

    def test_cleanup(self, store: PostgresStore, pg_dsn: str) -> None:
        store.upsert_preference(
            OWNER,
            "auto_cleanup",
            "global",
            [],
            {"key": "auto_cleanup", "value": "true", "scope": "global"},
        )
        entry_id = _add(store, expires=datetime.now(UTC) - timedelta(days=1))
        with acting_as(QA):
            store._last_cleanup = 0
            store._cleanup_interval = 0
            store._cleanup_expired()
        assert store._cleanup_thread is not None
        store._cleanup_thread.join(10)
        assert _events(pg_dsn, entry_id) == [("create", "dev"), ("purge", SERVER.id)]


class _Validator:
    def __init__(self, **claims: str) -> None:
        self.claims = claims

    def validate(self, _: str) -> dict[str, str]:
        return {"owner_id": OWNER, **self.claims}


async def _seen_by_the_app(
    monkeypatch: pytest.MonkeyPatch, token: str, **claims: str
) -> Caller | None:
    seen: list[Caller | None] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        seen.append(caller.current.get())
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b""}

    async def send(_: Any) -> None:
        pass

    store = MagicMock()
    store.get_key_owner.return_value = (OWNER, "dev")
    monkeypatch.setattr(server_mod, "store", store)
    monkeypatch.setattr(AuthMiddleware, "resolve_user", lambda *_: OWNER)
    middleware = AuthMiddleware(app, _SECRET, oauth_validator=_Validator(**claims))
    scope = {
        "type": "http",
        "path": "/mcp",
        "method": "POST",
        "headers": [(b"authorization", f"Bearer {token}".encode())],
    }
    with acting_as(QA):  # left over from an earlier request
        await middleware(scope, receive, send)
    return seen[0]


class TestSignIn:
    @pytest.mark.anyio
    async def test_named_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert await _seen_by_the_app(monkeypatch, new_key()[1]) == DEV

    @pytest.mark.anyio
    async def test_oauth_app(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen = await _seen_by_the_app(monkeypatch, "oauth", client_id="https://claude.ai/x")
        assert seen == Caller("https://claude.ai/x", "oauth-client")

    @pytest.mark.anyio
    async def test_a_long_app_name_is_cut(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen = await _seen_by_the_app(monkeypatch, "oauth", client_id="x" * 5000)
        assert seen == Caller("x" * 200, "oauth-client")

    @pytest.mark.anyio
    @pytest.mark.parametrize("claims", [{}, {"client_id": "a\x00b"}])
    async def test_oauth_app_not_named(
        self, monkeypatch: pytest.MonkeyPatch, claims: dict[str, str]
    ) -> None:
        assert await _seen_by_the_app(monkeypatch, "oauth", **claims) is None

    @pytest.mark.anyio
    async def test_unnamed_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import jwt

        token = jwt.encode({"sub": OWNER}, _SECRET, algorithm="HS256")
        assert await _seen_by_the_app(monkeypatch, token) is None

    @pytest.mark.anyio
    async def test_each_request_in_a_session_counts_as_its_own_caller(
        self, store: PostgresStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """From the sign-in, through the MCP library, to the entry.

        The library must run a tool in its request's context, not in that of the
        request that opened the session.
        """
        import httpx2
        import jwt

        # Its own server: a test that reloads server.py leaves that one without tools.
        mcp = server_mod._AwarenessMCP("test")
        mcp.tool()(server_mod.remember)
        monkeypatch.setattr(server_mod, "mcp", mcp)
        keys = {name: new_key()[1] for name in ("dev", "qa")}
        agents = {key_hash(key): name for name, key in keys.items()}
        monkeypatch.setattr(store, "get_key_owner", lambda hashed: (OWNER, agents[hashed]))
        monkeypatch.setattr(server_mod, "store", store)
        monkeypatch.setattr(server_mod, "STATELESS_HTTP", False)
        monkeypatch.setattr(server_mod, "HOST", "0.0.0.0")
        app = AuthMiddleware(server_mod._streamable_http_app(), _SECRET)
        headers = {
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-11-25",
        }

        async def post(token: str, method: str, params: dict[str, Any]) -> Any:
            reply = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                headers={**headers, "Authorization": f"Bearer {token}"},
            )
            assert reply.status_code == 200 and '"isError":true' not in reply.text, reply.text
            return reply

        unnamed = jwt.encode({"sub": OWNER}, _SECRET, algorithm="HS256")
        async with (
            mcp.session_manager.run(),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            opened = await post(
                keys["dev"],
                "initialize",
                {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "0"},
                },
            )
            headers["mcp-session-id"] = opened.headers["mcp-session-id"]
            for source, token in (("dev", keys["dev"]), ("qa", keys["qa"]), ("unnamed", unnamed)):
                arguments = {"source": source, "tags": ["t"], "description": "d"}
                await post(token, "tools/call", {"name": "remember", "arguments": arguments})

        entries = store.get_knowledge(OWNER, tags=["t"])
        assert {e.source: e.created_by for e in entries} == {
            "dev": _DEV,
            "qa": _QA,
            "unnamed": None,
        }
        # The count of calls has the same names.
        server_mod._tool_call_pool.submit(lambda: None).result(timeout=10)
        counts = store.get_caller_counts(OWNER, now_utc() - timedelta(days=1))
        assert {c["caller"]: c["calls"] for c in counts} == {"dev": 1, "qa": 1, None: 1}


def test_starting_a_second_server_changes_nothing(store: PostgresStore, pg_dsn: str) -> None:
    entry_id = _add(store)
    store._create_tables()
    with acting_as(QA):
        store.update_entry(OWNER, entry_id, {"description": "x"})
    assert _events(pg_dsn, entry_id) == [("create", "dev"), ("update", "qa")]


def test_first_start_does_not_deadlock_with_a_live_write(store: PostgresStore, pg_dsn: str) -> None:
    """A new server may start on a database that isn't migrated yet, while another serves."""
    entry_id = _add(store)
    with psycopg.connect(pg_dsn) as conn:
        conn.execute("DROP TRIGGER entries_record_event ON entries")
        conn.execute("DROP TRIGGER entries_record_writer ON entries")
        conn.execute("DROP FUNCTION record_entry_event(), record_entry_writer()")
        conn.execute("DROP TABLE entry_events")
        conn.execute("ALTER TABLE entries DROP COLUMN created_by, DROP COLUMN updated_by")
    with psycopg.connect(pg_dsn) as live, psycopg.connect(pg_dsn, autocommit=True) as watch:
        live.execute("SELECT id FROM entries WHERE id = %s FOR UPDATE", (entry_id,))
        start = threading.Thread(target=store._create_tables)
        start.start()
        for _ in range(100):
            waiting = watch.execute(
                "SELECT 1 FROM pg_locks WHERE relation = 'entries'::regclass AND NOT granted"
            ).fetchone()
            if waiting:
                break
            time.sleep(0.05)
        assert waiting
        live.execute("UPDATE entries SET updated = now() WHERE id = %s", (entry_id,))
        live.commit()
        start.join(10)
    assert not start.is_alive()
    with acting_as(QA):
        store.update_entry(OWNER, entry_id, {"description": "x"})
    assert _events(pg_dsn, entry_id) == [("update", "qa")]
