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

"""Tests for the MCP server handlers (resources + tools)."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import json
import os
import threading
import time
import urllib.error
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import anyio
import psycopg
import psycopg_pool
import pytest
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools import Tool
from psycopg import sql as psql

from mcp_awareness import caller
from mcp_awareness import server as server_mod
from mcp_awareness import tools as tools_mod
from mcp_awareness.embeddings import NullEmbedding, OllamaEmbedding
from mcp_awareness.helpers import parse_min_similarity, to_reply
from mcp_awareness.language import SIMPLE
from mcp_awareness.postgres_store import PostgresStore, _schema_lock_key
from mcp_awareness.schema import Entry, EntryType, make_id, now_utc, to_iso
from mcp_awareness.store import Store


def _parse_tool_error(exc_info: pytest.ExceptionInfo[ToolError]) -> dict:
    """Parse the structured JSON envelope from a ToolError."""
    return json.loads(str(exc_info.value))


TEST_OWNER = "test-owner"


@pytest.fixture(autouse=True)
def _use_temp_store(store: Store, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Replace the module-level store with the conftest Postgres store for each test."""
    monkeypatch.setattr(server_mod, "store", store)
    # The index check runs on its own thread; only its own tests turn it on.
    monkeypatch.setattr(server_mod, "_next_catch_up", {TEST_OWNER: float("inf")})
    monkeypatch.setattr(server_mod, "_embedding_down", False)
    monkeypatch.setattr(server_mod, "_query_retry_at", 0.0)
    yield
    # Let background embeds finish while this test's store is still there. Once both
    # workers wait here, everything queued before has run.
    pool = server_mod._embedding_pool
    workers = threading.Barrier(pool._max_workers + 1, timeout=10)
    for _ in range(pool._max_workers):
        type(pool).submit(pool, workers.wait)
    workers.wait()


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------


def _store() -> PostgresStore:
    return server_mod.store  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Store factory tests
# ---------------------------------------------------------------------------


class TestCreateStore:
    def test_passes_embedding_dimensions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """_create_store passes EMBEDDING_DIMENSIONS to PostgresStore."""
        monkeypatch.setenv("AWARENESS_DATABASE_URL", "postgresql://fake:5432/db")
        monkeypatch.setattr(server_mod, "EMBEDDING_DIMENSIONS", 1024)
        captured: dict = {}
        _orig_init = PostgresStore.__init__

        def _capture_init(self: PostgresStore, *args: object, **kwargs: object) -> None:
            captured["args"] = args
            captured["kwargs"] = kwargs

        monkeypatch.setattr(PostgresStore, "__init__", _capture_init)
        server_mod._create_store()
        assert captured["kwargs"].get("embedding_dimensions") == 1024

    def test_raises_without_database_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """_create_store raises ValueError when AWARENESS_DATABASE_URL is unset."""
        monkeypatch.delenv("AWARENESS_DATABASE_URL", raising=False)
        with pytest.raises(ValueError, match="AWARENESS_DATABASE_URL is required"):
            server_mod._create_store()


class TestStatelessHTTPMode:
    """Verify stateless HTTP mode configuration."""

    def test_stateless_skips_session_registry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """When STATELESS_HTTP is True, _wrap_with_session_registry returns app unchanged."""
        monkeypatch.setattr(server_mod, "STATELESS_HTTP", True)
        sentinel = object()
        result = server_mod._wrap_with_session_registry(sentinel)
        assert result is sentinel

    def test_stateful_without_dsn_skips_session_registry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without SESSION_DATABASE_URL, session registry is skipped even in stateful mode."""
        monkeypatch.setattr(server_mod, "STATELESS_HTTP", False)
        monkeypatch.setattr(server_mod, "SESSION_DATABASE_URL", "")
        sentinel = object()
        result = server_mod._wrap_with_session_registry(sentinel)
        assert result is sentinel

    @pytest.mark.parametrize("stateless", [True, False])
    def test_stateless_flag_passed_to_streamable_http_app(
        self, monkeypatch: pytest.MonkeyPatch, stateless: bool
    ) -> None:
        """STATELESS_HTTP and HOST reach the app's session manager."""
        monkeypatch.setattr(server_mod, "STATELESS_HTTP", stateless)
        monkeypatch.setattr(server_mod, "HOST", "0.0.0.0")
        app = server_mod._streamable_http_app()
        manager = server_mod.mcp.session_manager
        assert manager.stateless is stateless
        # A host other than localhost leaves DNS-rebinding protection off, as in mcp 1.x.
        assert manager.security_settings is None
        assert [route.path for route in app.routes] == ["/mcp"]

    @pytest.mark.anyio
    @pytest.mark.parametrize("stateless", [True, False])
    async def test_stateless_mode_over_http(
        self, monkeypatch: pytest.MonkeyPatch, stateless: bool
    ) -> None:
        """A 2025-era client without Mcp-Session-Id is answered, and no session is kept.

        In stateful mode the same request is refused, so this fails if the
        stateless setting stops reaching the app.
        """
        import httpx2

        monkeypatch.setattr(server_mod, "STATELESS_HTTP", stateless)
        monkeypatch.setattr(server_mod, "HOST", "0.0.0.0")
        app = server_mod._streamable_http_app()
        manager = server_mod.mcp.session_manager
        headers = {
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-11-25",
        }
        initialize = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        }
        listing = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        async with manager.run():
            transport = httpx2.ASGITransport(app=app)
            async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
                init = await client.post("/mcp", json=initialize, headers=headers)
                tools = await client.post("/mcp", json=listing, headers=headers)
                assert init.status_code == 200
                if stateless:
                    assert "mcp-session-id" not in init.headers
                    assert tools.status_code == 200
                    assert '"tools"' in tools.text
                    assert manager._server_instances == {}
                else:
                    assert init.headers["mcp-session-id"]
                    assert tools.status_code == 400  # no session ID
                    assert len(manager._server_instances) == 1


class TestSQLCompositionSafety:
    """Verify SQL template composition prevents injection and format string attacks."""

    @staticmethod
    def _note(
        tags: list[str] | None = None,
        source: str = "test",
        data: dict | None = None,
    ) -> Entry:
        return Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source=source,
            tags=tags or ["test"],
            created=now_utc(),
            expires=None,
            data=data or {"description": "test note"},
        )

    def test_format_string_in_entry_data_not_interpreted(self, store: Store) -> None:
        """Entry data containing {where}, {0}, etc. must not be interpreted as format args.

        Before the fix, str.format() on SQL templates would blow up or substitute
        if entry data contained Python format placeholders.
        """
        malicious_descriptions = [
            "{where}",
            "{order_by}",
            "{0}",
            "{__class__.__init__.__globals__}",
            "test {limit_clause} injection",
            "{{double braces}}",
        ]
        for desc in malicious_descriptions:
            entry = self._note(data={"description": desc})
            result = store.add(TEST_OWNER, entry)
            entries = store.get_knowledge(TEST_OWNER, tags=["test"])
            found = [e for e in entries if e.id == result.id]
            assert found, f"Entry with description {desc!r} not retrievable"
            assert found[0].data["description"] == desc

    def test_query_entries_rejects_raw_string_where(self, store: Store) -> None:
        """Passing a raw string to _query_entries fails — psycopg.sql.SQL.format()
        treats it as a Literal (quoted value), not a SQL fragment, so the query
        produces a SQL error rather than executing the string as SQL.
        """
        assert isinstance(store, PostgresStore)
        with pytest.raises(psycopg.errors.InvalidTextRepresentation):
            store._query_entries(TEST_OWNER, "type = %s", ("note",))  # type: ignore[arg-type]

    def test_query_entries_accepts_composable(self, store: Store) -> None:
        """psql.SQL-wrapped WHERE clauses work correctly."""
        assert isinstance(store, PostgresStore)
        results = store._query_entries(TEST_OWNER, psql.SQL("type = %s"), ("note",))
        assert isinstance(results, list)

    def test_composed_where_with_multiple_clauses(self, store: Store) -> None:
        """Composed multi-clause WHERE executes without SQL syntax errors."""
        assert isinstance(store, PostgresStore)
        where = psql.SQL(" AND ").join(
            [
                psql.SQL("type = %s"),
                psql.SQL("source = %s"),
                psql.SQL("tags @> %s::jsonb"),
            ]
        )
        results = store._query_entries(
            TEST_OWNER, where, ("note", "test-source", json.dumps(["tag1"]))
        )
        assert isinstance(results, list)

    def test_sql_injection_in_tag_values_parameterized(self, store: Store) -> None:
        """Tag values with SQL injection attempts are safely parameterized."""
        malicious_tag = "'; DROP TABLE entries; --"
        store.add(TEST_OWNER, self._note(tags=[malicious_tag]))
        entries = store.get_entries(TEST_OWNER, tags=[malicious_tag])
        assert len(entries) == 1
        assert malicious_tag in entries[0].tags

    def test_sql_injection_in_source_parameterized(self, store: Store) -> None:
        """Source values with SQL injection attempts are safely parameterized."""
        malicious_source = "test' OR '1'='1"
        store.add(TEST_OWNER, self._note(source=malicious_source))
        entries = store.get_entries(TEST_OWNER, source=malicious_source)
        assert len(entries) == 1
        assert entries[0].source == malicious_source

    def test_format_string_in_source_survives_query(self, store: Store) -> None:
        """Source containing format placeholders doesn't break SQL composition."""
        tricky_source = "{where} AND 1=1"
        store.add(TEST_OWNER, self._note(source=tricky_source))
        entries = store.get_entries(TEST_OWNER, source=tricky_source)
        assert len(entries) == 1
        assert entries[0].source == tricky_source


class TestLazyStoreThreadSafety:
    """Verify _LazyStore only creates one store under concurrent access."""

    def test_concurrent_access_creates_single_instance(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Multiple threads racing through __getattr__ must produce exactly one store."""
        call_count = 0
        lock = threading.Lock()
        barrier = threading.Barrier(10)

        class _FakeStore:
            def ping(self) -> str:
                return "ok"

        def _counting_create_store() -> _FakeStore:
            nonlocal call_count
            with lock:
                call_count += 1
            return _FakeStore()

        monkeypatch.setattr(server_mod, "_create_store", _counting_create_store)

        lazy = server_mod._LazyStore()
        server_mod._LazyStore._instance = None
        errors: list[Exception] = []

        def _access() -> None:
            try:
                barrier.wait()  # all threads launch simultaneously
                lazy.ping()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_access) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        # Restore to avoid leaking into other tests
        server_mod._LazyStore._instance = None

        assert not errors, f"Threads raised: {errors}"
        assert call_count == 1, f"_create_store called {call_count} times, expected 1"

    def test_cleanup_thread_and_request_handler_race(
        self, store: Store, pg_dsn: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Cleanup daemon thread and request handler must share a single store."""
        monkeypatch.setenv("AWARENESS_DATABASE_URL", pg_dsn)
        call_count = 0
        count_lock = threading.Lock()
        go = threading.Event()

        real_create = server_mod._create_store

        def _tracking_create_store() -> Store:
            nonlocal call_count
            with count_lock:
                call_count += 1
            return real_create()

        monkeypatch.setattr(server_mod, "_create_store", _tracking_create_store)
        server_mod._LazyStore._instance = None
        lazy = server_mod._LazyStore()
        errors: list[Exception] = []

        def _simulate_cleanup() -> None:
            """Simulates a daemon thread (like cleanup) accessing the store."""
            try:
                go.wait()
                _ = lazy.get_stats
            except Exception as exc:
                errors.append(exc)

        def _simulate_request() -> None:
            """Simulates a request thread accessing the store."""
            try:
                go.wait()
                _ = lazy.add
            except Exception as exc:
                errors.append(exc)

        t_cleanup = threading.Thread(target=_simulate_cleanup, daemon=True)
        t_request = threading.Thread(target=_simulate_request)
        t_cleanup.start()
        t_request.start()
        go.set()
        t_cleanup.join(timeout=5)
        t_request.join(timeout=5)

        server_mod._LazyStore._instance = None

        assert not errors, f"Threads raised: {errors}"
        assert call_count == 1, f"_create_store called {call_count} times, expected 1"

    def test_embedding_worker_and_request_handler_race(
        self, store: Store, pg_dsn: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Embedding thread pool worker and request handler must share a single store."""
        monkeypatch.setenv("AWARENESS_DATABASE_URL", pg_dsn)
        call_count = 0
        count_lock = threading.Lock()
        go = threading.Event()

        real_create = server_mod._create_store

        def _tracking_create_store() -> Store:
            nonlocal call_count
            with count_lock:
                call_count += 1
            return real_create()

        monkeypatch.setattr(server_mod, "_create_store", _tracking_create_store)
        server_mod._LazyStore._instance = None
        lazy = server_mod._LazyStore()
        errors: list[Exception] = []

        def _simulate_embedding() -> None:
            """Simulates an embedding worker accessing store.upsert_embedding."""
            try:
                go.wait()
                _ = lazy.upsert_embedding
            except Exception as exc:
                errors.append(exc)

        def _simulate_request() -> None:
            """Simulates a request thread accessing store.get_knowledge."""
            try:
                go.wait()
                _ = lazy.get_knowledge
            except Exception as exc:
                errors.append(exc)

        t_embed = threading.Thread(target=_simulate_embedding, name="embed-0")
        t_request = threading.Thread(target=_simulate_request)
        t_embed.start()
        t_request.start()
        go.set()
        t_embed.join(timeout=5)
        t_request.join(timeout=5)

        server_mod._LazyStore._instance = None

        assert not errors, f"Threads raised: {errors}"
        assert call_count == 1, f"_create_store called {call_count} times, expected 1"

    def test_concurrent_real_postgres_store_creation(
        self, pg_dsn: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Integration: 10 threads racing to create a real PostgresStore + pool."""
        monkeypatch.setenv("AWARENESS_DATABASE_URL", pg_dsn)
        call_count = 0
        count_lock = threading.Lock()
        barrier = threading.Barrier(10)

        real_create = server_mod._create_store

        def _tracking_create_store() -> Store:
            nonlocal call_count
            with count_lock:
                call_count += 1
            return real_create()

        monkeypatch.setattr(server_mod, "_create_store", _tracking_create_store)
        server_mod._LazyStore._instance = None
        lazy = server_mod._LazyStore()
        errors: list[Exception] = []

        def _access() -> None:
            try:
                barrier.wait()  # synchronize start, not factory entry
                _ = lazy.add  # triggers __getattr__ → _create_store
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_access) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        server_mod._LazyStore._instance = None

        assert not errors, f"Threads raised: {errors}"
        assert call_count == 1, f"_create_store called {call_count} times, expected 1"


# ---------------------------------------------------------------------------
# Resource tests
# ---------------------------------------------------------------------------


class TestBriefingResource:
    @pytest.mark.anyio
    async def test_empty_briefing(self) -> None:
        result = await server_mod.briefing_resource()
        data = json.loads(result)
        assert data["attention_needed"] is False
        assert data["active_alerts"] == 0

    @pytest.mark.anyio
    async def test_briefing_with_alert(self) -> None:
        s = _store()
        s.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {}, "ttl_sec": 3600})
        s.upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "a1",
            {
                "alert_id": "a1",
                "level": "warning",
                "alert_type": "threshold",
                "message": "CPU high",
                "resolved": False,
            },
        )
        result = await server_mod.briefing_resource()
        data = json.loads(result)
        assert data["attention_needed"] is True
        assert data["active_alerts"] == 1


class TestAlertsResource:
    @pytest.mark.anyio
    async def test_empty_alerts(self) -> None:
        result = await server_mod.alerts_resource()
        assert json.loads(result) == []

    @pytest.mark.anyio
    async def test_alerts_returned(self) -> None:
        s = _store()
        s.upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "a1",
            {
                "alert_id": "a1",
                "level": "warning",
                "alert_type": "threshold",
                "message": "CPU high",
                "resolved": False,
            },
        )
        result = await server_mod.alerts_resource()
        alerts = json.loads(result)
        assert len(alerts) == 1
        assert alerts[0]["data"]["alert_id"] == "a1"

    @pytest.mark.anyio
    async def test_source_alerts(self) -> None:
        s = _store()
        s.upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "a1",
            {
                "alert_id": "a1",
                "level": "warning",
                "alert_type": "threshold",
                "message": "NAS issue",
                "resolved": False,
            },
        )
        s.upsert_alert(
            TEST_OWNER,
            "ci",
            ["cicd"],
            "a2",
            {
                "alert_id": "a2",
                "level": "warning",
                "alert_type": "threshold",
                "message": "CI issue",
                "resolved": False,
            },
        )
        result = await server_mod.source_alerts_resource("nas")
        alerts = json.loads(result)
        assert len(alerts) == 1
        assert alerts[0]["source"] == "nas"


class TestStatusResource:
    @pytest.mark.anyio
    async def test_status_found(self) -> None:
        s = _store()
        s.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {"cpu": 42}, "ttl_sec": 120})
        result = await server_mod.source_status_resource("nas")
        data = json.loads(result)
        assert data["source"] == "nas"
        assert data["data"]["metrics"]["cpu"] == 42

    @pytest.mark.anyio
    async def test_status_not_found(self) -> None:
        result = await server_mod.source_status_resource("nonexistent")
        data = json.loads(result)
        assert "error" in data


class TestKnowledgeResource:
    @pytest.mark.anyio
    async def test_empty_knowledge(self) -> None:
        result = await server_mod.knowledge_resource()
        assert json.loads(result) == []

    @pytest.mark.anyio
    async def test_knowledge_after_learn(self) -> None:
        await server_mod.learn_pattern(
            source="nas",
            tags=["infra"],
            description="test pattern",
            conditions=None,
            effect="suppress test",
        )
        result = await server_mod.knowledge_resource()
        entries = json.loads(result)
        assert len(entries) == 1
        assert entries[0]["data"]["description"] == "test pattern"


class TestSuppressionsResource:
    @pytest.mark.anyio
    async def test_empty_suppressions(self) -> None:
        result = await server_mod.suppressions_resource()
        assert json.loads(result) == []

    @pytest.mark.anyio
    async def test_suppressions_after_suppress(self) -> None:
        await server_mod.suppress_alert(
            source="nas",
            metric="cpu_pct",
            reason="test",
        )
        result = await server_mod.suppressions_resource()
        entries = json.loads(result)
        assert len(entries) == 1


# ---------------------------------------------------------------------------
# Tool tests
# ---------------------------------------------------------------------------


class TestReportStatusTool:
    @pytest.mark.anyio
    async def test_report_status(self) -> None:
        result = await server_mod.report_status(
            source="nas",
            tags=["infra"],
            metrics={"cpu": 50},
        )
        data = json.loads(result)
        assert data["status"] == "ok"
        assert data["source"] == "nas"

    @pytest.mark.anyio
    async def test_report_status_with_inventory(self) -> None:
        result = await server_mod.report_status(
            source="nas",
            tags=["infra"],
            metrics={"cpu": 50},
            inventory={"docker": {"running": 5}},
        )
        data = json.loads(result)
        assert data["status"] == "ok"
        # Verify inventory was stored
        status = _store().get_latest_status(TEST_OWNER, "nas")
        assert status is not None
        assert status.data["inventory"]["docker"]["running"] == 5


class TestReportAlertTool:
    @pytest.mark.anyio
    async def test_report_alert(self) -> None:
        result = await server_mod.report_alert(
            source="nas",
            tags=["infra"],
            alert_id="cpu-1",
            level="warning",
            alert_type="threshold",
            message="CPU high",
        )
        data = json.loads(result)
        assert data["status"] == "ok"
        assert data["action"] == "reported"
        assert data["alert_id"] == "cpu-1"

    @pytest.mark.anyio
    async def test_report_alert_with_details_and_diagnostics(self) -> None:
        result = await server_mod.report_alert(
            source="nas",
            tags=["infra"],
            alert_id="cpu-1",
            level="critical",
            alert_type="threshold",
            message="CPU critical",
            details={"threshold": 95},
            diagnostics={"top_process": "qbt"},
        )
        data = json.loads(result)
        assert data["status"] == "ok"
        alerts = _store().get_active_alerts(TEST_OWNER, "nas")
        assert len(alerts) == 1
        assert alerts[0].data["details"] == {"threshold": 95}
        assert alerts[0].data["diagnostics"] == {"top_process": "qbt"}

    @pytest.mark.anyio
    async def test_resolve_alert(self) -> None:
        await server_mod.report_alert(
            source="nas",
            tags=["infra"],
            alert_id="cpu-1",
            level="warning",
            alert_type="threshold",
            message="CPU high",
        )
        result = await server_mod.report_alert(
            source="nas",
            tags=["infra"],
            alert_id="cpu-1",
            level="warning",
            alert_type="threshold",
            message="CPU high",
            resolved=True,
        )
        data = json.loads(result)
        assert data["action"] == "resolved"
        assert _store().get_active_alerts(TEST_OWNER, "nas") == []

    @pytest.mark.anyio
    async def test_resolve_with_what_the_list_returns(self) -> None:
        """The list had no alert_id, and a wrong one was answered with "ok" (#680)."""
        about = {"source": "ups", "tags": ["ups"], "level": "warning", "alert_type": "threshold"}
        text = "The UPS battery needs replacing. " * 20
        await server_mod.report_alert(**about, alert_id="battery", message=text)
        await server_mod.report_alert(**about, alert_id="load", message="High", metric="load_pct")
        load, battery = json.loads(await server_mod.get_alerts(mode="list"))["entries"]
        assert (battery["alert_id"], battery["level"]) == ("battery", "warning")
        assert battery["alert_type"] == "threshold"
        assert "metric" not in battery
        assert load["metric"] == "load_pct"

        async def resolve(alert_id: str, source: str = "ups") -> dict[str, Any]:
            again = {**about, "source": source, "alert_id": alert_id, "message": "Over"}
            return dict(json.loads(await server_mod.report_alert(**again, resolved=True)))

        wrong = await resolve(battery["id"])
        assert (wrong["status"], wrong["action"]) == ("ok", "nothing_to_resolve")
        assert [alert["alert_id"] for alert in wrong["open_alerts"]] == ["load", "battery"]
        assert all(len(alert["message"]) <= 100 for alert in wrong["open_alerts"])
        assert len(_store().get_entries(TEST_OWNER, EntryType.ALERT)) == 2  # nothing was saved

        for alert in (load, battery):
            assert (await resolve(alert["alert_id"]))["action"] == "resolved"
        assert (await resolve("battery"))["action"] == "resolved"  # again, which does no harm
        assert "open_alerts" not in await resolve("other")
        assert (await resolve("battery", source="nas"))["action"] == "nothing_to_resolve"
        assert json.loads(await server_mod.get_briefing())["attention_needed"] is False

        for n in range(11):
            await server_mod.report_alert(**about, alert_id=f"a{n}", message="m")
        many = await resolve("wrong")
        assert len(many["open_alerts"]) == 10 and "newest 10" in many["message"]
        assert "open_alerts" not in await resolve("wrong", source="")


@pytest.mark.anyio
async def test_reports_need_a_source() -> None:
    """The briefing said "1 critical on ." (#683)."""
    alert = {"alert_id": "a", "level": "critical", "alert_type": "threshold", "message": "m"}
    for blank in ("", "  "):
        with pytest.raises(ToolError, match="source is blank"):
            await server_mod.report_alert(source=blank, tags=[], **alert)
        with pytest.raises(ToolError, match="source is blank"):
            await server_mod.report_status(source=blank, tags=[], metrics={})
    assert _store().get_entries(TEST_OWNER) == []
    # One from before this was refused can still be closed
    _store().upsert_alert(TEST_OWNER, "", [], "a", {**alert, "resolved": False})
    await server_mod.report_alert(source="", tags=[], **alert, resolved=True)
    assert json.loads(await server_mod.get_alerts())["entries"] == []


class TestLearnPatternTool:
    @pytest.mark.anyio
    async def test_learn_pattern(self) -> None:
        result = await server_mod.learn_pattern(
            source="nas",
            tags=["infra"],
            description="qBittorrent stops on Fridays",
            conditions={"day_of_week": "friday"},
            effect="suppress qbittorrent_stopped",
        )
        data = json.loads(result)
        assert data["status"] == "ok"
        assert "id" in data
        assert "description" not in data
        patterns = _store().get_patterns(TEST_OWNER, "nas")
        assert len(patterns) == 1
        assert patterns[0].data["description"] == "qBittorrent stops on Fridays"
        assert patterns[0].data["conditions"] == {"day_of_week": "friday"}
        assert patterns[0].data["learned_from"] == "conversation"

    @pytest.mark.anyio
    async def test_learn_pattern_defaults(self) -> None:
        result = await server_mod.learn_pattern(
            source="nas",
            tags=[],
            description="minimal",
        )
        data = json.loads(result)
        assert data["status"] == "ok"
        patterns = _store().get_patterns(TEST_OWNER, "nas")
        assert patterns[0].data["conditions"] == {}
        assert patterns[0].data["effect"] == ""

    @pytest.mark.anyio
    async def test_learn_pattern_reports_ignored_conditions(self) -> None:
        async def learn(conditions: dict[str, Any]) -> dict[str, Any]:
            reply: dict[str, Any] = json.loads(
                await server_mod.learn_pattern(
                    source="nas", tags=[], description="d", conditions=conditions
                )
            )
            return reply

        every_condition = {
            "source": "nas",
            "alert_type": "threshold",
            "alert_id": "a",
            "metric": "m",
            "day_of_week": "friday",
            "hour_range": [2, 6],
        }
        assert "ignored_conditions" not in await learn(every_condition)
        reply = await learn({"level": "warning", "alertid": "a", "metric": "m"})
        assert reply["status"] == "ok"
        assert reply["ignored_conditions"] == ["alertid", "level"]
        reply = await learn({"alert_id": None, "source": "", "metric": "m"})
        assert reply["ignored_conditions"] == ["alert_id", "source"]

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("conditions", "named"),
        [
            ({"hour_range": "02:00-04:00"}, "hour_range"),
            ({"hour_range": ["2", "6"]}, "hour_range"),
            ({"hour_range": [2, 25]}, "hour_range"),
            ({"hour_range": [5, 5]}, "hour_range"),
            ({"day_of_week": "fridya"}, "Did you mean 'friday'"),
            ({"day_of_week": ["friday"]}, "day_of_week"),
        ],
    )
    async def test_learn_pattern_refuses_unreadable_times(
        self, conditions: dict[str, Any], named: str
    ) -> None:
        with pytest.raises(ToolError, match=named):
            await server_mod.learn_pattern(
                source="nas", tags=[], description="d", conditions=conditions
            )
        assert _store().get_patterns(TEST_OWNER, "nas") == []

    @pytest.mark.anyio
    async def test_learn_pattern_accepts_readable_times(self) -> None:
        for conditions in ({"day_of_week": "Friday"}, {"hour_range": [22, 6]}):
            await server_mod.learn_pattern(
                source="nas", tags=[], description="d", conditions=conditions
            )
        assert len(_store().get_patterns(TEST_OWNER, "nas")) == 2


class TestAlertMetric:
    """A metric set by report_alert is one suppressions and patterns can name."""

    async def _report(self, metric: str | None) -> None:
        await server_mod.report_status(source="nas", tags=[], metrics={}, ttl_sec=3600)
        await server_mod.report_alert(
            source="nas",
            tags=[],
            alert_id="a1",
            level="warning",
            alert_type="threshold",
            message="Load is up",
            metric=metric,
        )

    async def _evaluation(self) -> dict[str, Any]:
        evaluation: dict[str, Any] = json.loads(await server_mod.get_briefing())["evaluation"]
        return evaluation

    @pytest.mark.anyio
    @pytest.mark.parametrize(("metric", "hidden"), [("cpu_pct", 1), ("mem_pct", 0), (None, 0)])
    async def test_pattern_names_the_metric(self, metric: str | None, hidden: int) -> None:
        await self._report(metric)
        await server_mod.learn_pattern(
            source="nas", tags=[], description="d", conditions={"metric": "cpu_pct"}
        )
        assert (await self._evaluation())["pattern_matched"] == hidden

    @pytest.mark.anyio
    @pytest.mark.parametrize(("metric", "hidden"), [("cpu_pct", 1), ("mem_pct", 0), (None, 0)])
    async def test_suppression_names_the_metric(self, metric: str | None, hidden: int) -> None:
        await self._report(metric)
        await server_mod.suppress_alert(source="nas", metric="cpu_pct")
        assert (await self._evaluation())["suppressed"] == hidden

    @pytest.mark.anyio
    async def test_metric_is_left_out_when_not_given(self) -> None:
        await self._report(None)
        assert "metric" not in _store().get_active_alerts(TEST_OWNER, "nas")[0].data

    @pytest.mark.anyio
    async def test_later_reports_keep_change_or_clear_the_metric(self) -> None:
        for reported, stored in (("a", "a"), (None, "a"), ("b", "b"), ("", "")):
            await self._report(reported)
            [alert] = _store().get_active_alerts(TEST_OWNER, "nas")
            assert alert.data["metric"] == stored


class TestInputValidation:
    @pytest.mark.anyio
    async def test_report_alert_invalid_level(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.report_alert(
                source="nas",
                tags=["infra"],
                alert_id="x",
                level="bogus",
                alert_type="threshold",
                message="test",
            )
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert body["error"]["param"] == "level"

    @pytest.mark.anyio
    async def test_report_alert_invalid_type(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.report_alert(
                source="nas",
                tags=["infra"],
                alert_id="x",
                level="warning",
                alert_type="bogus",
                message="test",
            )
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert body["error"]["param"] == "alert_type"

    @pytest.mark.anyio
    async def test_suppress_alert_invalid_level(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.suppress_alert(source="nas", level="bogus")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert body["error"]["param"] == "level"

    @pytest.mark.anyio
    async def test_suppress_alert_zero_duration(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.suppress_alert(source="nas", duration_minutes=0)
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert "duration_minutes" in body["error"]["message"]

    @pytest.mark.anyio
    async def test_remind_invalid_urgency(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.remind(
                goal="test",
                source="test",
                tags=[],
                urgency="bogus",
            )
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert body["error"]["param"] == "urgency"

    @pytest.mark.anyio
    async def test_add_context_zero_expires_days(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.add_context(
                source="test",
                tags=[],
                description="test",
                expires_days=0,
            )
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert "expires_days" in body["error"]["message"]

    @pytest.mark.anyio
    async def test_get_knowledge_negative_offset(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.get_knowledge(offset=-1)
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert body["error"]["param"] == "offset"

    @pytest.mark.anyio
    async def test_get_knowledge_negative_limit(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.get_knowledge(limit=-1)
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert body["error"]["param"] == "limit"


class TestSuppressAlertTool:
    @pytest.mark.anyio
    async def test_suppress_alert(self) -> None:
        result = await server_mod.suppress_alert(
            source="nas",
            metric="cpu_pct",
            duration_minutes=30,
            reason="user request",
        )
        data = json.loads(result)
        assert data["status"] == "ok"
        assert "expires" in data
        assert _store().count_active_suppressions(TEST_OWNER) == 1

    @pytest.mark.anyio
    async def test_suppress_alert_global(self) -> None:
        nas: dict[str, Any] = {"source": "nas", "tags": ["x"]}
        await server_mod.report_status(**nas, metrics={})
        await server_mod.report_alert(
            **nas, alert_id="a", level="warning", alert_type="structural", message="m"
        )
        assert json.loads(await server_mod.get_briefing())["attention_needed"] is True
        result = await server_mod.suppress_alert(reason="a quiet night", everything=True)
        assert json.loads(result)["status"] == "ok"
        supps = _store().get_active_suppressions(TEST_OWNER, "any-source")
        assert len(supps) == 1  # global suppression matches any source
        assert json.loads(await server_mod.get_briefing())["attention_needed"] is False

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("given", "problem"),
        [
            ({}, "Name what to suppress"),
            ({"source": " ", "tags": [], "metric": ""}, "Name what to suppress"),
            ({"tags": [""]}, "A tag is blank"),
            ({"source": "nas", "tags": ["disk", " "]}, "A tag is blank"),
            ({"everything": True, "tags": [""]}, "A tag is blank"),
            ({"everything": True, "source": "nas"}, "can't be combined"),
            ({"everything": True, "tags": ["disk"]}, "can't be combined"),
            ({"everything": True, "metric": "cpu_pct"}, "can't be combined"),
        ],
        ids=str,
    )
    async def test_hides_everything_only_when_asked(
        self, given: dict[str, Any], problem: str
    ) -> None:
        """It used to hide every warning if nothing was named (#645)."""
        with pytest.raises(ToolError) as exc_info:
            await server_mod.suppress_alert(**given)
        error = _parse_tool_error(exc_info)["error"]
        assert error["code"] == "invalid_parameter"
        assert problem in error["message"] and "Nothing was suppressed" in error["message"]
        assert _store().count_active_suppressions(TEST_OWNER) == 0

    @pytest.mark.anyio
    async def test_names_match_exactly(self) -> None:
        """Alerts are stored with their names as given, spaces included."""
        nas: dict[str, Any] = {"source": "nas ", "tags": ["x"]}
        await server_mod.report_status(**nas, metrics={})
        await server_mod.report_alert(
            **nas,
            alert_id="a",
            level="warning",
            alert_type="structural",
            message="m",
            metric=" cpu",
        )
        await server_mod.suppress_alert(source="nas ", metric=" cpu")
        assert json.loads(await server_mod.get_briefing())["attention_needed"] is False

    @pytest.mark.anyio
    @pytest.mark.parametrize("one", [{"source": "nas"}, {"tags": ["disk"]}, {"metric": "cpu_pct"}])
    async def test_one_name_is_enough(self, one: dict[str, Any]) -> None:
        """Some clients fill in every argument, so blank ones don't count."""
        await server_mod.suppress_alert(**{"source": "", "tags": [], "metric": "", **one})
        assert _store().count_active_suppressions(TEST_OWNER) == 1


class TestAddContextTool:
    @pytest.mark.anyio
    async def test_add_context(self) -> None:
        result = await server_mod.add_context(
            source="nas",
            tags=["infra"],
            description="sdb replaced, RAID rebuilt",
            expires_days=30,
        )
        data = json.loads(result)
        assert data["status"] == "ok"
        assert "expires" in data
        knowledge = _store().get_knowledge(TEST_OWNER, tags=["infra"])
        assert len(knowledge) == 1
        assert knowledge[0].data["description"] == "sdb replaced, RAID rebuilt"


class TestSetPreferenceTool:
    @pytest.mark.anyio
    async def test_set_preference(self) -> None:
        result = await server_mod.set_preference(
            key="alert_verbosity",
            value="one_sentence",
        )
        data = json.loads(result)
        assert data["status"] == "ok"
        assert "id" in data
        assert data["key"] == "alert_verbosity"
        assert data["scope"] == "global"
        assert "value" not in data
        # The stored value lives in the entry, not the response
        from mcp_awareness.schema import EntryType

        entries = _store().get_entries(TEST_OWNER, entry_type=EntryType.PREFERENCE)
        assert entries[0].data["value"] == "one_sentence"

    @pytest.mark.anyio
    async def test_set_preference_upserts(self) -> None:
        await server_mod.set_preference(
            key="alert_verbosity",
            value="verbose",
            scope="global",
        )
        await server_mod.set_preference(
            key="alert_verbosity",
            value="one_sentence",
            scope="global",
        )
        from mcp_awareness.schema import EntryType

        entries = _store().get_entries(TEST_OWNER, entry_type=EntryType.PREFERENCE)
        assert len(entries) == 1
        assert entries[0].data["value"] == "one_sentence"

    @pytest.mark.anyio
    async def test_set_preference_scoped(self) -> None:
        result = await server_mod.set_preference(
            key="check_frequency",
            value="first_turn_only",
            scope="nas",
        )
        data = json.loads(result)
        assert data["status"] == "ok"
        assert data["scope"] == "nas"
        assert "id" in data


# ---------------------------------------------------------------------------
# Read tool tests (mirrors of resources for tools-only clients)
# ---------------------------------------------------------------------------


class TestGetBriefingTool:
    @pytest.mark.anyio
    async def test_get_briefing_empty(self) -> None:
        result = await server_mod.get_briefing()
        data = json.loads(result)
        assert data["attention_needed"] is False

    @pytest.mark.anyio
    async def test_get_briefing_with_alert(self) -> None:
        s = _store()
        s.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {}, "ttl_sec": 3600})
        s.upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "a1",
            {
                "alert_id": "a1",
                "level": "warning",
                "alert_type": "threshold",
                "message": "CPU high",
                "resolved": False,
            },
        )
        result = await server_mod.get_briefing()
        data = json.loads(result)
        assert data["attention_needed"] is True
        assert "suggested_mention" in data


class TestGetAlertsTool:
    @pytest.mark.anyio
    async def test_get_alerts_empty(self) -> None:
        result = await server_mod.get_alerts()
        assert json.loads(result)["entries"] == []

    @pytest.mark.anyio
    async def test_get_alerts_filtered(self) -> None:
        s = _store()
        s.upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "a1",
            {
                "alert_id": "a1",
                "level": "warning",
                "alert_type": "threshold",
                "message": "NAS issue",
                "resolved": False,
            },
        )
        s.upsert_alert(
            TEST_OWNER,
            "ci",
            ["cicd"],
            "a2",
            {
                "alert_id": "a2",
                "level": "warning",
                "alert_type": "threshold",
                "message": "CI issue",
                "resolved": False,
            },
        )
        all_result = await server_mod.get_alerts()
        assert len(json.loads(all_result)["entries"]) == 2
        nas_result = await server_mod.get_alerts(source="nas")
        assert len(json.loads(nas_result)["entries"]) == 1

    @pytest.mark.anyio
    async def test_get_alerts_negative_limit(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.get_alerts(limit=-1)
        body = _parse_tool_error(exc_info)
        assert body["error"]["param"] == "limit"

    @pytest.mark.anyio
    async def test_get_alerts_negative_offset(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.get_alerts(offset=-1)
        body = _parse_tool_error(exc_info)
        assert body["error"]["param"] == "offset"


class TestGetStatusTool:
    @pytest.mark.anyio
    async def test_get_status(self) -> None:
        _store().upsert_status(
            TEST_OWNER, "nas", ["infra"], {"metrics": {"cpu": 42}, "ttl_sec": 120}
        )
        result = await server_mod.get_status(source="nas")
        data = json.loads(result)
        assert data["data"]["metrics"]["cpu"] == 42

    @pytest.mark.anyio
    async def test_get_status_not_found(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.get_status(source="nonexistent")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "not_found"


class TestGetKnowledgeTool:
    @pytest.mark.anyio
    async def test_get_knowledge(self) -> None:
        await server_mod.learn_pattern(
            source="nas",
            tags=["infra"],
            description="test",
            effect="suppress test",
        )
        result = await server_mod.get_knowledge()
        entries = json.loads(result)["entries"]
        assert len(entries) == 1

    @pytest.mark.anyio
    async def test_get_knowledge_filtered_by_source(self) -> None:
        await server_mod.learn_pattern(source="nas", tags=["infra"], description="nas pattern")
        await server_mod.learn_pattern(source="ci", tags=["infra"], description="ci pattern")
        result = await server_mod.get_knowledge(source="nas")
        entries = json.loads(result)["entries"]
        assert len(entries) == 1
        assert entries[0]["data"]["description"] == "nas pattern"

    @pytest.mark.anyio
    async def test_get_knowledge_filtered_by_tags(self) -> None:
        await server_mod.learn_pattern(source="nas", tags=["infra"], description="infra pattern")
        await server_mod.learn_pattern(
            source="nas", tags=["personal"], description="personal pattern"
        )
        result = await server_mod.get_knowledge(tags=["personal"])
        entries = json.loads(result)["entries"]
        assert len(entries) == 1
        assert entries[0]["data"]["description"] == "personal pattern"

    @pytest.mark.anyio
    async def test_get_knowledge_filtered_by_language(self) -> None:
        await server_mod.remember(
            source="test", tags=["lang"], description="English note", language="en"
        )
        await server_mod.remember(
            source="test", tags=["lang"], description="French note", language="fr"
        )
        result = await server_mod.get_knowledge(language="fr")
        entries = json.loads(result)["entries"]
        assert len(entries) == 1
        assert entries[0]["data"]["description"] == "French note"
        assert entries[0]["language"] == "french"

    @pytest.mark.anyio
    async def test_get_knowledge_language_simple_filter(self) -> None:
        await server_mod.remember(
            source="test", tags=["lang"], description="English note", language="en"
        )
        await server_mod.remember(source="test", tags=["lang"], description="Simple note")
        result = await server_mod.get_knowledge(language=SIMPLE)
        entries = json.loads(result)["entries"]
        assert len(entries) == 1
        assert entries[0]["data"]["description"] == "Simple note"

    @pytest.mark.anyio
    async def test_get_knowledge_language_unknown_code_errors(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.get_knowledge(language="xx")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert "Unknown language code" in body["error"]["message"]

    @pytest.mark.anyio
    async def test_get_knowledge_filtered_by_entry_type(self) -> None:
        await server_mod.learn_pattern(source="nas", tags=["infra"], description="a pattern")
        await server_mod.add_context(source="nas", tags=["infra"], description="a context")
        result = await server_mod.get_knowledge(entry_type="context")
        entries = json.loads(result)["entries"]
        assert len(entries) == 1
        assert entries[0]["data"]["description"] == "a context"

    @pytest.mark.anyio
    async def test_get_knowledge_combined_filters(self) -> None:
        await server_mod.learn_pattern(source="nas", tags=["infra"], description="nas infra")
        await server_mod.learn_pattern(source="ci", tags=["infra"], description="ci infra")
        await server_mod.add_context(source="nas", tags=["infra"], description="nas context")
        result = await server_mod.get_knowledge(source="nas", entry_type="pattern")
        entries = json.loads(result)["entries"]
        assert len(entries) == 1
        assert entries[0]["data"]["description"] == "nas infra"


class TestInvalidEntryType:
    @pytest.mark.anyio
    async def test_get_knowledge_invalid_entry_type(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.get_knowledge(entry_type="bogus")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert body["error"]["param"] == "entry_type"
        assert "bogus" in body["error"]["message"]

    @pytest.mark.anyio
    async def test_delete_entry_invalid_entry_type(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.delete_entry(source="test", entry_type="fake")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert "fake" in body["error"]["message"]

    @pytest.mark.anyio
    async def test_semantic_search_invalid_entry_type(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.semantic_search(query="test", entry_type="nope")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert "nope" in body["error"]["message"]

    @pytest.mark.anyio
    async def test_semantic_search_limit_clamped(self) -> None:
        """Limit is clamped to 1-100 range — no unbounded queries."""
        page = json.loads(await server_mod.semantic_search(query="test", limit=999))
        assert page["limit"] == 100
        page = json.loads(await server_mod.semantic_search(query="test", limit=0))
        assert page["limit"] == 1


class TestSuppressAlertTagsNotDuplicated:
    @pytest.mark.anyio
    async def test_suppression_data_has_no_tags_field(self) -> None:
        """Tags should only be in the entry envelope, not duplicated in data."""
        await server_mod.suppress_alert(source="nas", tags=["infra", "docker"], reason="test")
        supps = _store().get_active_suppressions(TEST_OWNER)
        assert len(supps) == 1
        assert supps[0].tags == ["infra", "docker"]
        assert "tags" not in supps[0].data


class TestGetSuppressionsTool:
    @pytest.mark.anyio
    async def test_get_suppressions(self) -> None:
        await server_mod.suppress_alert(source="nas", metric="cpu_pct", reason="test")
        result = await server_mod.get_suppressions()
        entries = json.loads(result)
        assert len(entries) == 1


class TestDeleteEntryTool:
    @pytest.mark.anyio
    async def test_delete_by_id(self) -> None:
        result = await server_mod.learn_pattern(
            source="nas", tags=["infra"], description="to delete"
        )
        entry_id = json.loads(result)["id"]
        delete_result = await server_mod.delete_entry(entry_id=entry_id)
        data = json.loads(delete_result)
        assert data["status"] == "acknowledged"
        assert data["recoverable_days"] == 30
        assert "note" in data
        assert "trashed" not in data  # No count — prevents IDOR
        # Not visible in normal queries
        assert len(_store().get_patterns(TEST_OWNER)) == 0
        # But in trash
        assert len(_store().get_deleted(TEST_OWNER)) == 1

    @pytest.mark.anyio
    async def test_delete_by_id_not_found_same_response(self) -> None:
        """Nonexistent entry returns identical shape — no information leakage."""
        result = await server_mod.delete_entry(entry_id="nonexistent")
        data = json.loads(result)
        assert data["status"] == "acknowledged"
        assert data["recoverable_days"] == 30
        assert "note" in data
        assert "trashed" not in data

    @pytest.mark.anyio
    async def test_dry_run_without_confirm(self) -> None:
        await server_mod.learn_pattern(source="nas", tags=[], description="p1")
        await server_mod.learn_pattern(source="nas", tags=[], description="p2")
        result = await server_mod.delete_entry(source="nas", entry_type="pattern")
        data = json.loads(result)
        assert data["status"] == "dry_run"
        assert data["would_trash"] == 2
        # Nothing actually trashed
        assert len(_store().get_patterns(TEST_OWNER, "nas")) == 2

    @pytest.mark.anyio
    async def test_delete_by_source_with_confirm(self) -> None:
        await server_mod.learn_pattern(source="nas", tags=[], description="p1")
        await server_mod.learn_pattern(source="nas", tags=[], description="p2")
        await server_mod.learn_pattern(source="ci", tags=[], description="p3")
        result = await server_mod.delete_entry(source="nas", entry_type="pattern", confirm=True)
        data = json.loads(result)
        assert data["status"] == "ok"
        assert data["trashed"] == 2
        assert len(_store().get_patterns(TEST_OWNER, "nas")) == 0
        assert len(_store().get_patterns(TEST_OWNER, "ci")) == 1

    @pytest.mark.anyio
    async def test_dry_run_by_tags_uses_and_logic(self) -> None:
        """Dry-run with tags uses AND logic, matching soft_delete_by_tags."""
        await server_mod.learn_pattern(
            source="nas", tags=["infra", "disk"], description="both tags"
        )
        await server_mod.learn_pattern(source="nas", tags=["infra"], description="one tag only")
        # Dry-run with both tags should only match the first entry (AND logic)
        result = await server_mod.delete_entry(tags=["infra", "disk"])
        data = json.loads(result)
        assert data["status"] == "dry_run"
        assert data["would_trash"] == 1

    @pytest.mark.anyio
    async def test_delete_by_tags_with_confirm(self) -> None:
        await server_mod.learn_pattern(
            source="nas", tags=["infra", "disk"], description="both tags"
        )
        await server_mod.learn_pattern(source="nas", tags=["infra"], description="one tag only")
        result = await server_mod.delete_entry(tags=["infra", "disk"], confirm=True)
        data = json.loads(result)
        assert data["status"] == "ok"
        assert data["trashed"] == 1
        # The entry with only ["infra"] should survive
        remaining = _store().get_patterns(TEST_OWNER, "nas")
        assert len(remaining) == 1
        assert remaining[0].data["description"] == "one tag only"

    @pytest.mark.anyio
    async def test_delete_requires_source_or_id(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.delete_entry()
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"

    @pytest.mark.anyio
    async def test_filters_given_together_all_count(self) -> None:
        """Tags used to win: source and entry_type were ignored (#639)."""
        await server_mod.learn_pattern(source="nas", tags=["x"], description="nas pattern")
        await server_mod.remember(source="nas", tags=["x"], description="nas note")
        await server_mod.learn_pattern(source="ci", tags=["x"], description="ci pattern")
        await server_mod.learn_pattern(source="nas", tags=["y"], description="other tag")

        async def delete(**filters: Any) -> dict[str, Any]:
            return json.loads(await server_mod.delete_entry(**filters))  # type: ignore[no-any-return]

        both = {"tags": ["x"], "source": "nas"}
        assert (await delete(**both))["would_trash"] == 2
        assert (await delete(tags=["x"], entry_type="pattern"))["would_trash"] == 2
        dry = await delete(**both, entry_type="pattern")
        assert dry.pop("message")
        assert dry == {
            "status": "dry_run",
            "would_trash": 1,
            "tags": ["x"],
            "source": "nas",
            "entry_type": "pattern",
        }

        gone = await delete(**both, entry_type="pattern", confirm=True)
        assert gone == {
            "status": "ok",
            "trashed": 1,
            "tags": ["x"],
            "source": "nas",
            "entry_type": "pattern",
            "recoverable_days": 30,
        }
        left = {e.data["description"] for e in _store().get_entries(TEST_OWNER)}
        assert left == {"nas note", "ci pattern", "other tag"}
        assert (await delete(**both, confirm=True))["trashed"] == 1
        left = {e.data["description"] for e in _store().get_entries(TEST_OWNER)}
        assert left == {"ci pattern", "other tag"}

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "extra", [{"source": "ci"}, {"tags": ["y"]}, {"entry_type": "note"}], ids=str
    )
    async def test_an_id_with_filters_deletes_nothing(self, extra: dict[str, Any]) -> None:
        made = json.loads(
            await server_mod.learn_pattern(source="nas", tags=["x"], description="keep me")
        )
        with pytest.raises(ToolError) as exc_info:
            await server_mod.delete_entry(entry_id=made["id"], confirm=True, **extra)
        error = _parse_tool_error(exc_info)["error"]
        assert error["code"] == "invalid_parameter"
        assert next(iter(extra)) in error["message"]
        assert len(_store().get_entries(TEST_OWNER)) == 1

    @pytest.mark.anyio
    @pytest.mark.parametrize("confirm", [False, True])
    @pytest.mark.parametrize(
        "filters",
        [
            {"entry_id": "", "source": "nas"},
            {"tags": [], "source": "nas"},
            {"tags": ["x"], "source": ""},
            {"source": "nas", "entry_type": ""},
        ],
        ids=str,
    )
    async def test_an_empty_filter_deletes_nothing(
        self, filters: dict[str, Any], confirm: bool
    ) -> None:
        await server_mod.learn_pattern(source="nas", tags=["x"], description="keep me")
        with pytest.raises(ToolError) as exc_info:
            await server_mod.delete_entry(**filters, confirm=confirm)
        empty = next(name for name, value in filters.items() if not value)
        assert f"Empty: {empty}." in _parse_tool_error(exc_info)["error"]["message"]
        assert len(_store().get_entries(TEST_OWNER)) == 1

    @pytest.mark.anyio
    async def test_an_id_with_empty_filters_still_works(self) -> None:
        """Some clients fill in every argument."""
        made = json.loads(
            await server_mod.learn_pattern(source="nas", tags=["x"], description="delete me")
        )
        await server_mod.delete_entry(entry_id=made["id"], source="", entry_type="", tags=[])
        assert _store().get_entries(TEST_OWNER) == []

    @pytest.mark.anyio
    async def test_a_type_alone_deletes_nothing(self) -> None:
        await server_mod.learn_pattern(source="nas", tags=["x"], description="keep me")
        with pytest.raises(ToolError):
            await server_mod.delete_entry(entry_type="pattern", confirm=True)
        assert len(_store().get_entries(TEST_OWNER)) == 1


class TestLearnedFrom:
    """Agents are told to always set it; two tools used to drop it (#639)."""

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("tool", "said"),
        [
            ("add_context", {"source": "ci", "tags": ["x"], "description": "build is red"}),
            ("set_preference", {"key": "verbosity", "value": "short"}),
        ],
    )
    async def test_saved_and_found(self, tool: str, said: dict[str, Any]) -> None:
        async def found(platform: str) -> int:
            reply = json.loads(await server_mod.get_knowledge(learned_from=platform))
            return len(reply["entries"])

        await server_mod.mcp.call_tool(tool, said)
        assert await found("conversation") == 1
        await server_mod.mcp.call_tool(tool, {**said, "learned_from": "claude-code"})
        assert await found("claude-code") == 1


class TestUnknownArguments:
    """A tool refuses arguments it doesn't have, instead of ignoring them (#639)."""

    @pytest.mark.anyio
    async def test_refused_with_the_names(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.mcp.call_tool("get_knowledge", {"logical_key": "k", "limit": 1})
        error = _parse_tool_error(exc_info)["error"]
        assert error["code"] == "invalid_parameter"
        assert error["retryable"] is False
        assert "logical_key" in error["message"]
        assert "limit" in error["valid"] and "logical_key" not in error["valid"]

    @pytest.mark.anyio
    async def test_a_misspelled_filter_deletes_nothing(self) -> None:
        await server_mod.remember(source="nas", tags=["x"], description="a note")
        await server_mod.learn_pattern(source="nas", tags=["x"], description="a pattern")
        with pytest.raises(ToolError):
            await server_mod.mcp.call_tool(
                "delete_entry", {"source": "nas", "type": "note", "confirm": True}
            )
        assert len(_store().get_entries(TEST_OWNER)) == 2

    @pytest.mark.anyio
    async def test_a_tool_without_arguments_says_so(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.mcp.call_tool("get_briefing", {"x": 1})
        assert _parse_tool_error(exc_info)["error"]["valid"] == []

    @pytest.mark.anyio
    async def test_an_unknown_tool_is_still_reported_as_such(self) -> None:
        with pytest.raises(Exception, match="no_such_tool"):
            await server_mod.mcp.call_tool("no_such_tool", {"x": 1})

    @pytest.mark.anyio
    async def test_the_log_has_the_name_but_not_the_value(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        name = "odd\nname" + "n" * 500
        with caplog.at_level("WARNING"), pytest.raises(ToolError) as exc_info:
            await server_mod.mcp.call_tool("get_briefing", {name: "my secret"})
        (line,) = [r.getMessage() for r in caplog.records if "get_briefing" in r.getMessage()]
        assert "odd" in line and "\n" not in line and len(line) < 400
        assert "my secret" not in line + str(exc_info.value)
        assert len(str(exc_info.value)) < 600

    @pytest.mark.anyio
    async def test_every_tool_tells_clients(self) -> None:
        tools = await server_mod.mcp.list_tools()
        assert len(tools) > 30
        assert [
            t.name for t in tools if t.input_schema.get("additionalProperties") is not False
        ] == []

    @pytest.mark.anyio
    async def test_an_argument_with_another_name_inside_still_works(self) -> None:
        """register_schema's ``schema`` has another name in the SDK's own model."""
        result = await server_mod.mcp.call_tool(
            "register_schema",
            {
                "source": "t",
                "tags": [],
                "description": "d",
                "family": "schema:unknown-arguments",
                "version": "1.0.0",
                "schema": {"type": "object"},
            },
        )
        assert '"status":"ok"' in result.content[0].text.replace(" ", "")


class TestRestoreEntryTool:
    @pytest.mark.anyio
    async def test_restore(self) -> None:
        result = await server_mod.learn_pattern(
            source="nas", tags=["infra"], description="restorable"
        )
        entry_id = json.loads(result)["id"]
        await server_mod.delete_entry(entry_id=entry_id)
        assert len(_store().get_patterns(TEST_OWNER)) == 0
        restore_result = await server_mod.restore_entry(entry_id=entry_id)
        data = json.loads(restore_result)
        assert data["status"] == "ok"
        assert data["restored"] == 1
        assert len(_store().get_patterns(TEST_OWNER)) == 1

    @pytest.mark.anyio
    @pytest.mark.parametrize("blank", [False, True])
    async def test_an_id_with_tags_restores_nothing(self, blank: bool) -> None:
        made = json.loads(
            await server_mod.learn_pattern(source="nas", tags=["x"], description="in the trash")
        )
        await server_mod.delete_entry(entry_id=made["id"])
        with pytest.raises(ToolError) as exc_info:
            await server_mod.restore_entry(entry_id="" if blank else made["id"], tags=["x"])
        assert "not both" in _parse_tool_error(exc_info)["error"]["message"]
        assert len(_store().get_deleted(TEST_OWNER)) == 1

    @pytest.mark.anyio
    async def test_restore_not_found(self) -> None:
        result = await server_mod.restore_entry(entry_id="nonexistent")
        data = json.loads(result)
        assert data["status"] == "not_found"
        assert data["restored"] == 0

    @pytest.mark.anyio
    async def test_restore_by_tags(self) -> None:
        """Restore soft-deleted entries by tag."""
        result = await server_mod.remember(
            source="test", tags=["restore-tag"], description="taggable"
        )
        entry_id = json.loads(result)["id"]
        await server_mod.delete_entry(entry_id=entry_id)
        restore_result = await server_mod.restore_entry(tags=["restore-tag"])
        data = json.loads(restore_result)
        assert data["status"] == "ok"
        assert data["restored"] >= 1
        assert data["tags"] == ["restore-tag"]

    @pytest.mark.anyio
    async def test_restore_no_args(self) -> None:
        """Restore with no entry_id or tags raises ToolError."""
        with pytest.raises(ToolError) as exc_info:
            await server_mod.restore_entry()
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert "Provide entry_id or tags" in body["error"]["message"]

    @staticmethod
    async def _trash(entry_id: str, *, expired: bool = False) -> None:
        """Delete an entry. With expired, its own expiry date passed while in the trash."""
        await server_mod.delete_entry(entry_id=entry_id)
        if expired:
            with _store()._pool.connection() as conn:
                conn.execute(
                    "UPDATE entries SET data = jsonb_set(data, '{_original_expires}',"
                    " to_jsonb(now() - interval '1 day')) WHERE id = %s",
                    (entry_id,),
                )

    @pytest.mark.anyio
    @pytest.mark.parametrize("by", ["id", "tags"])
    async def test_an_entry_past_its_date_survives_the_cleanup(self, by: str) -> None:
        """It used to get its old date back, so the next cleanup deleted it for good (#668)."""
        await server_mod.set_preference(key="auto_cleanup", value="true")
        ids = {}
        for name, expired in (("past", True), ("future", False)):
            made = await server_mod.add_context(
                source="s", tags=[name], description=name, expires_days=5
            )
            ids[name] = json.loads(made)["id"]
            await self._trash(ids[name], expired=expired)
            which = {"entry_id": ids[name]} if by == "id" else {"tags": [name]}
            reply = json.loads(await server_mod.restore_entry(**which))
            assert reply["restored"] == 1
            assert reply.get("expiry_removed") == ([ids[name]] if expired else None)
        _store()._do_cleanup()
        found = json.loads(await server_mod.get_knowledge(source="s"))["entries"]
        assert {e["id"]: bool(e.get("expires")) for e in found} == {
            ids["past"]: False,
            ids["future"]: True,
        }

    @pytest.mark.anyio
    async def test_a_suppression_that_has_ended_stays_in_the_trash(self) -> None:
        """Without its end date it would hide alerts for good."""
        made = json.loads(await server_mod.suppress_alert(source="nas"))["id"]
        await self._trash(made, expired=True)
        with pytest.raises(ToolError) as exc_info:
            await server_mod.restore_entry(entry_id=made)
        error = _parse_tool_error(exc_info)["error"]
        assert error["code"] == "suppression_ended"
        assert "Nothing was restored" in error["message"]
        assert _store().get_active_suppressions(TEST_OWNER, "nas") == []

        made = json.loads(await server_mod.suppress_alert(source="nas"))["id"]
        await self._trash(made)
        assert json.loads(await server_mod.restore_entry(entry_id=made))["restored"] == 1

    @pytest.mark.anyio
    async def test_a_logical_key_used_again(self) -> None:
        """A raw database error before, and by tags nothing was restored (#614)."""

        async def save(description: str, key: str | None) -> str:
            made = await server_mod.remember(
                source="s", tags=["t"], description=description, logical_key=key
            )
            return str(json.loads(made)["id"])

        ids = []
        for description in ("first", "second"):
            ids.append(await save(description, "k"))
            await self._trash(ids[-1])
        other = await save("no key", None)
        await self._trash(other)
        live = await save("live", "k")

        with pytest.raises(ToolError) as exc_info:
            await server_mod.restore_entry(entry_id=ids[0])
        error = _parse_tool_error(exc_info)["error"]
        assert (error["code"], error["live_entry_id"]) == ("logical_key_in_use", live)

        reply = json.loads(await server_mod.restore_entry(tags=["t"]))
        assert (reply["restored"], reply["not_restored_count"]) == (1, 2)
        assert {e["entry_id"] for e in reply["not_restored"]} == set(ids)
        assert {e["live_entry_id"] for e in reply["not_restored"]} == {live}
        assert _store().get_entry_by_id(TEST_OWNER, other) is not None

        # Of two that had the key, the one deleted last gets it back.
        await self._trash(live)
        reply = json.loads(await server_mod.restore_entry(tags=["t"]))
        assert reply["restored"] == 1
        assert {e["live_entry_id"] for e in reply["not_restored"]} == {live}

    @pytest.mark.anyio
    async def test_an_old_setting_or_alert_does_not_come_back_beside_a_newer_one(self) -> None:
        """Both were active: an old auto_cleanup=true turned the cleanup on again."""

        async def prefer(value: str) -> str:
            made = await server_mod.set_preference(key="auto_cleanup", value=value)
            entry_id = str(json.loads(made)["id"])
            await server_mod.update_entry(entry_id=entry_id, tags=["t"])
            return entry_id

        async def alert(alert_id: str) -> str:
            made = await server_mod.report_alert(
                source="nas",
                tags=["t"],
                alert_id=alert_id,
                level="warning",
                alert_type="threshold",
                message="m",
            )
            return str(json.loads(made)["id"])

        ids = {
            "old": await prefer("true"),
            "disk": await alert("disk"),
            "fan": await alert("fan"),
        }
        for entry_id in ids.values():
            await self._trash(entry_id)
        new, disk = await prefer("false"), await alert("disk")
        with pytest.raises(ToolError) as exc_info:
            await server_mod.restore_entry(entry_id=ids["old"])
        error = _parse_tool_error(exc_info)["error"]
        assert (error["code"], error["live_entry_id"]) == ("replaced", new)

        reply = json.loads(await server_mod.restore_entry(tags=["t"]))
        assert reply["restored"] == 1
        assert {e["entry_id"]: e["live_entry_id"] for e in reply["not_restored"]} == {
            ids["old"]: new,
            ids["disk"]: disk,
        }
        assert _store().get_entry_by_id(TEST_OWNER, ids["fan"]) is not None

        # If several are in the trash, only the last one deleted comes back.
        await self._trash(new)
        reply = json.loads(await server_mod.restore_entry(tags=["t"]))
        assert reply["restored"] == 1
        assert _store().get_entry_by_id(TEST_OWNER, new) is not None

    @pytest.mark.anyio
    async def test_only_the_same_alert_or_preference_takes_its_place(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = _store()

        def alert(source: str) -> str:
            data = {"alert_id": "disk", "level": "warning", "message": "Full"}
            return store.upsert_alert(TEST_OWNER, source, ["a"], "disk", data).id

        def preference(scope: str) -> str:
            data = {"key": "color", "value": "red", "scope": scope, "description": ""}
            return store.upsert_preference(TEST_OWNER, "color", scope, ["p"], data).id

        # The same alert_id from another source, and the same key in another scope, don't count
        for save in (alert, preference):
            old = save("one")
            await server_mod.delete_entry(entry_id=old)
            save("two")
            assert json.loads(await server_mod.restore_entry(entry_id=old))["restored"] == 1

        # Only one of several deleted copies comes back, and the reply names a few of the others
        monkeypatch.setattr("mcp_awareness.tools._RESTORED_NAMED", 2)
        for _ in range(4):
            await server_mod.delete_entry(entry_id=alert("three"))
        store.soft_delete_by_id(TEST_OWNER, alert("two"))
        store.soft_delete_by_id(TEST_OWNER, alert("one"))
        reply = json.loads(await server_mod.restore_entry(tags=["a"]))
        assert (reply["restored"], reply["not_restored_count"]) == (3, 3)
        assert len(reply["not_restored"]) == 2
        assert len(store.get_active_alerts(TEST_OWNER, "three")) == 1

    @pytest.mark.anyio
    async def test_a_logical_key_used_while_restoring(self) -> None:
        """The other entry isn't saved yet when the restore looks for one."""
        about = {"source": "s", "tags": ["t"], "description": "d"}
        old = json.loads(await server_mod.remember(**about, logical_key="k"))["id"]
        await self._trash(old)
        new = json.loads(await server_mod.remember(**about))["id"]
        store = _store()
        with concurrent.futures.ThreadPoolExecutor(1) as pool, store._pool.connection() as conn:
            with conn.transaction():
                conn.execute("UPDATE entries SET logical_key = 'k' WHERE id = %s", (new,))
                restoring = pool.submit(store.restore_by_tags, TEST_OWNER, ["t"])
                with pytest.raises(concurrent.futures.TimeoutError):
                    restoring.result(timeout=0.5)
            result = restoring.result(timeout=10)
        assert result == ([], [], [(old, "logical_key_in_use", new, None)])

    @pytest.mark.anyio
    @pytest.mark.parametrize("kind", ["alert", "preference"])
    async def test_a_newer_one_saved_while_restoring(self, kind: str) -> None:
        """An old auto_cleanup=true came back beside the false that was saved meanwhile."""
        store = _store()

        def save() -> str:
            if kind == "alert":
                return store.upsert_alert(TEST_OWNER, "s", ["t"], "a", {"alert_id": "a"}).id
            data = {"key": "auto_cleanup", "scope": "global", "value": "v"}
            return store.upsert_preference(TEST_OWNER, "auto_cleanup", "global", ["t"], data).id

        old = save()
        await self._trash(old)
        looked, go_on = threading.Event(), threading.Event()
        restore_rows = store._restore_rows

        def slow(*args: Any) -> None:
            looked.set()
            go_on.wait(10)
            restore_rows(*args)

        with (
            pytest.MonkeyPatch.context() as patch,
            concurrent.futures.ThreadPoolExecutor(2) as pool,
        ):
            patch.setattr(store, "_restore_rows", slow)
            restoring = pool.submit(store.restore_by_tags, TEST_OWNER, ["t"])
            assert looked.wait(10)
            saving = pool.submit(save)
            try:
                with pytest.raises(concurrent.futures.TimeoutError):
                    saving.result(timeout=0.5)
            finally:
                go_on.set()
            assert restoring.result(timeout=10).ids == [old]
            assert saving.result(timeout=10) == old

    def test_restoring_gives_up_in_the_end(self, monkeypatch: pytest.MonkeyPatch) -> None:
        tries = []

        def fail(*args: Any) -> None:
            tries.append(args)
            raise psycopg.errors.DeadlockDetected

        monkeypatch.setattr(_store(), "_try_restore", fail)
        with pytest.raises(psycopg.errors.DeadlockDetected):
            _store().restore_by_id(TEST_OWNER, "x")
        assert len(tries) == 3

    @pytest.mark.anyio
    async def test_a_record_whose_schema_was_deleted(self) -> None:
        """It came back tied to a deleted schema, and couldn't be changed (#531)."""
        about = {"source": "s", "tags": ["t"], "description": "d"}

        async def register() -> str:
            made = await server_mod.register_schema(
                **about, family="schema:restore", version="1.0.0", schema={"type": "object"}
            )
            return str(json.loads(made)["id"])

        schema = await register()
        made = await server_mod.create_record(
            **about,
            logical_key="r",
            schema_ref="schema:restore",
            schema_version="1.0.0",
            content={"a": 1},
        )
        record = json.loads(made)["id"]
        await self._trash(record)
        await self._trash(schema)

        with pytest.raises(ToolError) as exc_info:
            await server_mod.restore_entry(entry_id=record)
        error = _parse_tool_error(exc_info)["error"]
        assert (error["code"], error["schema_entry_id"]) == ("schema_not_found", schema)
        assert "schema:restore:1.0.0 was deleted. Restore the schema first." in error["message"]

        # By tags the schema comes back first, although it was deleted last or not.
        reply = json.loads(await server_mod.restore_entry(tags=["t"]))
        assert reply == {"status": "ok", "restored": 2, "tags": ["t"]}
        await server_mod.update_entry(entry_id=record, content={"a": 2})

        # If the schema is gone for good, registering it again helps too.
        await self._trash(record)
        await self._trash(schema)
        with _store()._pool.connection() as conn:
            conn.execute("DELETE FROM entries WHERE id = %s", (schema,))
        reply = json.loads(await server_mod.restore_entry(tags=["t"]))
        assert (reply["restored"], reply["not_restored"][0]["schema_entry_id"]) == (0, None)
        assert "register_schema" in reply["not_restored"][0]["message"]
        await register()
        assert json.loads(await server_mod.restore_entry(entry_id=record))["restored"] == 1

    @pytest.mark.anyio
    async def test_a_schema_cannot_be_deleted_while_its_record_is_restored(self) -> None:
        about = {"source": "s", "tags": ["t"], "description": "d"}
        ref = {"schema_ref": "schema:restore", "schema_version": "1.0.0"}
        made = await server_mod.register_schema(
            **about, family="schema:restore", version="1.0.0", schema={"type": "object"}
        )
        schema = json.loads(made)["id"]
        made = await server_mod.create_record(**about, **ref, logical_key="r", content={})
        record = json.loads(made)["id"]
        await self._trash(record)
        store = _store()
        key = "schema:restore:1.0.0"
        with concurrent.futures.ThreadPoolExecutor(1) as pool, store._pool.connection() as conn:
            with conn.transaction():
                # A delete of the schema that isn't done yet.
                conn.execute("SELECT pg_advisory_xact_lock(%s)", (_schema_lock_key(key),))
                conn.execute("UPDATE entries SET deleted = now() WHERE id = %s", (schema,))
                restoring = pool.submit(store.restore_by_id, TEST_OWNER, record)
                with pytest.raises(concurrent.futures.TimeoutError):
                    restoring.result(timeout=0.5)
            result = restoring.result(timeout=10)
        assert result.ids == []
        assert result.not_restored[0].reason == "schema_not_found"


class TestGetDeletedTool:
    @pytest.mark.anyio
    async def test_get_deleted_empty(self) -> None:
        result = await server_mod.get_deleted()
        assert json.loads(result)["entries"] == []

    @pytest.mark.anyio
    async def test_get_deleted_shows_trashed(self) -> None:
        result = await server_mod.learn_pattern(source="nas", tags=[], description="trashed")
        entry_id = json.loads(result)["id"]
        await server_mod.delete_entry(entry_id=entry_id)
        trash = json.loads(await server_mod.get_deleted())["entries"]
        assert len(trash) == 1
        assert trash[0]["id"] == entry_id

    @pytest.mark.anyio
    @pytest.mark.parametrize("limit", [-1, -5])
    @pytest.mark.parametrize("tool", ["get_reads", "get_actions", "get_unread", "get_activity"])
    async def test_negative_limit_without_offset(self, tool: str, limit: int) -> None:
        with pytest.raises(ToolError, match="limit must be non-negative"):
            await getattr(server_mod, tool)(limit=limit)
        none = json.loads(await getattr(server_mod, tool)(limit=0))
        assert none["entries"] == [] and none["limit"] == 0

    @pytest.mark.anyio
    async def test_get_deleted_negative_limit(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.get_deleted(limit=-1)
        body = _parse_tool_error(exc_info)
        assert body["error"]["param"] == "limit"

    @pytest.mark.anyio
    async def test_get_deleted_negative_offset(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.get_deleted(offset=-1)
        body = _parse_tool_error(exc_info)
        assert body["error"]["param"] == "offset"


class TestRememberTool:
    @pytest.mark.anyio
    async def test_remember_basic(self) -> None:
        result = await server_mod.remember(
            source="personal", tags=["family"], description="Mom's birthday is March 15"
        )
        data = json.loads(result)
        assert data["status"] == "ok"
        # Visible in get_knowledge
        entries = json.loads(await server_mod.get_knowledge(entry_type="note"))["entries"]
        assert len(entries) == 1
        assert entries[0]["data"]["description"] == "Mom's birthday is March 15"

    @pytest.mark.anyio
    async def test_remember_with_content(self) -> None:
        result = await server_mod.remember(
            source="tools",
            tags=["backup"],
            description="Claude Code skills backup",
            content='{"skills": ["commit", "review-pr"]}',
            content_type="application/json",
            learned_from="claude-code",
        )
        data = json.loads(result)
        assert data["status"] == "ok"
        entries = json.loads(await server_mod.get_knowledge(entry_type="note"))["entries"]
        assert len(entries) == 1
        assert entries[0]["data"]["content_type"] == "application/json"
        assert entries[0]["data"]["learned_from"] == "claude-code"

    @pytest.mark.anyio
    async def test_remember_json_content_as_dict(self) -> None:
        """JSON content that Pydantic deserializes into a dict is stored as string."""
        # Simulate what happens when Pydantic parses a JSON object for a str field
        result = await server_mod.remember(
            source="tools",
            tags=["backup"],
            description="Config snapshot",
            content={"key": "value", "nested": [1, 2, 3]},
            content_type="application/json",
        )
        data = json.loads(result)
        assert data["status"] == "ok"
        entries = json.loads(await server_mod.get_knowledge(entry_type="note"))["entries"]
        # Content should be stored as a JSON string, not a dict
        assert isinstance(entries[0]["data"]["content"], str)
        parsed = json.loads(entries[0]["data"]["content"])
        assert parsed["key"] == "value"

    @pytest.mark.anyio
    async def test_remember_json_content_as_list(self) -> None:
        """JSON array content is also preserved as string."""
        result = await server_mod.remember(
            source="tools",
            tags=["backup"],
            description="List snapshot",
            content=[1, 2, 3],
            content_type="application/json",
        )
        data = json.loads(result)
        assert data["status"] == "ok"
        entries = json.loads(await server_mod.get_knowledge(entry_type="note"))["entries"]
        assert isinstance(entries[0]["data"]["content"], str)
        assert json.loads(entries[0]["data"]["content"]) == [1, 2, 3]

    @pytest.mark.anyio
    async def test_remember_no_content_field_when_omitted(self) -> None:
        await server_mod.remember(source="personal", tags=[], description="simple note")
        entries = json.loads(await server_mod.get_knowledge(entry_type="note"))["entries"]
        assert "content" not in entries[0]["data"]

    @pytest.mark.anyio
    async def test_notes_included_in_get_knowledge(self) -> None:
        await server_mod.remember(source="s", tags=["t"], description="a note")
        await server_mod.learn_pattern(source="s", tags=["t"], description="a pattern")
        entries = json.loads(await server_mod.get_knowledge())["entries"]
        assert len(entries) == 2


class TestUpdateEntryTool:
    @pytest.mark.anyio
    async def test_update_description(self) -> None:
        result = await server_mod.remember(source="personal", tags=["test"], description="original")
        entry_id = json.loads(result)["id"]
        update_result = await server_mod.update_entry(entry_id=entry_id, description="updated")
        data = json.loads(update_result)
        assert data["status"] == "ok"
        # Check the entry was updated
        entries = json.loads(
            await server_mod.get_knowledge(entry_type="note", include_history="true")
        )["entries"]
        assert entries[0]["data"]["description"] == "updated"
        # Check changelog
        changelog = entries[0]["data"]["changelog"]
        assert len(changelog) == 1
        assert changelog[0]["changed"]["description"] == "original"

    @pytest.mark.anyio
    async def test_update_tags(self) -> None:
        result = await server_mod.remember(source="personal", tags=["old-tag"], description="test")
        entry_id = json.loads(result)["id"]
        await server_mod.update_entry(entry_id=entry_id, tags=["new-tag"])
        entries = json.loads(await server_mod.get_knowledge(include_history="true"))["entries"]
        assert entries[0]["tags"] == ["new-tag"]
        assert entries[0]["data"]["changelog"][0]["changed"]["tags"] == ["old-tag"]

    @pytest.mark.anyio
    async def test_update_intention_and_preference(self) -> None:
        """update_entry works on intentions and preferences, as its docstring says (#312)."""
        intention = json.loads(
            await server_mod.remind(goal="Pick up milk", source="personal", tags=[])
        )
        await server_mod.set_preference(key="alert_verbosity", value="one_sentence")
        pref = json.loads(await server_mod.get_knowledge(entry_type="preference"))["entries"][0]
        for entry_id in (intention["id"], pref["id"]):
            result = json.loads(await server_mod.update_entry(entry_id=entry_id, tags=["edited"]))
            assert result["status"] == "ok"
            stored = _store().get_entry_by_id(TEST_OWNER, entry_id)
            assert stored is not None
            assert stored.tags == ["edited"]

    @pytest.mark.anyio
    async def test_update_suppression_rejected(self) -> None:
        result = json.loads(await server_mod.suppress_alert(source="nas", reason="maintenance"))
        with pytest.raises(ToolError) as exc_info:
            await server_mod.update_entry(entry_id=result["id"], description="changed")
        assert _parse_tool_error(exc_info)["error"]["code"] == "not_found"

    @staticmethod
    def _type_sentences(doc: str) -> tuple[set[str], set[str]]:
        """Return the types named in the works-on and can't-be-updated sentences."""
        flat = " ".join(doc.split())
        works = flat.split("Works on ", 1)[1].split(" entries.", 1)[0]
        cant = flat.split("These can't be updated: ", 1)[1].split(".", 1)[0]
        values = {t.value for t in EntryType}
        words_works = set(works.replace(",", " ").split())
        words_cant = set(cant.replace(",", " ").split())
        return values & words_works, values & words_cant

    def test_docstring_names_every_entry_type(self) -> None:
        """Each entry type is in exactly one of update_entry's two type sentences."""
        works, cant = self._type_sentences(server_mod.update_entry.__doc__ or "")
        assert works == {"note", "pattern", "context", "preference", "intention", "record"}
        assert cant == {"status", "alert", "suppression", "schema"}
        assert works | cant == {t.value for t in EntryType}

    def test_docstring_check_catches_a_dropped_type(self) -> None:
        """Dropping 'status' from the can't-be-updated sentence fails the check."""
        doc = (server_mod.update_entry.__doc__ or "").replace("status, alert", "alert", 1)
        works, cant = self._type_sentences(doc)
        assert works | cant != {t.value for t in EntryType}

    @pytest.mark.anyio
    async def test_update_adds_field_the_entry_lacked(self) -> None:
        """A field the entry didn't have is written and logged, for every updatable type."""
        await server_mod.set_preference(key="alert_verbosity", value="one_sentence")
        pref_id = json.loads(await server_mod.get_knowledge(entry_type="preference"))["entries"][0][
            "id"
        ]
        intention_id = json.loads(
            await server_mod.remind(goal="Pick up milk", source="personal", tags=[])
        )["id"]
        note_id = json.loads(
            await server_mod.remember(source="personal", tags=[], description="no content")
        )["id"]
        cases = [
            (pref_id, "description", "How long alert mentions are"),
            (intention_id, "description", "Errand"),
            (note_id, "content", "now with content"),
        ]
        for entry_id, field, value in cases:
            await server_mod.update_entry(entry_id=entry_id, **{field: value})
            stored = _store().get_entry_by_id(TEST_OWNER, entry_id)
            assert stored is not None
            assert stored.data[field] == value
            assert stored.updated is not None
            assert stored.data["changelog"][-1]["changed"] == {field: None}

    @pytest.mark.anyio
    async def test_content_rejected_on_preference_and_intention(self) -> None:
        """content on a preference or intention is refused, nothing is written (#503)."""
        await server_mod.set_preference(key="alert_verbosity", value="one_sentence")
        pref_id = json.loads(await server_mod.get_knowledge(entry_type="preference"))["entries"][0][
            "id"
        ]
        intention_id = json.loads(
            await server_mod.remind(goal="Pick up milk", source="personal", tags=[])
        )["id"]
        cases = [
            (pref_id, "set_preference", "value", "one_sentence"),
            (intention_id, "update_intention", "goal", "Pick up milk"),
        ]
        for entry_id, tool, field, original in cases:
            before = _store().get_entry_by_id(TEST_OWNER, entry_id)
            assert before is not None
            with pytest.raises(ToolError) as exc_info:
                await server_mod.update_entry(
                    entry_id=entry_id, content="changed", description="also changed"
                )
            error = _parse_tool_error(exc_info)["error"]
            assert error["code"] == "invalid_parameter"
            assert error["param"] == "content"
            assert tool in error["suggestion"]
            after = _store().get_entry_by_id(TEST_OWNER, entry_id)
            assert after is not None
            assert after.data == before.data
            assert after.data[field] == original
            assert "content" not in after.data
            assert after.updated == before.updated

    def test_instructions_and_descriptions_say_how_to_find_something(self) -> None:
        """search finds by topic; hint orders one page and can miss the best match (#585)."""
        for text in (
            server_mod.mcp.instructions,
            server_mod.search.__doc__,
            server_mod.get_knowledge.__doc__,
        ):
            words = " ".join((text or "").split())
            assert "by topic" in words
            assert "search" in words and "get_knowledge" in words

    def test_instructions_name_tools_for_preference_value_and_intention_goal(self) -> None:
        """The server instructions point at set_preference and update_intention (#503)."""
        flat = " ".join(server_mod._INSTRUCTIONS.split())
        assert "a preference's value with set_preference" in flat
        assert "an intention's goal can't be changed" in flat
        assert "update_intention" in flat

    @pytest.mark.anyio
    async def test_preference_list_mode_shows_key_value_scope(self) -> None:
        """get_knowledge(mode='list') says what a preference is (#456)."""
        await server_mod.set_preference(key="alert_verbosity", value="one_sentence")
        entries = json.loads(await server_mod.get_knowledge(entry_type="preference", mode="list"))[
            "entries"
        ]
        assert entries[0]["key"] == "alert_verbosity"
        assert entries[0]["value"] == "one_sentence"
        assert entries[0]["scope"] == "global"

    @pytest.mark.anyio
    async def test_update_immutable_type_rejected(self) -> None:
        await server_mod.report_alert(
            source="nas",
            tags=["infra"],
            alert_id="test-alert",
            level="warning",
            alert_type="threshold",
            message="CPU high",
        )
        alerts = _store().get_active_alerts(TEST_OWNER)
        with pytest.raises(ToolError) as exc_info:
            await server_mod.update_entry(entry_id=alerts[0].id, description="changed")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "not_found"
        assert "immutable" in body["error"]["message"]

    @pytest.mark.anyio
    async def test_update_not_found(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.update_entry(entry_id="nonexistent", description="test")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "not_found"

    @pytest.mark.anyio
    async def test_update_no_fields(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.update_entry(entry_id="anything")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert "No fields" in body["error"]["message"]

    @pytest.mark.anyio
    async def test_update_language(self) -> None:
        result = await server_mod.remember(source="personal", tags=["test"], description="bonjour")
        entry_id = json.loads(result)["id"]
        update_result = await server_mod.update_entry(entry_id=entry_id, language="fr")
        data = json.loads(update_result)
        assert data["status"] == "ok"
        entries = json.loads(await server_mod.get_knowledge(include_history="true"))["entries"]
        assert entries[0].get("language") == "french"
        assert entries[0]["data"]["changelog"][0]["changed"]["language"] == SIMPLE

    @pytest.mark.anyio
    async def test_update_noop_same_value(self) -> None:
        result = await server_mod.remember(source="personal", tags=["test"], description="same")
        entry_id = json.loads(result)["id"]
        update_result = await server_mod.update_entry(entry_id=entry_id, description="same")
        data = json.loads(update_result)
        assert data["status"] == "ok"
        # No changelog since nothing changed
        entries = json.loads(await server_mod.get_knowledge(include_history="true"))["entries"]
        assert "changelog" not in entries[0]["data"]

    @pytest.mark.anyio
    async def test_update_json_content(self) -> None:
        """update_entry accepts JSON content that Pydantic deserializes."""
        result = await server_mod.remember(
            source="test", tags=["t"], description="test", content="old"
        )
        entry_id = json.loads(result)["id"]
        await server_mod.update_entry(
            entry_id=entry_id,
            content={"new": "value"},
        )
        entries = json.loads(await server_mod.get_knowledge(entry_type="note"))["entries"]
        assert isinstance(entries[0]["data"]["content"], str)
        assert json.loads(entries[0]["data"]["content"]) == {"new": "value"}

    @pytest.mark.anyio
    async def test_update_source_and_content_type(self) -> None:
        """update_entry can change source and content_type."""
        result = await server_mod.remember(
            source="old-source",
            tags=["t"],
            description="test",
            content="data",
            content_type="text/plain",
        )
        entry_id = json.loads(result)["id"]
        await server_mod.update_entry(
            entry_id=entry_id, source="new-source", content_type="application/json"
        )
        entries = json.loads(
            await server_mod.get_knowledge(source="new-source", include_history="true")
        )["entries"]
        assert len(entries) == 1
        assert entries[0]["data"]["content_type"] == "application/json"

    @pytest.mark.anyio
    async def test_update_pattern(self) -> None:
        result = await server_mod.learn_pattern(
            source="nas", tags=["infra"], description="original pattern"
        )
        entry_id = json.loads(result)["id"]
        await server_mod.update_entry(entry_id=entry_id, description="refined pattern")
        entries = json.loads(
            await server_mod.get_knowledge(entry_type="pattern", include_history="true")
        )["entries"]
        assert entries[0]["data"]["description"] == "refined pattern"

    @pytest.mark.anyio
    async def test_multiple_updates_accumulatechangelog(self) -> None:
        result = await server_mod.remember(source="personal", tags=["test"], description="v1")
        entry_id = json.loads(result)["id"]
        await server_mod.update_entry(entry_id=entry_id, description="v2")
        await server_mod.update_entry(entry_id=entry_id, description="v3")
        entries = json.loads(await server_mod.get_knowledge(include_history="true"))["entries"]
        changelog = entries[0]["data"]["changelog"]
        assert len(changelog) == 2
        assert changelog[0]["changed"]["description"] == "v1"
        assert changelog[1]["changed"]["description"] == "v2"


class TestUnsupportedLanguageAlert:
    @pytest.mark.anyio
    async def test_fires_alert_for_unmapped_language(self, monkeypatch) -> None:
        """When lingua detects a language not in the mapping, an alert is fired."""
        import mcp_awareness.tools as tools_mod

        # Mock resolve_language to return 'simple' (simulating unmapped detection)
        monkeypatch.setattr(tools_mod, "resolve_language", lambda **kwargs: SIMPLE)
        # Mock detect_language_iso to return 'ja' (simulating Japanese detection)
        monkeypatch.setattr(tools_mod, "detect_language_iso", lambda text: "ja")
        await server_mod.remember(
            source="test",
            tags=["lang"],
            description="This is a long enough test sentence for language detection to trigger",
        )
        alerts = _store().get_active_alerts(TEST_OWNER)
        lang_alerts = [a for a in alerts if "unsupported-language" in a.data.get("alert_id", "")]
        assert len(lang_alerts) == 1
        assert lang_alerts[0].data["detected_iso"] == "ja"
        assert lang_alerts[0].data["level"] == "info"

    @pytest.mark.anyio
    async def test_no_alert_when_language_is_mapped(self, monkeypatch) -> None:
        """When lingua detects a mapped language, no alert is fired."""
        import mcp_awareness.tools as tools_mod

        monkeypatch.setattr(tools_mod, "detect_language_iso", lambda text: "en")
        await server_mod.remember(
            source="test",
            tags=["lang"],
            description="This is a long enough English test sentence for detection",
        )
        alerts = _store().get_active_alerts(TEST_OWNER)
        lang_alerts = [a for a in alerts if "unsupported-language" in a.data.get("alert_id", "")]
        assert len(lang_alerts) == 0

    @pytest.mark.anyio
    async def test_alert_failure_does_not_break_write(self, monkeypatch) -> None:
        """If alert firing fails, the write still succeeds."""
        import mcp_awareness.tools as tools_mod

        monkeypatch.setattr(tools_mod, "resolve_language", lambda **kwargs: SIMPLE)
        monkeypatch.setattr(tools_mod, "detect_language_iso", lambda text: "ja")
        original_upsert = _store().upsert_alert
        monkeypatch.setattr(
            _store(), "upsert_alert", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom"))
        )
        result = await server_mod.remember(
            source="test",
            tags=["lang"],
            description="Long enough text for detection to trigger the alert path",
        )
        data = json.loads(result)
        assert data["status"] == "ok"
        # Restore for other tests
        monkeypatch.setattr(_store(), "upsert_alert", original_upsert)

    @pytest.mark.anyio
    async def test_no_alert_when_explicit_language_set(self) -> None:
        """When caller sets language explicitly, no alert fires even if text is foreign."""
        await server_mod.remember(
            source="test",
            tags=["lang"],
            description="日本語のテキスト。これは十分に長いテストです。",
            language="en",
        )
        alerts = _store().get_active_alerts(TEST_OWNER)
        lang_alerts = [a for a in alerts if "unsupported-language" in a.data.get("alert_id", "")]
        assert len(lang_alerts) == 0


class TestGetKnowledgeHistory:
    @pytest.mark.anyio
    async def test_history_stripped_by_default(self) -> None:
        result = await server_mod.remember(source="s", tags=["t"], description="v1")
        entry_id = json.loads(result)["id"]
        await server_mod.update_entry(entry_id=entry_id, description="v2")
        entries = json.loads(await server_mod.get_knowledge())["entries"]
        assert "changelog" not in entries[0]["data"]

    @pytest.mark.anyio
    async def test_history_included_when_true(self) -> None:
        result = await server_mod.remember(source="s", tags=["t"], description="v1")
        entry_id = json.loads(result)["id"]
        await server_mod.update_entry(entry_id=entry_id, description="v2")
        entries = json.loads(await server_mod.get_knowledge(include_history="true"))["entries"]
        assert "changelog" in entries[0]["data"]

    @pytest.mark.anyio
    async def test_history_only(self) -> None:
        await server_mod.remember(source="s", tags=["t"], description="no changes")
        result = await server_mod.remember(source="s", tags=["t"], description="will change")
        entry_id = json.loads(result)["id"]
        await server_mod.update_entry(entry_id=entry_id, description="changed")
        entries = json.loads(await server_mod.get_knowledge(include_history="only"))["entries"]
        assert len(entries) == 1
        assert entries[0]["data"]["description"] == "changed"


class TestGetStatsTool:
    @pytest.mark.anyio
    async def test_get_stats_empty(self) -> None:
        result = await server_mod.get_stats()
        data = json.loads(result)
        assert data["total"] == 0
        assert data["sources"] == []
        assert data["entries"]["note"] == 0

    @pytest.mark.anyio
    async def test_get_stats_with_data(self) -> None:
        await server_mod.remember(source="personal", tags=["t"], description="note")
        await server_mod.learn_pattern(source="nas", tags=["t"], description="pattern")
        await server_mod.add_context(source="nas", tags=["t"], description="context")
        result = await server_mod.get_stats()
        data = json.loads(result)
        assert data["total"] == 3
        assert data["entries"]["note"] == 1
        assert data["entries"]["pattern"] == 1
        assert data["entries"]["context"] == 1
        assert set(data["sources"]) == {"personal", "nas"}

    @pytest.mark.anyio
    async def test_get_stats_counts_tool_calls(self) -> None:
        """tool_calls counts the last 30 days by default, list and full separately (#473)."""
        _store().log_tool_call(TEST_OWNER, "get_knowledge", "list")
        _store().log_tool_call(TEST_OWNER, "get_knowledge", "full", "poller", 1200)
        _store().log_tool_call(TEST_OWNER, "get_stats", None, "poller", 34)
        _store().log_tool_call("stats-other-owner", "get_tags", None, "someone else's")
        try:
            data = json.loads(await server_mod.get_stats())
        finally:
            _store().clear("stats-other-owner")
        since = datetime.fromisoformat(data["tool_calls"]["since"])
        assert abs((now_utc() - since).days - 30) <= 1
        assert data["tool_calls"]["tools"] == {
            "get_knowledge": {"list": 1, "full": 1, "other": 0, "reply_characters": 1200},
            "get_stats": {"list": 0, "full": 0, "other": 1, "reply_characters": 34},
        }
        assert data["tool_calls"]["callers"] == [
            {"caller": "poller", "calls": 2, "reply_characters": 1234},
            {"caller": None, "calls": 1},  # no size recorded
        ]

    @pytest.mark.anyio
    async def test_get_stats_since(self) -> None:
        """since moves the start of the tool-call count."""
        _store().log_tool_call(TEST_OWNER, "get_stats", None)
        later = to_iso(now_utc() + timedelta(minutes=1))
        data = json.loads(await server_mod.get_stats(since=later))
        assert data["tool_calls"] == {"since": later, "tools": {}, "callers": []}

    @pytest.mark.anyio
    async def test_get_stats_rejects_bad_since(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.get_stats(since="not a date")
        assert _parse_tool_error(exc_info)["error"]["param"] == "since"


class TestServerIdentity:
    """What a client learns about the server when it connects (#492)."""

    @pytest.mark.anyio
    async def test_server_reports_its_own_version_and_icons(self) -> None:
        from mcp import Client

        from mcp_awareness import __version__

        async with Client(server_mod.mcp, mode="legacy") as client:
            info = client.server_info
        assert info.name == "mcp-awareness"
        assert info.version == __version__
        assert info.website_url == "https://mcpawareness.com"
        assert info.icons is not None and len(info.icons) == 6
        assert {i.mime_type for i in info.icons} == {"image/svg+xml"}


class TestErrorDetail:
    """Clients see each failure's message, as they did with mcp 1.x (#492).

    mcp 2 tells a client only which tool, resource or prompt failed when it raises
    something unexpected. These pin the text clients get for every kind of failure.
    """

    @staticmethod
    def _server() -> Any:
        m = server_mod._AwarenessMCP(name="error-test")

        @m.tool()
        async def crash() -> str:
            raise RuntimeError("boom")

        @m.tool()
        async def db_down() -> str:
            raise psycopg.OperationalError("connection to server failed: Connection refused")

        @m.tool()
        async def refuse() -> str:
            raise ToolError(json.dumps({"status": "error", "error": {"code": "invalid_parameter"}}))

        @m.tool()
        async def count(n: int) -> str:
            return str(n)

        @m.resource("res://crash")
        async def crash_resource() -> str:
            raise RuntimeError("boom")

        @m.resource("res://t/{name}")
        async def crash_template(name: str) -> str:
            raise RuntimeError(f"no {name}")

        @m.prompt(name="crash_prompt")
        async def crash_prompt() -> str:
            raise RuntimeError("boom")

        @m.prompt(name="needs_arg")
        async def needs_arg(topic: str) -> str:
            return topic

        return m

    @staticmethod
    async def _call(name: str, args: dict[str, Any]) -> tuple[bool, str]:
        from mcp import Client

        async with Client(TestErrorDetail._server(), mode="legacy") as client:
            result = await client.call_tool(name, args)
        return result.is_error, result.content[0].text

    @pytest.mark.anyio
    async def test_unexpected_tool_error_keeps_message(self, caplog) -> None:
        caplog.set_level("ERROR")
        assert await self._call("crash", {}) == (True, "Error executing tool crash: boom")
        # Still reported as a crash: logged at ERROR with the original traceback.
        record = next(r for r in caplog.records if "unexpected exception" in r.getMessage())
        assert record.levelname == "ERROR"
        assert isinstance(record.exc_info[1].__cause__, RuntimeError)

    @pytest.mark.anyio
    async def test_database_error_keeps_message(self) -> None:
        assert await self._call("db_down", {}) == (
            True,
            "Error executing tool db_down: connection to server failed: Connection refused",
        )

    @pytest.mark.anyio
    async def test_tool_error_payload_unchanged(self) -> None:
        is_error, text = await self._call("refuse", {})
        assert is_error
        prefix = "Error executing tool refuse: "
        assert text.startswith(prefix)
        assert json.loads(text[len(prefix) :])["error"]["code"] == "invalid_parameter"

    @pytest.mark.anyio
    async def test_validation_error(self) -> None:
        is_error, text = await self._call("count", {"n": "abc"})
        assert is_error
        assert text.startswith("Error executing tool count: 1 validation error for countArguments")

    @pytest.mark.anyio
    async def test_unknown_tool(self) -> None:
        assert await self._call("nope", {}) == (True, "Unknown tool: nope")

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("uri", "message"),
        [
            ("res://crash", "Error reading resource res://crash: boom"),
            ("res://t/x", "Error creating resource from template res://t/x: no x"),
        ],
    )
    @pytest.mark.parametrize("mode", ["legacy", "auto"])
    async def test_resource_error_keeps_message(self, uri: str, message: str, mode: str) -> None:
        from mcp import Client, MCPError

        async with Client(self._server(), mode=mode) as client:  # type: ignore[arg-type]
            with pytest.raises(MCPError) as exc_info:
                await client.read_resource(uri)
        assert exc_info.value.message == message
        assert exc_info.value.code == -32603
        assert exc_info.value.data == {"uri": uri}

    @pytest.mark.anyio
    @pytest.mark.parametrize("mode", ["legacy", "auto"])
    async def test_unknown_resource(self, mode: str) -> None:
        from mcp import Client, MCPError

        async with Client(self._server(), mode=mode) as client:  # type: ignore[arg-type]
            with pytest.raises(MCPError) as exc_info:
                await client.read_resource("res://nope")
        assert exc_info.value.code == -32602
        assert exc_info.value.data == {"uri": "res://nope"}

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("name", "args", "message", "code"),
        [
            ("crash_prompt", {}, "Error rendering prompt crash_prompt: boom", -32603),
            ("needs_arg", {}, "Missing required arguments: {'topic'}", -32602),
            ("nope", {}, "Unknown prompt: nope", -32602),
        ],
    )
    @pytest.mark.parametrize("mode", ["legacy", "auto"])
    async def test_prompt_error_keeps_message(
        self, name: str, args: dict[str, str], message: str, code: int, mode: str
    ) -> None:
        from mcp import Client, MCPError

        async with Client(self._server(), mode=mode) as client:  # type: ignore[arg-type]
            with pytest.raises(MCPError) as exc_info:
                await client.get_prompt(name, args)
        assert exc_info.value.message == message
        assert exc_info.value.code == code

    @pytest.mark.anyio
    async def test_prompt_value_error_without_cause_passes_through(self) -> None:
        """A ValueError the SDK raises without a cause is left as it is."""
        from unittest.mock import patch

        from mcp.server.mcpserver import MCPServer

        m = self._server()
        with (
            patch.object(MCPServer, "get_prompt", side_effect=ValueError("bare")),
            pytest.raises(ValueError, match=r"^bare$"),
        ):
            await m.get_prompt("anything")

    @pytest.mark.anyio
    async def test_prompt_crash_is_logged_with_traceback(self, caplog) -> None:
        from mcp import Client, MCPError

        caplog.set_level("ERROR")
        async with Client(self._server(), mode="auto") as client:
            with pytest.raises(MCPError):
                await client.get_prompt("crash_prompt", {})
        record = next(r for r in caplog.records if "crash_prompt" in r.getMessage())
        assert record.levelname == "ERROR"
        assert record.exc_info is not None and isinstance(record.exc_info[1], RuntimeError)


class TestToolCallLogging:
    """Every tool call through MCP queues one tool_calls row (#473)."""

    @staticmethod
    def _server() -> Any:
        m = server_mod._AwarenessMCP(name="tool-call-test")

        @m.tool()
        async def listing(mode: str | None = None) -> str:
            return "listed"

        @m.tool()
        async def plain() -> str:
            return "plain"

        return m

    @staticmethod
    def _counts(owner_id: str = TEST_OWNER, sizes: bool = False) -> dict[str, dict[str, int]]:
        server_mod._tool_call_pool.submit(lambda: None).result(timeout=10)
        counts = _store().get_tool_call_counts(owner_id, now_utc() - timedelta(days=1))
        for tool in counts.values():
            if not sizes:
                tool.pop("reply_characters", None)
        return counts

    def test_server_counts_calls(self) -> None:
        assert isinstance(server_mod.mcp, server_mod._AwarenessMCP)

    def test_real_mode_tools_expose_mode(self) -> None:
        """Mode is read from the tool's parameters, which include it for list-mode tools."""
        assert "mode" in Tool.from_function(server_mod.get_knowledge).parameters["properties"]
        assert "mode" not in Tool.from_function(server_mod.get_stats).parameters["properties"]

    @pytest.mark.anyio
    async def test_mode_and_no_mode_calls_are_recorded(self) -> None:
        m = self._server()
        await m.call_tool("listing", {"mode": "list"})
        await m.call_tool("listing", {"mode": "full"})
        await m.call_tool("listing", {})
        await m.call_tool("plain", {})
        assert self._counts() == {
            "listing": {"list": 1, "full": 2, "other": 0},
            "plain": {"list": 0, "full": 0, "other": 1},
        }

    @pytest.mark.anyio
    async def test_calls_are_recorded_for_the_callers_owner(self) -> None:
        token = server_mod._owner_ctx.set("tool-call-alice")
        try:
            await self._server().call_tool("plain", {})
        finally:
            server_mod._owner_ctx.reset(token)
        try:
            assert self._counts("tool-call-alice") == {"plain": {"list": 0, "full": 0, "other": 1}}
            assert self._counts() == {}
        finally:
            _store().clear("tool-call-alice")

    @pytest.mark.anyio
    async def test_the_callers_name_is_recorded(self) -> None:
        m = self._server()
        with caller.acting_as(caller.Caller("poller", "key")):
            await m.call_tool("plain", {})
            await m.call_tool("listing", {})
        await m.call_tool("plain", {})
        self._counts()  # waits until the calls are written
        assert _store().get_caller_counts(TEST_OWNER, now_utc() - timedelta(days=1)) == [
            {"caller": "poller", "calls": 2, "reply_characters": len("plain" + "listed")},
            {"caller": None, "calls": 1, "reply_characters": len("plain")},
        ]

    @pytest.mark.anyio
    async def test_a_call_that_fails_is_recorded_without_a_size(self) -> None:
        m = self._server()

        @m.tool()
        async def broken() -> str:
            raise RuntimeError("no")

        @m.tool()
        async def slow() -> str:
            await anyio.sleep(60)
            return "too late"

        with pytest.raises(ToolError):
            await m.call_tool("broken", {})
        with anyio.move_on_after(0.1):  # as when a client cancels
            await m.call_tool("slow", {})
        await m.call_tool("plain", {})
        assert self._counts(sizes=True) == {
            "broken": {"list": 0, "full": 0, "other": 1},
            "slow": {"list": 0, "full": 0, "other": 1},
            "plain": {"list": 0, "full": 0, "other": 1, "reply_characters": len("plain")},
        }

    @pytest.mark.anyio
    async def test_unknown_tool_is_not_recorded(self) -> None:
        with pytest.raises(ToolError):
            await self._server().call_tool("missing", {})
        assert self._counts() == {}

    @pytest.mark.anyio
    async def test_failing_write_does_not_fail_the_call(self, monkeypatch) -> None:
        def boom(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("db down")

        monkeypatch.setattr(_store(), "log_tool_call", boom)
        result = await self._server().call_tool("plain", {})
        assert "plain" in str(result)
        server_mod._tool_call_pool.submit(lambda: None).result(timeout=10)

    @pytest.mark.anyio
    async def test_failing_queue_does_not_fail_the_call(self, monkeypatch) -> None:
        def boom(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("pool shut down")

        monkeypatch.setattr(server_mod._tool_call_pool, "submit", boom)
        result = await self._server().call_tool("listing", {"mode": "list"})
        assert "listed" in str(result)
        assert server_mod._tool_calls_queued == 0

    @pytest.mark.anyio
    async def test_full_queue_drops_the_row(self, monkeypatch) -> None:
        """Past the queue limit a call isn't recorded, but still runs."""
        m = self._server()
        monkeypatch.setattr(server_mod, "_TOOL_CALL_QUEUE_LIMIT", 0)
        assert "plain" in str(await m.call_tool("plain", {}))
        assert self._counts() == {}
        monkeypatch.setattr(server_mod, "_TOOL_CALL_QUEUE_LIMIT", 1000)
        await m.call_tool("plain", {})
        assert self._counts() == {"plain": {"list": 0, "full": 0, "other": 1}}
        assert server_mod._tool_calls_queued == 0

    def test_exit_hook_cancels_queued_rows(self, monkeypatch) -> None:
        """The exit hook shuts the pool down and cancels rows not yet started."""
        import concurrent.futures

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        gate = threading.Event()
        pool.submit(gate.wait, 10)
        queued = pool.submit(lambda: None)
        monkeypatch.setattr(server_mod, "_tool_call_pool", pool)
        server_mod._drop_queued_tool_calls()
        gate.set()
        assert queued.cancelled()
        pool.shutdown()

    def test_exit_drops_queued_rows(self) -> None:
        """With the database down, exit doesn't wait to write each queued row.

        20 rows at a 1-second connection timeout each would take about 20 s.
        """
        import subprocess
        import sys
        import textwrap
        import time

        script = textwrap.dedent(
            """
            import time
            from psycopg_pool import ConnectionPool
            from mcp_awareness import server
            from mcp_awareness.postgres_store import PostgresStore

            s = PostgresStore.__new__(PostgresStore)
            s._pool = ConnectionPool("postgresql://nobody@127.0.0.1:1/none", min_size=1)
            server.store = s
            for _ in range(20):
                server._queue_tool_call("o", "get_stats", None)
            time.sleep(0.2)
            """
        )
        t0 = time.monotonic()
        subprocess.run([sys.executable, "-c", script], capture_output=True, timeout=60)
        assert time.monotonic() - t0 < 8

    @pytest.mark.anyio
    async def test_calls_over_mcp_are_recorded(self) -> None:
        """A call through a real MCP client session reaches the override."""
        from mcp import Client

        m = self._server()
        async with Client(m) as client:
            result = await client.call_tool("listing", {"mode": "list"})
            await client.call_tool("plain", {})
        assert not result.is_error
        assert self._counts() == {
            "listing": {"list": 1, "full": 0, "other": 0},
            "plain": {"list": 0, "full": 0, "other": 1},
        }


class TestGetTagsTool:
    @pytest.mark.anyio
    async def test_get_tags_empty(self) -> None:
        result = await server_mod.get_tags()
        assert json.loads(result) == []

    @pytest.mark.anyio
    async def test_get_tags_with_data(self) -> None:
        await server_mod.remember(source="s", tags=["infra", "nas"], description="a")
        await server_mod.remember(source="s", tags=["infra"], description="b")
        await server_mod.remember(source="s", tags=["personal"], description="c")
        result = await server_mod.get_tags()
        tags = json.loads(result)
        # infra should be first (count=2)
        assert tags[0]["tag"] == "infra"
        assert tags[0]["count"] == 2
        assert len(tags) == 3


class TestLogicalKeyUpsert:
    @pytest.mark.anyio
    async def test_remember_with_logical_key_creates(self) -> None:
        result = await server_mod.remember(
            source="project",
            tags=["status"],
            description="initial status",
            logical_key="project-status",
        )
        data = json.loads(result)
        assert data["status"] == "ok"
        assert data["action"] == "created"

    @pytest.mark.anyio
    async def test_remember_with_logical_key_upserts(self) -> None:
        await server_mod.remember(
            source="project",
            tags=["status"],
            description="v1",
            logical_key="project-status",
        )
        result = await server_mod.remember(
            source="project",
            tags=["status"],
            description="v2",
            logical_key="project-status",
        )
        data = json.loads(result)
        assert data["status"] == "ok"
        assert data["action"] == "updated"
        # Only one entry should exist
        entries = json.loads(await server_mod.get_knowledge(entry_type="note"))["entries"]
        assert len(entries) == 1
        assert entries[0]["data"]["description"] == "v2"

    @pytest.mark.anyio
    async def test_logical_key_tracks_changelog(self) -> None:
        await server_mod.remember(
            source="project",
            tags=["status"],
            description="original",
            logical_key="my-key",
        )
        await server_mod.remember(
            source="project",
            tags=["status"],
            description="updated",
            logical_key="my-key",
        )
        entries = json.loads(
            await server_mod.get_knowledge(entry_type="note", include_history="true")
        )["entries"]
        assert len(entries) == 1
        changelog = entries[0]["data"]["changelog"]
        assert len(changelog) == 1
        assert changelog[0]["changed"]["description"] == "original"

    @pytest.mark.anyio
    async def test_logical_key_upsert_updates_tags(self) -> None:
        await server_mod.remember(
            source="project", tags=["v1-tag"], description="initial", logical_key="tag-test"
        )
        await server_mod.remember(
            source="project", tags=["v2-tag"], description="initial", logical_key="tag-test"
        )
        entries = json.loads(await server_mod.get_knowledge(entry_type="note"))["entries"]
        assert len(entries) == 1
        assert entries[0]["tags"] == ["v2-tag"]

    @pytest.mark.anyio
    async def test_different_logical_keys_no_conflict(self) -> None:
        await server_mod.remember(
            source="project", tags=["a"], description="one", logical_key="key-1"
        )
        await server_mod.remember(
            source="project", tags=["b"], description="two", logical_key="key-2"
        )
        entries = json.loads(await server_mod.get_knowledge(entry_type="note"))["entries"]
        assert len(entries) == 2

    @pytest.mark.anyio
    async def test_same_key_different_source_no_conflict(self) -> None:
        await server_mod.remember(
            source="project-a", tags=["s"], description="a", logical_key="status"
        )
        await server_mod.remember(
            source="project-b", tags=["s"], description="b", logical_key="status"
        )
        entries = json.loads(await server_mod.get_knowledge(entry_type="note"))["entries"]
        assert len(entries) == 2

    @pytest.mark.anyio
    async def test_no_logical_key_no_upsert(self) -> None:
        await server_mod.remember(source="s", tags=["t"], description="first")
        await server_mod.remember(source="s", tags=["t"], description="second")
        entries = json.loads(await server_mod.get_knowledge(entry_type="note"))["entries"]
        assert len(entries) == 2  # no dedup without logical_key

    @pytest.mark.anyio
    async def test_upsert_noop_same_content(self) -> None:
        await server_mod.remember(source="project", tags=["s"], description="same", logical_key="k")
        result = await server_mod.remember(
            source="project", tags=["s"], description="same", logical_key="k"
        )
        data = json.loads(result)
        assert data["action"] == "updated"  # matched, but no changelog since nothing changed
        entries = json.loads(
            await server_mod.get_knowledge(entry_type="note", include_history="true")
        )["entries"]
        assert "changelog" not in entries[0]["data"]


# ------------------------------------------------------------------
# Prompts
# ------------------------------------------------------------------


class TestPrompts:
    @pytest.mark.anyio
    async def test_agent_instructions_empty(self) -> None:
        """Returns fallback message when no prompt entries exist."""
        result = await server_mod.agent_instructions()
        assert "No agent instructions found" in result

    @pytest.mark.anyio
    async def test_agent_instructions_from_store(self) -> None:
        """Composes instructions from awareness-prompt entries."""
        await server_mod.remember(
            source="awareness-prompt",
            tags=["memory-prompt"],
            description="Awareness prompt Entry 1 (Core): Start with get_briefing.",
        )
        await server_mod.remember(
            source="awareness-prompt",
            tags=["memory-prompt"],
            description="Awareness prompt Entry 2 (Reading): Call get_knowledge before answering.",
        )
        result = await server_mod.agent_instructions()
        assert "# Awareness Agent Instructions" in result
        assert "## Core" in result
        assert "## Reading" in result
        assert "get_briefing" in result

    @pytest.mark.anyio
    async def test_agent_instructions_sorted(self) -> None:
        """Entries are sorted by entry number, not insertion order."""
        # Insert out of order
        await server_mod.remember(
            source="awareness-prompt",
            tags=["memory-prompt"],
            description="Awareness prompt Entry 3 (Writing): Use remember for notes.",
        )
        await server_mod.remember(
            source="awareness-prompt",
            tags=["memory-prompt"],
            description="Awareness prompt Entry 1 (Core): Start with get_briefing.",
        )
        result = await server_mod.agent_instructions()
        core_pos = result.index("## Core")
        writing_pos = result.index("## Writing")
        assert core_pos < writing_pos

    @pytest.mark.anyio
    async def test_agent_instructions_non_matching_format(self) -> None:
        """Entries without 'Entry N (Name):' pattern fall through to raw description."""
        await server_mod.remember(
            source="awareness-prompt",
            tags=["memory-prompt"],
            description="Just a plain instruction without the standard format.",
        )
        result = await server_mod.agent_instructions()
        assert "# Awareness Agent Instructions" in result
        assert "Just a plain instruction" in result

    @pytest.mark.anyio
    async def test_project_context_empty(self) -> None:
        result = await server_mod.project_context(repo_name="nonexistent")
        assert "No knowledge or alerts found" in result

    @pytest.mark.anyio
    async def test_project_context_with_entries(self) -> None:
        await server_mod.remember(
            source="test-project",
            tags=["my-repo"],
            description="Architecture uses 4-file layout.",
        )
        result = await server_mod.project_context(repo_name="my-repo")
        assert "# Project Context: my-repo" in result
        assert "Architecture uses 4-file layout" in result

    @pytest.mark.anyio
    async def test_project_context_with_alerts(self) -> None:
        """Project context includes active alerts for the repo tag."""
        await server_mod.report_alert(
            source="ci",
            tags=["my-repo"],
            alert_id="build-fail",
            level="critical",
            alert_type="threshold",
            message="Build failed on main",
        )
        result = await server_mod.project_context(repo_name="my-repo")
        assert "Active Alerts" in result
        assert "critical" in result
        assert "Build failed on main" in result

    @pytest.mark.anyio
    async def test_project_context_truncates_long_descriptions(self) -> None:
        """Descriptions longer than 200 chars are truncated."""
        long_desc = "A" * 250
        await server_mod.remember(
            source="test-project",
            tags=["long-repo"],
            description=long_desc,
        )
        result = await server_mod.project_context(repo_name="long-repo")
        assert "A" * 200 + "..." in result
        assert "A" * 201 not in result.replace("...", "")

    @pytest.mark.anyio
    async def test_system_status_empty(self) -> None:
        result = await server_mod.system_status(source="nonexistent")
        assert "No status or alerts found" in result

    @pytest.mark.anyio
    async def test_system_status_with_data(self) -> None:
        await server_mod.report_status(
            source="test-nas",
            tags=["infra"],
            metrics={"cpu": 45, "memory": 60},
        )
        result = await server_mod.system_status(source="test-nas")
        assert "# System Status: test-nas" in result
        assert "cpu: 45" in result

    @pytest.mark.anyio
    async def test_system_status_with_description(self) -> None:
        """Status entries with a description field in data show it in the output."""
        _store().upsert_status(
            TEST_OWNER,
            "test-nas-desc",
            ["infra"],
            {"metrics": {"cpu": 10}, "description": "All systems nominal", "ttl_sec": 120},
        )
        result = await server_mod.system_status(source="test-nas-desc")
        assert "All systems nominal" in result

    @pytest.mark.anyio
    async def test_system_status_with_alerts_and_patterns(self) -> None:
        """System status includes alerts and known patterns for the source."""
        await server_mod.report_status(
            source="test-sys",
            tags=["infra"],
            metrics={"disk": 90},
        )
        await server_mod.report_alert(
            source="test-sys",
            tags=["infra"],
            alert_id="disk-full",
            level="warning",
            alert_type="threshold",
            message="Disk usage above 90%",
        )
        await server_mod.learn_pattern(
            source="test-sys",
            tags=["infra"],
            description="disk pattern",
            conditions={"metric": "disk", "threshold": 90},
            effect="performance degrades",
        )
        result = await server_mod.system_status(source="test-sys")
        assert "Active Alerts" in result
        assert "warning" in result
        assert "Disk usage above 90%" in result
        assert "Known Patterns" in result
        assert '- When: {"metric": "disk", "threshold": 90} -> performance degrades' in result

    @pytest.mark.anyio
    async def test_system_status_pattern_without_conditions(self) -> None:
        await server_mod.report_status(source="bare", tags=[], metrics={})
        await server_mod.learn_pattern(source="bare", tags=[], description="Noisy on boot")
        result = await server_mod.system_status(source="bare")
        assert "- When: any time -> Noisy on boot" in result

    @pytest.mark.anyio
    async def test_write_guide(self) -> None:
        await server_mod.remember(
            source="test-src", tags=["alpha", "beta"], description="test note"
        )
        result = await server_mod.write_guide()
        assert "# Awareness Write Guide" in result
        assert "test-src" in result
        assert "alpha" in result

    @pytest.mark.anyio
    async def test_write_guide_many_tags(self) -> None:
        """Write guide caps tag list at 30 and shows overflow count."""
        for i in range(35):
            await server_mod.remember(
                source=f"src-{i}",
                tags=[f"tag-{i:03d}"],
                description=f"note {i}",
            )
        result = await server_mod.write_guide()
        assert "and 5 more" in result

    @pytest.mark.anyio
    async def test_catchup_empty(self) -> None:
        result = await server_mod.catchup(hours=24)
        assert "Nothing changed" in result

    @pytest.mark.anyio
    async def test_catchup_with_recent(self) -> None:
        await server_mod.remember(source="test-src", tags=["t"], description="recent note")
        result = await server_mod.catchup(hours=24)
        assert "recent note" in result
        assert "[new]" in result

    @pytest.mark.anyio
    async def test_catchup_with_alerts(self) -> None:
        """Catchup shows recent alerts."""
        await server_mod.report_alert(
            source="ci",
            tags=["test"],
            alert_id="catchup-alert",
            level="critical",
            alert_type="threshold",
            message="Deploy failed",
        )
        result = await server_mod.catchup(hours=24)
        assert "New/Updated Alerts" in result
        assert "critical" in result
        assert "Deploy failed" in result

    @pytest.mark.anyio
    async def test_catchup_truncates_long_descriptions(self) -> None:
        """Catchup truncates knowledge descriptions over 150 chars."""
        long_desc = "B" * 200
        await server_mod.remember(source="test-src", tags=["t"], description=long_desc)
        result = await server_mod.catchup(hours=24)
        assert "B" * 150 + "..." in result


class TestCustomPrompts:
    @pytest.mark.anyio
    async def test_custom_prompt_no_vars(self) -> None:
        """Custom prompt with no template variables."""
        await server_mod.remember(
            source="custom-prompt",
            tags=["prompt"],
            description="Daily standup summary",
            content="Summarize all active alerts and recent changes.",
            logical_key="standup",
        )
        server_mod._sync_custom_prompts(force=True)
        pm = server_mod.mcp._prompt_manager
        assert "user/standup" in pm._prompts
        prompt = pm._prompts["user/standup"]
        assert prompt.description == "Daily standup summary"

    @pytest.mark.anyio
    async def test_custom_prompt_with_vars(self) -> None:
        """Custom prompt extracts {{var}} as arguments."""
        await server_mod.remember(
            source="custom-prompt",
            tags=["prompt"],
            description="Project review",
            content="Review project {{repo_name}} focusing on {{area}}.",
            logical_key="project-review",
        )
        server_mod._sync_custom_prompts(force=True)
        pm = server_mod.mcp._prompt_manager
        prompt = pm._prompts["user/project-review"]
        arg_names = [a.name for a in (prompt.arguments or [])]
        assert "repo_name" in arg_names
        assert "area" in arg_names

    @pytest.mark.anyio
    async def test_custom_prompt_renders(self) -> None:
        """Custom prompt renders template variables."""
        await server_mod.remember(
            source="custom-prompt",
            tags=["prompt"],
            description="Greeting",
            content="Hello {{name}}, welcome to {{project}}!",
            logical_key="greeting",
        )
        server_mod._sync_custom_prompts(force=True)
        pm = server_mod.mcp._prompt_manager
        prompt = pm._prompts["user/greeting"]
        result = await prompt.fn(name="Chris", project="awareness")
        assert result == "Hello Chris, welcome to awareness!"

    @pytest.mark.anyio
    async def test_custom_prompt_removal(self) -> None:
        """Deleted custom prompts are removed on next sync."""
        await server_mod.remember(
            source="custom-prompt",
            tags=["prompt"],
            description="Temporary",
            content="temp",
            logical_key="temp",
        )
        server_mod._sync_custom_prompts(force=True)
        pm = server_mod.mcp._prompt_manager
        assert "user/temp" in pm._prompts
        # Delete and re-sync
        entry_id = server_mod.store.get_entries(TEST_OWNER, source="custom-prompt")[0].id
        server_mod.store.soft_delete_by_id(TEST_OWNER, entry_id)
        server_mod._sync_custom_prompts(force=True)
        assert "user/temp" not in pm._prompts

    @pytest.mark.anyio
    async def test_sync_uses_default_owner_not_request_owner(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_sync_custom_prompts queries DEFAULT_OWNER, not _owner_id().

        Regression test for MEDIUM #14: in a multi-tenant deployment,
        _owner_id() returns the authenticated user, but custom prompts
        are global server config scoped to DEFAULT_OWNER.
        """
        # Store a custom prompt under DEFAULT_OWNER (TEST_OWNER)
        await server_mod.remember(
            source="custom-prompt",
            tags=["prompt"],
            description="Owner test",
            content="owned prompt",
            logical_key="owner-test",
        )
        # Simulate a request context where _owner_id() returns a different user
        monkeypatch.setattr(server_mod, "_owner_id", lambda: "user-b")
        server_mod._sync_custom_prompts(force=True)
        pm = server_mod.mcp._prompt_manager
        # The prompt should still be found because sync uses DEFAULT_OWNER
        assert "user/owner-test" in pm._prompts

    @pytest.mark.anyio
    async def test_sync_debounce_skips_when_recent(self) -> None:
        """_sync_custom_prompts debounce skips DB hit within interval.

        Regression test for MEDIUM #15: without debounce, every call to
        agent_instructions triggers a DB round-trip.
        """
        await server_mod.remember(
            source="custom-prompt",
            tags=["prompt"],
            description="Debounce test",
            content="debounce",
            logical_key="debounce-test",
        )
        # Force-sync to populate and set the timestamp
        server_mod._sync_custom_prompts(force=True)
        pm = server_mod.mcp._prompt_manager
        assert "user/debounce-test" in pm._prompts

        # Manually remove the prompt from the registry to detect re-sync
        del pm._prompts["user/debounce-test"]

        # Non-forced call should be debounced (no re-sync)
        server_mod._sync_custom_prompts()
        assert "user/debounce-test" not in pm._prompts

    @pytest.mark.anyio
    async def test_sync_debounce_allows_after_interval(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_sync_custom_prompts re-syncs after the debounce interval elapses."""
        await server_mod.remember(
            source="custom-prompt",
            tags=["prompt"],
            description="Interval test",
            content="interval",
            logical_key="interval-test",
        )
        server_mod._sync_custom_prompts(force=True)
        pm = server_mod.mcp._prompt_manager
        assert "user/interval-test" in pm._prompts

        # Remove from registry to detect re-sync
        del pm._prompts["user/interval-test"]

        # Pretend the last sync happened long ago
        monkeypatch.setattr(server_mod, "_last_prompt_sync", 0.0)

        # Non-forced call should now re-sync
        server_mod._sync_custom_prompts()
        assert "user/interval-test" in pm._prompts


# ---------------------------------------------------------------------------
# List mode and since filter
# ---------------------------------------------------------------------------


class TestListModeAndSince:
    @pytest.mark.anyio
    async def test_get_knowledge_list_mode(self) -> None:
        s = _store()
        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=["demo"],
                created=now_utc(),
                expires=None,
                data={"description": "A test note", "content": "lots of content here"},
            ),
        )
        # Full mode — includes data with content
        full = json.loads(await server_mod.get_knowledge())["entries"]
        assert len(full) == 1
        assert "data" in full[0]
        assert full[0]["data"].get("content") == "lots of content here"

        # List mode — metadata only, no data/content
        listing = json.loads(await server_mod.get_knowledge(mode="list"))["entries"]
        assert len(listing) == 1
        assert "data" not in listing[0]
        assert listing[0]["description"] == "A test note"
        assert listing[0]["source"] == "test"
        assert listing[0]["tags"] == ["demo"]

    @pytest.mark.anyio
    async def test_get_alerts_list_mode(self) -> None:
        s = _store()
        s.upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "a1",
            {"alert_id": "a1", "level": "warning", "message": "CPU high", "resolved": False},
        )
        full = json.loads(await server_mod.get_alerts())["entries"]
        assert "data" in full[0]
        listing = json.loads(await server_mod.get_alerts(mode="list"))["entries"]
        assert "data" not in listing[0]

    @pytest.mark.anyio
    async def test_get_knowledge_since(self) -> None:
        from datetime import datetime, timedelta

        from mcp_awareness.schema import Entry, EntryType, make_id

        s = _store()
        old = datetime.now(UTC) - timedelta(hours=2)
        s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=[],
                created=old,
                expires=None,
                data={"description": "old note"},
            ),
        )
        s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=[],
                created=datetime.now(UTC),
                expires=None,
                data={"description": "recent note"},
            ),
        )
        cutoff = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        result = json.loads(await server_mod.get_knowledge(since=cutoff))["entries"]
        assert len(result) == 1
        assert result[0]["data"]["description"] == "recent note"

    @pytest.mark.anyio
    async def test_get_deleted_list_mode(self) -> None:
        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        s = _store()
        entry = s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=["demo"],
                created=now_utc(),
                expires=None,
                data={"description": "will delete", "content": "big content"},
            ),
        )
        s.soft_delete_by_id(TEST_OWNER, entry.id)
        listing = json.loads(await server_mod.get_deleted(mode="list"))["entries"]
        assert len(listing) == 1
        assert "data" not in listing[0]
        assert listing[0]["description"] == "will delete"

    @pytest.mark.anyio
    async def test_get_alerts_since(self) -> None:
        from datetime import datetime, timedelta

        s = _store()
        old = datetime.now(UTC) - timedelta(hours=2)
        s.upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "old-alert",
            {"alert_id": "old-alert", "level": "warning", "message": "old", "resolved": False},
        )
        # Backdate the alert
        with s._pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE entries SET updated = %s WHERE data->>'alert_id' = 'old-alert'",
                (old,),
            )
        s.upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "recent-alert",
            {
                "alert_id": "recent-alert",
                "level": "warning",
                "message": "recent",
                "resolved": False,
            },
        )
        cutoff = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        result = json.loads(await server_mod.get_alerts(since=cutoff))["entries"]
        assert len(result) == 1
        assert result[0]["data"]["alert_id"] == "recent-alert"

    @pytest.mark.anyio
    async def test_get_knowledge_source_sql_filter(self) -> None:
        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        s = _store()
        s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="alpha",
                tags=[],
                created=now_utc(),
                expires=None,
                data={"description": "from alpha"},
            ),
        )
        s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="beta",
                tags=[],
                created=now_utc(),
                expires=None,
                data={"description": "from beta"},
            ),
        )
        result = json.loads(await server_mod.get_knowledge(source="alpha"))["entries"]
        assert len(result) == 1
        assert result[0]["data"]["description"] == "from alpha"

    @pytest.mark.anyio
    async def test_since_empty_string_returns_error(self) -> None:
        with pytest.raises(ToolError):
            await server_mod.get_knowledge(since="")

        with pytest.raises(ToolError):
            await server_mod.get_alerts(since="")

        with pytest.raises(ToolError):
            await server_mod.get_deleted(since="")

    @pytest.mark.anyio
    async def test_semantic_search_empty_since_returns_error(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.semantic_search(query="test", since="")
        body = _parse_tool_error(exc_info)
        assert body["error"]["param"] == "since"

    @pytest.mark.anyio
    async def test_semantic_search_empty_until_returns_error(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.semantic_search(query="test", until="")
        body = _parse_tool_error(exc_info)
        assert body["error"]["param"] == "until"


# ---------------------------------------------------------------------------
# Read / action tracking tools
# ---------------------------------------------------------------------------


class TestReadActionTracking:
    @pytest.mark.anyio
    async def test_acted_on(self) -> None:
        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        s = _store()
        entry = s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=["project"],
                created=now_utc(),
                expires=None,
                data={"description": "actionable note"},
            ),
        )
        result = json.loads(
            await server_mod.acted_on(
                entry_id=entry.id,
                action="created issue #42",
                platform="claude-code",
                detail="https://github.com/example/42",
            )
        )
        assert result["status"] == "ok"
        assert "id" in result
        assert result["entry_id"] == entry.id
        assert result["action"] == "created issue #42"
        assert "timestamp" in result
        # Dropped echoes — no longer in the response shape
        assert "platform" not in result
        assert "detail" not in result
        assert "tags" not in result
        # Verify the action was still recorded with all metadata via get_actions
        actions = json.loads(await server_mod.get_actions(entry_id=entry.id))["entries"]
        assert len(actions) == 1
        assert actions[0]["platform"] == "claude-code"
        assert actions[0]["detail"] == "https://github.com/example/42"
        assert actions[0]["tags"] == ["project"]

    @pytest.mark.anyio
    async def test_acted_on_invalid_entry(self) -> None:
        result = json.loads(await server_mod.acted_on(entry_id="nonexistent-id", action="test"))
        assert result["status"] == "error"
        assert "not found" in result["message"].lower()

    @pytest.mark.anyio
    async def test_get_reads_after_get_knowledge(self) -> None:
        """get_knowledge auto-logs reads, get_reads retrieves them."""
        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        s = _store()
        s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=[],
                created=now_utc(),
                expires=None,
                data={"description": "will be read"},
            ),
        )
        # This should auto-log reads
        await server_mod.get_knowledge()
        reads = json.loads(await server_mod.get_reads())["entries"]
        assert len(reads) >= 1
        assert reads[0]["tool_used"] == "get_knowledge"

    @pytest.mark.anyio
    async def test_get_actions(self) -> None:
        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        s = _store()
        entry = s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=["demo"],
                created=now_utc(),
                expires=None,
                data={"description": "test"},
            ),
        )
        await server_mod.acted_on(entry_id=entry.id, action="test action")
        actions = json.loads(await server_mod.get_actions(entry_id=entry.id))["entries"]
        assert len(actions) == 1
        assert actions[0]["action"] == "test action"

    @pytest.mark.anyio
    async def test_get_unread(self) -> None:
        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        s = _store()
        s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=[],
                created=now_utc(),
                expires=None,
                data={"description": "never read"},
            ),
        )
        read_entry = s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=[],
                created=now_utc(),
                expires=None,
                data={"description": "will be read"},
            ),
        )
        s.log_read(TEST_OWNER, [read_entry.id], tool_used="test")
        unread = json.loads(await server_mod.get_unread())["entries"]
        assert len(unread) == 1
        assert unread[0]["description"] == "never read"

    @pytest.mark.anyio
    async def test_get_unread_with_limit(self) -> None:
        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        s = _store()
        for i in range(5):
            s.add(
                TEST_OWNER,
                Entry(
                    id=make_id(),
                    type=EntryType.NOTE,
                    source="test",
                    tags=[],
                    created=now_utc(),
                    expires=None,
                    data={"description": f"unread-{i}"},
                ),
            )
        all_unread = json.loads(await server_mod.get_unread())["entries"]
        assert len(all_unread) == 5
        limited = json.loads(await server_mod.get_unread(limit=2))["entries"]
        assert len(limited) == 2

    @pytest.mark.anyio
    async def test_get_activity(self) -> None:
        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        s = _store()
        entry = s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=[],
                created=now_utc(),
                expires=None,
                data={"description": "test"},
            ),
        )
        s.log_read(TEST_OWNER, [entry.id], tool_used="test")
        await server_mod.acted_on(entry_id=entry.id, action="used")
        activity = json.loads(await server_mod.get_activity())["entries"]
        assert len(activity) >= 2
        types = {a["event_type"] for a in activity}
        assert "read" in types
        assert "action" in types

    @pytest.mark.anyio
    async def test_get_reads_with_since_and_platform(self) -> None:
        """Exercise the since and platform filter branches in get_reads."""
        s = _store()
        entry = s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=[],
                created=now_utc(),
                expires=None,
                data={"description": "read filter test"},
            ),
        )
        s.log_read(TEST_OWNER, [entry.id], tool_used="test", platform="claude-code")
        reads = json.loads(
            await server_mod.get_reads(since="2020-01-01T00:00:00Z", platform="claude-code")
        )["entries"]
        assert len(reads) >= 1
        assert reads[0]["platform"] == "claude-code"

    @pytest.mark.anyio
    async def test_get_actions_with_since(self) -> None:
        """Exercise the since filter branch in get_actions."""
        s = _store()
        entry = s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=[],
                created=now_utc(),
                expires=None,
                data={"description": "action filter test"},
            ),
        )
        await server_mod.acted_on(entry_id=entry.id, action="filtered action")
        actions = json.loads(await server_mod.get_actions(since="2020-01-01T00:00:00Z"))["entries"]
        assert len(actions) >= 1

    @pytest.mark.anyio
    async def test_get_unread_with_since(self) -> None:
        """Exercise the since filter branch in get_unread."""
        s = _store()
        s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=[],
                created=now_utc(),
                expires=None,
                data={"description": "unread since test"},
            ),
        )
        result = json.loads(await server_mod.get_unread(since="2020-01-01T00:00:00Z"))
        assert isinstance(result["entries"], list)

    @pytest.mark.anyio
    async def test_get_activity_with_since_and_platform(self) -> None:
        """Exercise the since and platform filter branches in get_activity."""
        s = _store()
        entry = s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=[],
                created=now_utc(),
                expires=None,
                data={"description": "activity filter test"},
            ),
        )
        s.log_read(TEST_OWNER, [entry.id], tool_used="test", platform="claude-code")
        await server_mod.acted_on(entry_id=entry.id, action="filtered", platform="claude-code")
        activity = json.loads(
            await server_mod.get_activity(since="2020-01-01T00:00:00Z", platform="claude-code")
        )["entries"]
        assert len(activity) >= 1

    @pytest.mark.anyio
    async def test_query_entries_default_where(self) -> None:
        """Exercise _query_entries with no where clause (default WHERE)."""
        s = _store()
        assert isinstance(s, PostgresStore)
        s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=[],
                created=now_utc(),
                expires=None,
                data={"description": "default where test"},
            ),
        )
        # Call with no where — exercises the DEFAULT_WHERE branch
        results = s._query_entries(TEST_OWNER)
        assert len(results) >= 1

    @pytest.mark.anyio
    async def test_list_mode_includes_read_counts(self) -> None:
        """List mode enriches entries with read_count and last_read."""
        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        s = _store()
        entry = s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=[],
                created=now_utc(),
                expires=None,
                data={"description": "popular entry"},
            ),
        )
        s.log_read(TEST_OWNER, [entry.id], tool_used="test", platform="dev")
        s.log_read(TEST_OWNER, [entry.id], tool_used="test", platform="qa")
        # A list-mode call isn't a read itself (#425), so the count stays at 2
        listing = json.loads(await server_mod.get_knowledge(mode="list"))["entries"]
        assert len(listing) >= 1
        item = next(i for i in listing if i["description"] == "popular entry")
        assert item["read_count"] == 2
        assert item["last_read"] is not None


class TestLogReadsSilencesErrors:
    @pytest.mark.anyio
    async def test_log_reads_failure_does_not_break_tool(self, monkeypatch) -> None:
        """_log_reads swallows exceptions so read-logging never breaks a tool response."""
        from unittest.mock import patch

        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        s = _store()
        now = now_utc()
        s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=["silence-test"],
                created=now,
                expires=None,
                data={"description": "should still be returned"},
            ),
        )

        with patch.object(s, "log_read", side_effect=RuntimeError("pool exploded")):
            result = json.loads(await server_mod.get_knowledge(tags=["silence-test"]))["entries"]

        # Tool must succeed despite log_read blowing up
        assert len(result) >= 1
        assert result[0]["data"]["description"] == "should still be returned"


class TestListModeDoesNotLogReads:
    """mode='list' returns metadata only, so it isn't a read (#425).

    Each tool with a list mode leaves read_count and the reads table alone in
    list mode, and still logs one read per returned entry in full mode.
    """

    @staticmethod
    def _read_count(entry_id: str) -> int:
        counts = _store().get_read_counts(TEST_OWNER, [entry_id])
        return int(counts.get(entry_id, {}).get("read_count", 0))

    @staticmethod
    def _add_note(description: str, **data: Any) -> Entry:
        return _store().add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="list-reads",
                tags=["list-reads"],
                created=now_utc(),
                expires=None,
                data={"description": description, **data},
            ),
        )

    async def _check(self, entry_id: str, call: Any) -> None:
        await call("list")
        assert self._read_count(entry_id) == 0
        assert json.loads(await server_mod.get_reads(entry_id=entry_id))["entries"] == []
        await call(None)
        assert self._read_count(entry_id) == 1

    @pytest.mark.anyio
    async def test_get_knowledge(self) -> None:
        entry = self._add_note("knowledge entry")

        async def call(mode: str | None) -> None:
            await server_mod.get_knowledge(tags=["list-reads"], mode=mode)

        await self._check(entry.id, call)

    @pytest.mark.anyio
    async def test_get_alerts(self) -> None:
        alert = _store().upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "a-reads",
            {"alert_id": "a-reads", "level": "warning", "message": "CPU high", "resolved": False},
        )

        async def call(mode: str | None) -> None:
            await server_mod.get_alerts(source="nas", mode=mode)

        await self._check(alert.id, call)

    @pytest.mark.anyio
    @pytest.mark.parametrize("tool", ["search", "semantic_search"])
    async def test_search(self, tool: str) -> None:
        saved = json.loads(
            await server_mod.remember(
                source="list-reads",
                tags=["list-reads"],
                description="The hallway sensors need new batteries",
            )
        )
        fn = getattr(server_mod, tool)

        async def call(mode: str | None) -> None:
            page = json.loads(await fn(query="sensor battery", mode=mode))
            assert [e["id"] for e in page["entries"]] == [saved["id"]]

        await self._check(saved["id"], call)

    @pytest.mark.anyio
    async def test_get_related(self) -> None:
        target = self._add_note("target entry")
        referrer = self._add_note("links to target", related_ids=[target.id])

        async def call(mode: str | None) -> None:
            await server_mod.get_related(entry_id=referrer.id, mode=mode)

        await self._check(target.id, call)

    @pytest.mark.anyio
    async def test_list_mode_still_reports_earlier_reads(self) -> None:
        """A list call shows the reads of earlier full calls, unchanged."""
        entry = self._add_note("read once")
        await server_mod.get_knowledge(tags=["list-reads"])
        for _ in range(2):
            listing = json.loads(await server_mod.get_knowledge(tags=["list-reads"], mode="list"))
            item = listing["entries"][0]
            assert item["read_count"] == 1
            assert item["last_read"] is not None
        assert self._read_count(entry.id) == 1


# ---------------------------------------------------------------------------
# Intention tools
# ---------------------------------------------------------------------------


class TestIntentionTools:
    @pytest.mark.anyio
    async def test_remind_creates_intention(self) -> None:
        result = json.loads(
            await server_mod.remind(
                goal="Pick up milk",
                source="personal",
                tags=["errands"],
                deliver_at="2026-03-24T18:00:00Z",
                constraints="organic, oat-preferred",
            )
        )
        assert result["status"] == "ok"
        assert result["state"] == "pending"
        # Verify it's in the store
        intentions = json.loads(await server_mod.get_intentions(state="pending"))["entries"]
        assert len(intentions) >= 1
        assert any(i["data"]["goal"] == "Pick up milk" for i in intentions)

    @pytest.mark.anyio
    async def test_get_intentions_filter_state(self) -> None:
        await server_mod.remind(goal="pending one", source="test", tags=["qa"])
        result = json.loads(await server_mod.remind(goal="will fire", source="test", tags=["qa"]))
        await server_mod.update_intention(entry_id=result["id"], state="fired")
        pending = json.loads(await server_mod.get_intentions(state="pending"))["entries"]
        fired = json.loads(await server_mod.get_intentions(state="fired"))["entries"]
        assert len(pending) >= 1
        assert len(fired) >= 1

    @pytest.mark.anyio
    async def test_get_intentions_list_mode(self) -> None:
        await server_mod.remind(goal="list mode test", source="test", tags=["qa"])
        listing = json.loads(await server_mod.get_intentions(mode="list"))["entries"]
        assert len(listing) >= 1
        assert "data" not in listing[0]
        assert "description" in listing[0]

    @pytest.mark.anyio
    async def test_update_intention_state(self) -> None:
        result = json.loads(await server_mod.remind(goal="completable", source="test", tags=["qa"]))
        entry_id = result["id"]
        # Fire it
        fired = json.loads(await server_mod.update_intention(entry_id=entry_id, state="fired"))
        assert fired["status"] == "ok"
        assert fired["id"] == entry_id
        assert "state" not in fired
        assert "reason" not in fired
        # Verify the state was actually applied via get_intentions
        fired_list = json.loads(await server_mod.get_intentions(state="fired"))["entries"]
        assert any(i["id"] == entry_id for i in fired_list)
        # Complete it
        completed = json.loads(
            await server_mod.update_intention(
                entry_id=entry_id, state="completed", reason="done at Mariano's"
            )
        )
        assert completed["status"] == "ok"
        assert completed["id"] == entry_id
        assert "state" not in completed
        assert "reason" not in completed
        # Verify the completed state via get_intentions
        completed_list = json.loads(await server_mod.get_intentions(state="completed"))["entries"]
        assert any(i["id"] == entry_id for i in completed_list)

    @pytest.mark.anyio
    async def test_update_intention_invalid_state(self) -> None:
        result = json.loads(await server_mod.remind(goal="test", source="test", tags=[]))
        with pytest.raises(ToolError) as exc_info:
            await server_mod.update_intention(entry_id=result["id"], state="invalid")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert body["error"]["param"] == "state"

    @pytest.mark.anyio
    async def test_update_intention_not_found(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.update_intention(entry_id="nonexistent", state="fired")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "not_found"

    @pytest.mark.anyio
    async def test_one_intention_in_full(self) -> None:
        """What the briefing says to call for a goal that it shortened."""
        goal = "All the details. " * 50
        for text in (goal, "Another one"):
            await server_mod.remind(
                goal=text,
                source="s",
                tags=["t"],
                learned_from="test",
                deliver_at="2026-01-01T00:00Z",
            )
        fired = json.loads(await server_mod.get_briefing())["fired_intentions"]
        short = next(one for one in fired if "goal_cut" in one)
        found = json.loads(await server_mod.get_intentions(entry_id=short["id"]))["entries"]
        assert [one["data"]["goal"] for one in found] == [goal]
        for other in ({"entry_id": "no-such-id"}, {"entry_id": ""}):
            assert json.loads(await server_mod.get_intentions(**other))["entries"] == []
        found = await server_mod.get_intentions(entry_id=short["id"], state="completed")
        assert json.loads(found)["entries"] == []

    @pytest.mark.anyio
    async def test_briefing_surfaces_fired_intentions(self) -> None:
        from datetime import timedelta

        s = _store()
        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        past = now_utc() - timedelta(hours=1)
        s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.INTENTION,
                source="personal",
                tags=["errands"],
                created=now_utc(),
                expires=None,
                data={
                    "goal": "Pick up milk",
                    "state": "pending",
                    "deliver_at": past.isoformat(),
                },
            ),
        )
        briefing = json.loads(await server_mod.get_briefing())
        assert briefing["attention_needed"] is True
        assert len(briefing.get("fired_intentions", [])) == 1
        assert briefing["fired_intentions"][0]["goal"] == "Pick up milk"
        assert briefing["evaluation"]["intentions_fired"] == 1


# ---------------------------------------------------------------------------
# created_after / created_before filters
# ---------------------------------------------------------------------------


class TestCreatedFilters:
    @pytest.mark.anyio
    async def test_created_after_filter(self) -> None:
        from datetime import timedelta

        from mcp_awareness.schema import now_utc

        s = _store()
        early = now_utc() - timedelta(hours=2)
        late = now_utc()
        from mcp_awareness.schema import Entry, EntryType, make_id

        s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=["x"],
                created=early,
                updated=late,
                expires=None,
                data={"description": "old"},
            ),
        )
        s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=["x"],
                created=late,
                expires=None,
                data={"description": "new"},
            ),
        )
        cutoff = (now_utc() - timedelta(hours=1)).isoformat()
        result = json.loads(await server_mod.get_knowledge(created_after=cutoff))["entries"]
        assert len(result) == 1
        assert result[0]["data"]["description"] == "new"

    @pytest.mark.anyio
    async def test_created_before_filter(self) -> None:
        from datetime import timedelta

        from mcp_awareness.schema import now_utc

        s = _store()
        early = now_utc() - timedelta(hours=2)
        late = now_utc()
        from mcp_awareness.schema import Entry, EntryType, make_id

        s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=["x"],
                created=early,
                expires=None,
                data={"description": "old"},
            ),
        )
        s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=["x"],
                created=late,
                expires=None,
                data={"description": "new"},
            ),
        )
        cutoff = (now_utc() - timedelta(hours=1)).isoformat()
        result = json.loads(await server_mod.get_knowledge(created_before=cutoff))["entries"]
        assert len(result) == 1
        assert result[0]["data"]["description"] == "old"


# ---------------------------------------------------------------------------
# Semantic search tool tests
# ---------------------------------------------------------------------------


class TestParseMinSimilarity:
    """AWARENESS_SEARCH_MIN_SIMILARITY parsing."""

    def test_valid(self) -> None:
        assert parse_min_similarity("") == {}
        assert parse_min_similarity("granite-embedding:278m=0.45, hf.co/a/b:q4 = 0.6,") == {
            "granite-embedding:278m": 0.45,
            "hf.co/a/b:q4": 0.6,
        }

    @pytest.mark.parametrize("raw", ["0.45", "=0.45", "m=", "m=high", "m=1.5", "m=-1", "m=nan"])
    def test_bad_entry_stops_startup(self, raw) -> None:
        with pytest.raises(ValueError, match="AWARENESS_SEARCH_MIN_SIMILARITY"):
            parse_min_similarity(raw)


def test_min_similarity_is_read_from_the_environment() -> None:
    """The documented variable name fills SEARCH_MIN_SIMILARITY at startup."""
    import os
    import subprocess
    import sys

    # A separate process: reloading server here would leave it with no tools.
    code = "from mcp_awareness import server; print(server.SEARCH_MIN_SIMILARITY)"
    out = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "AWARENESS_SEARCH_MIN_SIMILARITY": "m=0.5"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == "{'m': 0.5}"


class TestSemanticSearchTool:
    """Tests for the semantic_search tool.

    Uses monkeypatch to inject a mock embedding provider.
    """

    @staticmethod
    def _vec(dim: int, axis: int) -> list[float]:
        v = [0.0] * dim
        v[axis] = 1.0
        return v

    @staticmethod
    def _broken_provider(kind: str) -> Any:
        """An embedding provider that can't embed the query, in each way that can happen."""
        from mcp_awareness.embeddings import NullEmbedding

        class Broken:
            model_name = "mock"
            dimensions = 768

            def embed(self, texts: list[str]) -> list[list[float]]:
                if kind == "raises":
                    raise ConnectionError("http://ollama.internal:11434 refused")
                good = [1.0] + [0.0] * 767
                bad: dict[str, list[list[float]]] = {
                    "empty": [],
                    "short": [[1.0, 0.0, 0.0]],
                    "nan": [[float("nan")] * 768],
                    "zero": [[0.0] * 768],
                    **{k: [[float(k)] + [0.0] * 767] for k in ("1e300", "1e25", "1e-30", "1e-50")},
                }
                return bad.get(kind, [good])

            def is_available(self) -> bool:
                return kind != "down"

        return NullEmbedding() if kind == "none" else Broken()

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "kind",
        [
            "none",
            "down",
            "empty",
            "raises",
            "short",
            "nan",
            "zero",
            "1e300",
            "1e25",
            "1e-30",
            "1e-50",
        ],
    )
    async def test_search_without_embeddings_matches_words(self, monkeypatch, caplog, kind) -> None:
        """Without a query embedding, search returns word matches only, and says so (#440)."""
        monkeypatch.setattr(server_mod, "_embedding_provider", self._mock_provider())
        self._add_scored([0.9])
        await server_mod.remember(
            source="words", tags=["words"], description="The hallway sensors need new batteries"
        )
        monkeypatch.setattr(server_mod, "_embedding_provider", self._broken_provider(kind))
        # Nothing has a score, so the server's own cutoff mustn't drop the word matches.
        monkeypatch.setattr(server_mod, "SEARCH_MIN_SIMILARITY", {"mock": 0.5, "": 0.5})
        caplog.clear()
        page = json.loads(await server_mod.search(query="sensor battery"))
        assert "relevance" not in page
        assert [e["source"] for e in page["entries"]] == ["words"]
        assert "cosine_similarity" not in page["entries"][0]
        configured = kind != "none"
        assert page["degraded"]["reason"] == (
            "embeddings_unavailable" if configured else "embeddings_not_configured"
        )
        assert "ollama.internal" not in json.dumps(page)
        # An operator can see an outage in the log; a server without a provider isn't one.
        assert ("searching by words only" in caplog.text) is configured
        assert ("AWARENESS_EMBEDDING_DIMENSIONS is" in caplog.text) is (kind == "short")

    @pytest.mark.anyio
    async def test_search_without_embeddings_and_a_cutoff(self, monkeypatch) -> None:
        """With nothing scored, a cutoff the caller passes doesn't apply: word matches stay."""
        await server_mod.remember(
            source="words", tags=["words"], description="The hallway sensors need new batteries"
        )
        monkeypatch.setattr(server_mod, "_embedding_provider", self._broken_provider("down"))
        page = json.loads(await server_mod.search(query="sensor battery", min_similarity=0.5))
        assert [e["source"] for e in page["entries"]] == ["words"]
        assert "below_cutoff" not in page["entries"][0]
        assert "relevance" not in page
        assert page["degraded"]["reason"] == "embeddings_unavailable"

    @pytest.mark.anyio
    @pytest.mark.parametrize("words_only", [False, True])
    async def test_expired_entries_are_left_out(self, monkeypatch, words_only) -> None:
        """Unless they're asked for (#586)."""
        provider = self._broken_provider("none") if words_only else self._mock_provider()
        monkeypatch.setattr(server_mod, "_embedding_provider", provider)
        store = _store()
        now = datetime.now(UTC)
        hours = {"over": -1, "running": 1, "permanent": None}
        for source, left in hours.items():
            entry = Entry(
                id=make_id(),
                type=EntryType.CONTEXT,
                source=source,
                tags=["battery"],
                created=now - timedelta(days=2),
                expires=None if left is None else now + timedelta(hours=left),
                data={"description": "The hallway sensors need new batteries"},
            )
            store.add(TEST_OWNER, entry)
            store.upsert_embedding(TEST_OWNER, entry.id, "mock", 768, "h", self._vec(768, 0))

        async def sources(tool: Any, **arguments: Any) -> set[str]:
            entries = json.loads(await tool(**arguments))["entries"]
            return {e["source"] for e in entries}

        current = {"running", "permanent"}
        for tool, wanted in (
            (server_mod.get_knowledge, {"tags": ["battery"]}),
            (server_mod.get_knowledge, {"tags": ["battery"], "hint": "new batteries"}),
            (server_mod.search, {"query": "new batteries"}),
            (server_mod.semantic_search, {"query": "new batteries"}),
        ):
            for mode in (None, "list"):
                assert await sources(tool, mode=mode, **wanted) == current
                assert await sources(tool, mode=mode, include_expired=True, **wanted) == set(hours)
        listed = json.loads(
            await server_mod.get_knowledge(tags=["battery"], mode="list", include_expired=True)
        )
        for e in listed["entries"]:
            assert ("expires" in e) is (e["source"] != "permanent")
        # A page isn't cut short by what was left out of it.
        page = json.loads(await server_mod.get_knowledge(tags=["battery"], limit=2))
        assert len(page["entries"]) == 2 and page["has_more"] is False

    def _add_expired(self, **embedding: list[float]) -> str:
        past = datetime.now(UTC) - timedelta(hours=1)
        entry = Entry(
            id=make_id(),
            type=EntryType.CONTEXT,
            source="over",
            tags=["battery"],
            created=past,
            expires=past,
            data={"description": "Batteries"},
        )
        _store().add(TEST_OWNER, entry)
        vector = embedding.get("vector", self._vec(768, 0))
        _store().upsert_embedding(TEST_OWNER, entry.id, "mock", 768, "h", vector)
        return entry.id

    @pytest.mark.anyio
    async def test_a_reply_says_if_only_expired_entries_match(self, monkeypatch) -> None:
        monkeypatch.setattr(server_mod, "_embedding_provider", self._mock_provider())

        async def left_out(tool: Any, **arguments: Any) -> bool:
            return json.loads(await tool(**arguments)).get("expired_left_out", False)

        get, search = server_mod.get_knowledge, server_mod.search
        assert not await left_out(get, tags=["battery"])
        assert not await left_out(search, query="zzz")
        self._add_expired()
        assert await left_out(get, tags=["battery"])
        assert await left_out(get, tags=["battery"], mode="list")
        assert not await left_out(get, tags=["battery"], offset=5)
        assert not await left_out(get, tags=["other"])
        assert not await left_out(get, tags=["battery"], include_expired=True)
        assert await left_out(search, query="zzz")
        assert await left_out(search, query="zzz", min_similarity=0.5)
        assert not await left_out(search, query="zzz", include_expired=True)
        # A current entry below the cutoff isn't a match; one above it is.
        self._add_scored([0.2])
        assert await left_out(search, query="zzz", min_similarity=0.5)
        assert not await left_out(search, query="zzz")
        self._add_scored([0.9])
        assert not await left_out(search, query="zzz", min_similarity=0.5)

    @pytest.mark.anyio
    async def test_an_expired_entry_below_the_cutoff_isnt_mentioned(self, monkeypatch) -> None:
        monkeypatch.setattr(server_mod, "_embedding_provider", self._mock_provider())
        self._add_expired(vector=self._vec(768, 1))
        reply = json.loads(await server_mod.search(query="zzz", min_similarity=0.5))
        assert reply["relevance"]["none_reached"] and "expired_left_out" not in reply

    @pytest.mark.anyio
    async def test_expired_entries_elsewhere(self) -> None:
        """Updating one says that it's over, and a catchup marks it."""
        from mcp_awareness.prompts import catchup

        over = self._add_expired()
        reply = json.loads(await server_mod.update_entry(over, description="New batteries"))
        assert reply["status"] == "ok" and reply["expired"]
        await server_mod.add_context(source="s", tags=["t"], description="Still on")
        running = json.loads(await server_mod.get_knowledge(source="s"))["entries"][0]["id"]
        assert "expired" not in json.loads(await server_mod.update_entry(running, tags=["u"]))
        text = await catchup()
        assert "New batteries [updated] [expired]" in text and "Still on [updated]\n" in text + "\n"

    @pytest.mark.anyio
    async def test_a_hint_scores_expired_entries_too(self, monkeypatch) -> None:
        monkeypatch.setattr(server_mod, "_embedding_provider", self._mock_provider())
        self._add_expired()
        page = json.loads(
            await server_mod.get_knowledge(tags=["battery"], hint="battery", include_expired=True)
        )
        assert "similarity" in page["entries"][0]

    @pytest.mark.anyio
    async def test_search_with_embeddings_is_not_degraded(self, monkeypatch) -> None:
        monkeypatch.setattr(server_mod, "_embedding_provider", self._mock_provider())
        self._add_scored([0.9])
        assert "degraded" not in json.loads(await server_mod.search(query="zzz"))

    @pytest.mark.anyio
    async def test_search_with_mock_provider(self, monkeypatch) -> None:
        """With mock embeddings, returns ranked results."""

        class MockProvider:
            model_name = "mock"
            dimensions = 768

            def embed(self, texts):
                # Always return a unit vector along axis 0
                return [self._vec(768, 0) for _ in texts]

            def is_available(self):
                return True

            @staticmethod
            def _vec(dim, axis):
                v = [0.0] * dim
                v[axis] = 1.0
                return v

        provider = MockProvider()
        monkeypatch.setattr(server_mod, "_embedding_provider", provider)

        # Create an entry and embed it
        s = _store()
        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        now = now_utc()
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["finance"],
            created=now,
            expires=None,
            data={"description": "401k retirement planning notes"},
        )
        s.add(TEST_OWNER, entry)
        s.upsert_embedding(TEST_OWNER, entry.id, "mock", 768, "h1", provider._vec(768, 0))

        result = json.loads(await server_mod.semantic_search(query="retirement"))["entries"]
        assert len(result) >= 1
        assert result[0]["id"] == entry.id
        assert "similarity" in result[0]
        # RRF score: 1/(60+rnk) per branch, summed. Exact value depends on
        # how many branches match; just verify it's positive and reasonable.
        assert result[0]["similarity"] > 0

    @staticmethod
    def _add_english_pair() -> tuple[str, str]:
        """Add a text match with no embedding, then a newer vector match; return their IDs."""
        s = _store()
        ids = []
        for description in ("The activated sensors are running", "Something about cooking"):
            entry = Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="lang-test",
                tags=["lang-test"],
                created=now_utc(),
                expires=None,
                data={"description": description},
                language="english",
            )
            s.add(TEST_OWNER, entry)
            ids.append(entry.id)
        s.upsert_embedding(
            TEST_OWNER, ids[1], "mock", 768, "h1", TestSemanticSearchTool._vec(768, 0)
        )
        return ids[0], ids[1]

    @staticmethod
    def _mock_provider() -> object:
        class MockProvider:
            model_name = "mock"
            dimensions = 768

            def embed(self, texts: list[str]) -> list[list[float]]:
                return [TestSemanticSearchTool._vec(768, 0) for _ in texts]

            def is_available(self) -> bool:
                return True

        return MockProvider()

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("language", "found"),
        [(None, True), ("en", True), ("ja", True), ("simple", False), (" Simple ", False)],
    )
    async def test_search_language(self, monkeypatch, language, found) -> None:
        """Word forms match by default and for unknown codes, but not with 'simple' (#427)."""
        monkeypatch.setattr(server_mod, "_embedding_provider", self._mock_provider())
        text_id, _ = self._add_english_pair()
        page = json.loads(await server_mod.search(query="activate sensor", language=language))
        assert (text_id in [e["id"] for e in page["entries"]]) is found

    @staticmethod
    def _relevance(below: int, none_reached: bool, cutoff: float = 0.5) -> dict[str, Any]:
        """The reply's relevance object."""
        return {"min_similarity": cutoff, "below_cutoff": below, "none_reached": none_reached}

    @staticmethod
    def _marks(page: dict[str, Any]) -> list[bool]:
        """Which results on the page are marked below the cutoff."""
        return [e.get("below_cutoff", False) for e in page["entries"]]

    def _add_scored(self, cosines: list[float]) -> list[str]:
        """Add one embedded entry per cosine to the mock query vector; return their IDs."""
        s = _store()
        ids = []
        for cosine in cosines:
            entry = Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="gate-test",
                tags=["gate-test"],
                created=now_utc(),
                expires=None,
                data={"description": f"cosine {cosine}"},
            )
            s.add(TEST_OWNER, entry)
            vec = [0.0] * 768
            vec[0], vec[1] = cosine, (1 - cosine**2) ** 0.5
            s.upsert_embedding(TEST_OWNER, entry.id, "mock", 768, "h", vec)
            ids.append(entry.id)
        return ids

    @pytest.mark.anyio
    @pytest.mark.parametrize("mode", [None, "list"])
    async def test_search_without_cutoff(self, monkeypatch, mode) -> None:
        """With no cutoff set, nothing is marked and no relevance object is shown."""
        monkeypatch.setattr(server_mod, "_embedding_provider", self._mock_provider())
        monkeypatch.setattr(server_mod, "SEARCH_MIN_SIMILARITY", {"other": 0.9})
        self._add_scored([0.8, 0.2])
        page = json.loads(await server_mod.search(query="zzz", mode=mode))
        assert [e["cosine_similarity"] for e in page["entries"]] == [0.8, 0.2]
        assert [e["similarity"] for e in page["entries"]] == [0.0164, 0.0161]
        assert self._marks(page) == [False, False]
        assert "relevance" not in page

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("count", "limit", "min_similarity"),
        [(60, 50, 0), (60, 50, 0.1), (120, 100, 0), (50, 50, 0)],
    )
    async def test_search_returns_more_than_50(
        self, monkeypatch, count, limit, min_similarity
    ) -> None:
        """search fills a page past 50 meaning-only matches, and has_more is right (#428)."""
        monkeypatch.setattr(server_mod, "_embedding_provider", self._mock_provider())
        self._add_scored([0.5] * count)
        page = json.loads(
            await server_mod.search(
                query="zzz", limit=limit, min_similarity=min_similarity, mode="list"
            )
        )
        assert len(page["entries"]) == limit
        assert page["has_more"] is (count > limit)

    @pytest.mark.anyio
    @pytest.mark.parametrize("mode", [None, "list"])
    async def test_search_cutoff_marks_weak_results(self, monkeypatch, mode) -> None:
        """min_similarity compares with cosine_similarity and marks, never drops."""
        monkeypatch.setattr(server_mod, "_embedding_provider", self._mock_provider())
        ids = self._add_scored([0.8, 0.4, 0.2])
        page = json.loads(await server_mod.search(query="zzz", min_similarity=0.5, mode=mode))
        assert [e["id"] for e in page["entries"]] == ids
        assert self._marks(page) == [False, True, True]
        assert page["relevance"] == self._relevance(2, False)
        assert page["has_more"] is False

    @pytest.mark.anyio
    async def test_search_cutoff_none_reached(self, monkeypatch) -> None:
        """When no result reaches the cutoff they still come back, and the reply says so."""
        monkeypatch.setattr(server_mod, "_embedding_provider", self._mock_provider())
        self._add_scored([0.4, 0.3])
        page = json.loads(await server_mod.search(query="zzz", min_similarity=0.5))
        assert len(page["entries"]) == 2
        assert page["relevance"] == self._relevance(2, True)
        absent = json.loads(
            await server_mod.search(query="zzz", min_similarity=0.5, source="nowhere")
        )
        assert absent["entries"] == []
        assert absent["relevance"] == self._relevance(0, True)

    @pytest.mark.anyio
    async def test_search_cutoff_counts_this_page(self, monkeypatch) -> None:
        """below_cutoff counts the results on the page, not the extra row has_more reads."""
        monkeypatch.setattr(server_mod, "_embedding_provider", self._mock_provider())
        self._add_scored([0.8, 0.2])
        page = json.loads(await server_mod.search(query="zzz", min_similarity=0.5, limit=1))
        assert page["has_more"] is True
        assert page["relevance"] == self._relevance(0, False)

    def _add_words(self, description: str, cosine: float | None) -> str:
        """Add an entry with this text and, unless None, this cosine to the query."""
        s = _store()
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="gate-test",
            tags=["gate-test"],
            created=now_utc(),
            expires=None,
            data={"description": description},
        )
        s.add(TEST_OWNER, entry)
        if cosine is not None:
            vec = [0.0] * 768
            vec[0], vec[1] = cosine, (1 - cosine**2) ** 0.5
            s.upsert_embedding(TEST_OWNER, entry.id, "mock", 768, "h", vec)
        return entry.id

    @pytest.mark.anyio
    async def test_search_cutoff_leaves_word_matches_unmarked(self, monkeypatch) -> None:
        """A result with every word of the query isn't marked, however low its cosine."""
        monkeypatch.setattr(server_mod, "_embedding_provider", self._mock_provider())
        word = self._add_words("basement sensor battery", 0.1)
        other = self._add_words("quarterly tax payment", 0.2)
        page = json.loads(
            await server_mod.search(query="sensor battery", min_similarity=0.5, mode="list")
        )
        marks = {e["id"]: e.get("below_cutoff", False) for e in page["entries"]}
        assert marks == {word: False, other: True}
        assert page["relevance"] == self._relevance(1, False)

    @pytest.mark.anyio
    async def test_search_cutoff_word_match_past_the_word_limit(self, monkeypatch) -> None:
        """An entry with every query word that the word search's limit left out isn't marked."""
        monkeypatch.setattr(server_mod, "_embedding_provider", self._mock_provider())
        for i in range(80):
            self._add_words(f"sensor battery note {i}", 0.1 + i * 0.005)
        page = json.loads(
            await server_mod.search(
                query="sensor battery", min_similarity=0.9, limit=60, mode="list"
            )
        )
        assert len(page["entries"]) == 60
        assert self._marks(page) == [False] * 60
        assert page["relevance"] == self._relevance(0, False, 0.9)

    @pytest.mark.anyio
    async def test_search_cutoff_word_match_past_the_page(self, monkeypatch) -> None:
        """A word match ranked past the page keeps none_reached false."""
        monkeypatch.setattr(server_mod, "_embedding_provider", self._mock_provider())
        self._add_scored([0.4, 0.3, 0.2])
        self._add_words("sensor", None)
        page = json.loads(
            await server_mod.search(query="sensor", min_similarity=0.5, limit=1, mode="list")
        )
        assert page["has_more"] is True
        assert page["relevance"]["none_reached"] is False

    @pytest.mark.anyio
    async def test_search_cutoff_cosine_past_the_page(self, monkeypatch) -> None:
        """A result above the cutoff ranked past the page keeps none_reached false."""
        monkeypatch.setattr(server_mod, "_embedding_provider", self._mock_provider())
        self._add_scored([0.9, 0.2])
        page = json.loads(
            await server_mod.search(query="zzz", min_similarity=0.95, limit=1, mode="list")
        )
        assert self._marks(page) == [True]
        assert page["relevance"]["none_reached"] is True
        page = json.loads(
            await server_mod.search(query="zzz", min_similarity=0.5, limit=1, mode="list")
        )
        assert page["relevance"] == self._relevance(0, False)

    @pytest.mark.anyio
    @pytest.mark.parametrize("cosine", [0.45, 0.49996, 0.7, 0.95])
    async def test_search_cutoff_at_a_shown_score(self, monkeypatch, cosine) -> None:
        """A score a result was shown with, passed back as the cutoff, doesn't mark it."""
        monkeypatch.setattr(server_mod, "_embedding_provider", self._mock_provider())
        self._add_scored([cosine])
        shown = json.loads(await server_mod.search(query="zzz"))["entries"][0]["cosine_similarity"]
        assert shown == round(cosine, 4)
        at = json.loads(await server_mod.search(query="zzz", min_similarity=shown))
        assert self._marks(at) == [False]
        above = json.loads(await server_mod.search(query="zzz", min_similarity=shown + 0.0001))
        assert self._marks(above) == [True]

    @pytest.mark.anyio
    async def test_search_cutoff_word_match_without_a_score(self, monkeypatch) -> None:
        """An entry without an embedding is found only by its words, so it isn't marked."""
        monkeypatch.setattr(server_mod, "_embedding_provider", self._mock_provider())
        self._add_words("zzz", None)
        page = json.loads(await server_mod.search(query="zzz", min_similarity=0.5))
        assert self._marks(page) == [False]
        assert "cosine_similarity" not in page["entries"][0]
        assert page["relevance"] == self._relevance(0, False)

    @pytest.mark.anyio
    async def test_search_uses_the_server_cutoff(self, monkeypatch) -> None:
        """Without min_similarity, the current model's configured cutoff applies."""
        monkeypatch.setattr(server_mod, "_embedding_provider", self._mock_provider())
        self._add_scored([0.8, 0.4])
        monkeypatch.setattr(server_mod, "SEARCH_MIN_SIMILARITY", {"mock": 0.5, "other": 0.9})
        for search in (server_mod.search, server_mod.semantic_search):
            page = json.loads(await search(query="zzz"))
            assert [e["cosine_similarity"] for e in page["entries"]] == [0.8, 0.4]
            assert self._marks(page) == [False, True]
            assert page["relevance"] == self._relevance(1, False)
        page = json.loads(await server_mod.search(query="zzz", min_similarity=0.3))
        assert self._marks(page) == [False, False]
        assert page["relevance"] == self._relevance(0, False, cutoff=0.3)

    @pytest.mark.anyio
    async def test_search_zero_turns_the_cutoff_off(self, monkeypatch) -> None:
        """min_similarity=0 turns the server's cutoff off: nothing is marked.

        Checked through the deprecated semantic_search alias too, which must
        pass min_similarity on to search (#451)."""
        monkeypatch.setattr(server_mod, "_embedding_provider", self._mock_provider())
        monkeypatch.setattr(server_mod, "SEARCH_MIN_SIMILARITY", {"mock": 0.9})
        scored = self._add_scored([0.2])
        unscored = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="gate-test",
            tags=["gate-test"],
            created=now_utc(),
            expires=None,
            data={"description": "zzz"},
        )
        _store().add(TEST_OWNER, unscored)
        for search in (server_mod.search, server_mod.semantic_search):
            page = json.loads(await search(query="zzz", min_similarity=0))
            assert {e["id"] for e in page["entries"]} == {*scored, unscored.id}
            assert self._marks(page) == [False, False]
            assert "relevance" not in page

    @pytest.mark.anyio
    @pytest.mark.parametrize("value", [-0.1, 1.5, float("nan")])
    async def test_search_cutoff_rejects_bad_values(self, monkeypatch, value) -> None:
        """min_similarity outside 0 to 1 is a structured error."""
        monkeypatch.setattr(server_mod, "_embedding_provider", self._mock_provider())
        with pytest.raises(ToolError) as exc_info:
            await server_mod.search(query="zzz", min_similarity=value)
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert body["error"]["param"] == "min_similarity"

    @pytest.mark.anyio
    @pytest.mark.parametrize("value", [0.5, "0.5", 1])
    async def test_search_cutoff_accepts_values_over_mcp(self, monkeypatch, value) -> None:
        """Numbers and numeric strings pass the tool's input validation."""
        monkeypatch.setattr(server_mod, "_embedding_provider", self._mock_provider())
        # Not server_mod.mcp.call_tool: tests that reload the server leave it with no tools.
        tool = Tool.from_function(server_mod.search)
        result = await tool.run({"query": "x", "min_similarity": value}, Context())
        relevance = json.loads(result)["relevance"]
        assert relevance["min_similarity"] == float(value)

    @pytest.mark.anyio
    async def test_hint_matches_word_forms(self, monkeypatch) -> None:
        """get_knowledge's hint scores an entry that only full-text search can match (#427)."""
        monkeypatch.setattr(server_mod, "_embedding_provider", self._mock_provider())
        text_id, _ = self._add_english_pair()
        page = json.loads(
            await server_mod.get_knowledge(tags=["lang-test"], hint="activate sensor")
        )
        scores = {e["id"]: e.get("similarity") for e in page["entries"]}
        assert scores[text_id] is not None

    @pytest.mark.anyio
    async def test_deprecated_semantic_search_delegates(self, monkeypatch) -> None:
        """The deprecated semantic_search alias delegates to search with all params."""
        import inspect

        from mcp_awareness import tools as tools_mod

        # Every parameter gets a distinct non-default value, and search must
        # receive each one unchanged (#451).
        params = list(inspect.signature(server_mod.semantic_search).parameters)
        sample: dict[str, Any] = {
            "query": "q",
            "source": "src",
            "tags": ["t1", "t2"],
            "entry_type": "note",
            "since": "2026-01-01T00:00:00Z",
            "until": "2026-02-01T00:00:00Z",
            "limit": 7,
            "mode": "list",
            "language": "french",
            "min_similarity": 0.42,
            "include_expired": True,
        }
        assert sorted(sample) == sorted(params), "add new semantic_search params to this test"
        seen: dict[str, Any] = {}

        async def fake_search(**kwargs: Any) -> str:
            seen.update(kwargs)
            return "{}"

        with monkeypatch.context() as m:
            m.setattr(tools_mod, "search", fake_search)
            await server_mod.semantic_search(**sample)
        assert seen == sample

        class MockProvider:
            model_name = "mock"
            dimensions = 768

            def embed(self, texts):
                return [self._vec(768, 0) for _ in texts]

            def is_available(self):
                return True

            @staticmethod
            def _vec(dim, axis):
                v = [0.0] * dim
                v[axis] = 1.0
                return v

        provider = MockProvider()
        monkeypatch.setattr(server_mod, "_embedding_provider", provider)
        s = _store()
        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["alias"],
            created=now_utc(),
            data={"description": "deprecated alias test"},
        )
        s.add(TEST_OWNER, entry)
        s.upsert_embedding(TEST_OWNER, entry.id, "mock", 768, "h1", provider._vec(768, 0))

        # Both tools should return the same entry
        search_result = json.loads(await server_mod.search(query="deprecated alias"))
        alias_result = json.loads(await server_mod.semantic_search(query="deprecated alias"))
        assert search_result["entries"][0]["id"] == alias_result["entries"][0]["id"]

    @pytest.mark.anyio
    async def test_search_list_mode(self, monkeypatch) -> None:
        """List mode returns lightweight entries with similarity scores."""

        class MockProvider:
            model_name = "mock"
            dimensions = 768

            def embed(self, texts):
                v = [0.0] * 768
                v[0] = 1.0
                return [v for _ in texts]

            def is_available(self):
                return True

        provider = MockProvider()
        monkeypatch.setattr(server_mod, "_embedding_provider", provider)

        s = _store()
        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        now = now_utc()
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["test"],
            created=now,
            expires=None,
            data={"description": "test entry"},
        )
        s.add(TEST_OWNER, entry)
        vec = [0.0] * 768
        vec[0] = 1.0
        s.upsert_embedding(TEST_OWNER, entry.id, "mock", 768, "h1", vec)

        result = json.loads(await server_mod.semantic_search(query="test", mode="list"))["entries"]
        assert len(result) >= 1
        assert "similarity" in result[0]
        assert "description" in result[0]
        # Full mode fields should NOT be present in list mode
        assert "data" not in result[0]

    @pytest.mark.anyio
    async def test_search_with_filters(self, monkeypatch) -> None:
        """Filters narrow results in semantic search."""

        class MockProvider:
            model_name = "mock"
            dimensions = 768

            def embed(self, texts):
                v = [0.0] * 768
                v[0] = 1.0
                return [v for _ in texts]

            def is_available(self):
                return True

        provider = MockProvider()
        monkeypatch.setattr(server_mod, "_embedding_provider", provider)

        s = _store()
        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        now = now_utc()
        e1 = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="nas",
            tags=["infra"],
            created=now,
            expires=None,
            data={"description": "nas disk health"},
        )
        e2 = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="personal",
            tags=["finance"],
            created=now,
            expires=None,
            data={"description": "retirement plan"},
        )
        s.add(TEST_OWNER, e1)
        s.add(TEST_OWNER, e2)
        vec = [0.0] * 768
        vec[0] = 1.0
        s.upsert_embedding(TEST_OWNER, e1.id, "mock", 768, "h1", vec)
        s.upsert_embedding(TEST_OWNER, e2.id, "mock", 768, "h2", vec)

        # Filter by source
        result = json.loads(await server_mod.semantic_search(query="test", source="nas"))["entries"]
        assert len(result) == 1
        assert result[0]["source"] == "nas"


# ---------------------------------------------------------------------------
# _generate_embedding edge cases
# ---------------------------------------------------------------------------


class TestGenerateEmbedding:
    def test_suppression_skipped(self, monkeypatch) -> None:
        """Suppression entries are not embedded (should_embed returns False)."""
        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        class TrackingProvider:
            model_name = "mock"
            dimensions = 768
            called = False

            def embed(self, texts: list[str]) -> list[list[float]]:
                self.called = True
                return [[1.0] + [0.0] * 767 for _ in texts]

            def is_available(self) -> bool:
                return True

        provider = TrackingProvider()
        monkeypatch.setattr(server_mod, "_embedding_provider", provider)

        now = now_utc()
        suppression = Entry(
            id=make_id(),
            type=EntryType.SUPPRESSION,
            source="nas",
            tags=[],
            created=now,
            expires=None,
            data={"metric": "cpu", "suppress_level": "warning"},
        )
        server_mod._generate_embedding(suppression)
        assert provider.called is False

    @pytest.mark.anyio
    async def test_embedding_failure_silent(self, monkeypatch) -> None:
        """_generate_embedding swallows exceptions silently."""

        class ExplodingProvider:
            model_name = "mock"
            dimensions = 768

            def embed(self, texts: list[str]) -> list[list[float]]:
                raise RuntimeError("boom")

            def is_available(self) -> bool:
                return True

        monkeypatch.setattr(server_mod, "_embedding_provider", ExplodingProvider())

        # Should not raise — fire-and-forget catches the exception
        result = json.loads(
            await server_mod.remember(
                source="test",
                tags=["test"],
                description="This should not blow up",
                learned_from="test",
            )
        )
        assert result["status"] == "ok"


class _FakeProvider:
    """Embeds any text unless `up` is False or the text contains "poison"."""

    model_name = "mock"
    dimensions = 768

    def __init__(self) -> None:
        self.up = True
        self.failures = 0
        self.texts: list[str] = []

    def is_available(self) -> bool:
        return self.up

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not self.up or any("poison" in t for t in texts):
            self.failures += 1
            raise RuntimeError("boom")
        self.texts += texts
        return [[1.0] + [0.0] * 767 for _ in texts]


class TestIndexUpkeep:
    @pytest.fixture
    def provider(self, monkeypatch: pytest.MonkeyPatch) -> _FakeProvider:
        provider = _FakeProvider()
        monkeypatch.setattr(server_mod, "_embedding_provider", provider)
        # Run background work right away, so each test sees its result.
        monkeypatch.setattr(server_mod._embedding_pool, "submit", lambda fn, *args: fn(*args))

        class InlineThread:
            def __init__(self, target: Any, args: tuple[Any, ...], **_: Any) -> None:
                self.start = lambda: target(*args)

        monkeypatch.setattr(server_mod, "threading", SimpleNamespace(Thread=InlineThread))
        return provider

    @staticmethod
    def _unindexed() -> set[str]:
        s = _store()
        found = s.get_entries_without_embeddings(TEST_OWNER, "mock")
        return {e.data["description"] for e in found + s.get_stale_embeddings(TEST_OWNER, "mock")}

    @staticmethod
    def _due() -> None:
        server_mod._next_catch_up.clear()

    @staticmethod
    async def _save(description: str, **kwargs: Any) -> str:
        saved = await server_mod.remember(
            source="s", tags=["t"], description=description, learned_from="test", **kwargs
        )
        return str(json.loads(saved)["id"])

    @pytest.mark.anyio
    async def test_change_during_an_embed_is_embedded_too(self, provider, monkeypatch) -> None:
        """The embedding always ends up describing the latest text (#454)."""
        embed = provider.embed

        def slow_embed(texts: list[str]) -> list[list[float]]:
            monkeypatch.setattr(provider, "embed", embed)
            entry_id = _store().get_entries(TEST_OWNER)[0].id
            _store().update_entry(TEST_OWNER, entry_id, {"description": "new"})
            return embed(texts)

        monkeypatch.setattr(provider, "embed", slow_embed)
        await self._save("old")
        assert self._unindexed() == set()
        assert "new" in provider.texts[-1]

    @pytest.mark.anyio
    async def test_records_are_not_outdated_right_after_saving(self, provider) -> None:
        """Postgres reorders JSON keys, which must not count as a change (#453)."""
        await self._save("d", content={"long key": 1, "b": 2}, logical_key="k")
        assert self._unindexed() == set()

    @pytest.mark.anyio
    async def test_outage_is_logged_once_and_repaired(self, provider, monkeypatch, caplog) -> None:
        """Entries saved or changed during an outage are embedded afterwards (#447)."""
        assert server_mod._CATCH_UP_RETRY == 60  # the docs say a minute
        clock = [1000.0]
        monkeypatch.setattr(server_mod, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        self._due()
        changed = await self._save("before")
        provider.up = False
        with caplog.at_level("INFO", logger=server_mod.logger.name):
            await self._save("during")
            await server_mod.update_entry(entry_id=changed, description="changed")
            assert self._unindexed() == {"during", "changed"}
            provider.up = True
            await self._save("after")  # within the retry delay
            assert self._unindexed() == {"during", "changed"}
            clock[0] += server_mod._CATCH_UP_RETRY
            await server_mod.search(query="anything")
        assert self._unindexed() == set()
        assert [r.levelname for r in caplog.records if r.levelname == "WARNING"] == ["WARNING"]
        assert "Embeddings are working again" in caplog.text
        assert "2 entries embedded, 0 failed" in caplog.text

    @pytest.mark.anyio
    async def test_bad_entries_are_not_an_outage(self, provider, caplog) -> None:
        """They're logged by ID, and neither stop the check nor bring the next one forward."""
        provider.up = False
        for d in ("a", "poison 1", "poison 2", "poison 3", "poison 4", "b"):
            await self._save(d)
        provider.up = True
        self._due()
        caplog.clear()
        await server_mod.search(query="anything")
        bad = {f"poison {i}" for i in range(1, 5)}
        assert self._unindexed() == bad
        assert caplog.text.count("can't be embedded: boom") == 4
        due = dict(server_mod._next_catch_up)
        await self._save("poison 5")
        assert server_mod._next_catch_up == due
        assert not server_mod._embedding_down
        result = json.loads(await server_mod.backfill_embeddings())
        assert (result["new_embeddings"], result["failed"], result["remaining"]) == (0, 5, 0)

    @pytest.mark.anyio
    async def test_broken_provider_is_given_up_on(self, provider, monkeypatch, caplog) -> None:
        """It answers the availability check, but every embed fails."""
        provider.up = False
        for i in range(10):
            await self._save(f"n{i}")
        monkeypatch.setattr(provider, "is_available", lambda: True)
        provider.failures = 0
        server_mod._embedding_down = False
        caplog.clear()
        server_mod._run_catch_up(TEST_OWNER)
        assert provider.failures == 2  # one entry, and the probe
        assert "Repairing the search index stopped" in caplog.text
        assert "RuntimeError: boom" in caplog.text
        assert server_mod._next_catch_up[TEST_OWNER] < float("inf")
        with pytest.raises(ToolError) as exc_info:
            await server_mod.backfill_embeddings()
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "unavailable"
        assert "RuntimeError: boom" in body["error"]["message"]

    @pytest.mark.anyio
    async def test_failed_saves_stop_the_check(self, provider, monkeypatch, caplog) -> None:
        """Saving fails for every entry alike, such as with a model of the wrong size."""
        provider.up = False
        for i in range(5):
            await self._save(f"n{i}")
        provider.up = True
        server_mod._embedding_down = False

        def boom(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("expected 768 dimensions")

        monkeypatch.setattr(_store(), "upsert_embedding", boom)
        provider.texts.clear()
        server_mod._run_catch_up(TEST_OWNER)
        assert len(provider.texts) == 1
        assert "saving embeddings fails: RuntimeError: expected 768 dimensions" in caplog.text
        assert "can't be embedded" not in caplog.text

    @pytest.mark.anyio
    @pytest.mark.parametrize("value", [float("nan"), float("inf"), 1e300, 1e25, 1e-30, 1e-50])
    async def test_unusable_vector_fails_only_its_entry(self, provider, monkeypatch, value) -> None:
        embed = provider.embed

        def bad_for_one(texts: list[str]) -> list[list[float]]:
            if "odd" in texts[0]:
                return [[value] * 768]
            return embed(texts)

        provider.up = False
        for d in ("a", "odd", "b"):
            await self._save(d)
        provider.up = True
        monkeypatch.setattr(provider, "embed", bad_for_one)
        server_mod._embedding_down = False
        server_mod._run_catch_up(TEST_OWNER)
        assert self._unindexed() == {"odd"}

    @pytest.mark.anyio
    async def test_all_zero_vector_fails_only_its_entry(self, provider, monkeypatch) -> None:
        embed = provider.embed

        def zeros_for_one(texts: list[str]) -> list[list[float]]:
            return [[0.0] * 768] if "odd" in texts[0] else embed(texts)

        monkeypatch.setattr(provider, "embed", zeros_for_one)
        for d in ("a", "odd"):
            await self._save(d)
        assert self._unindexed() == {"odd"}
        assert not server_mod._embedding_down

    @pytest.mark.anyio
    async def test_hint_ends_an_outage(self, provider, caplog) -> None:
        """A hint embedded once the provider is back clears the outage, without any write.

        `search` also clears it after its own embed; `get_knowledge`'s hint
        relies on the query embedding alone."""
        provider.up = False
        await self._save("a")
        assert server_mod._embedding_down
        provider.up = True
        server_mod._query_retry_at = 0.0  # the retry wait is over
        with caplog.at_level("INFO", logger=server_mod.logger.name):
            await server_mod.get_knowledge(hint="a", limit=5)
        assert not server_mod._embedding_down
        assert "Embeddings are working again" in caplog.text

    @pytest.mark.anyio
    async def test_backfill_ends_an_outage(self, provider, caplog) -> None:
        provider.up = False
        await self._save("a")
        provider.up = True
        assert server_mod._embedding_down
        with caplog.at_level("INFO", logger=server_mod.logger.name):
            await server_mod.backfill_embeddings()
        assert not server_mod._embedding_down
        assert "Embeddings are working again" in caplog.text

    @pytest.mark.anyio
    async def test_broken_saves_log_once(self, provider, monkeypatch, caplog) -> None:
        def boom(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("expected 768 dimensions")

        monkeypatch.setattr(_store(), "upsert_embedding", boom)
        for i in range(3):
            await self._save(f"n{i}")
        assert len(caplog.records) == 1

    @pytest.mark.anyio
    async def test_backfill_remaining_leaves_out_failures(self, provider) -> None:
        provider.up = False
        for d in ("a", "poison"):
            await self._save(d)
        provider.up = True
        first = json.loads(await server_mod.backfill_embeddings(limit=1))
        assert (first["failed"], first["remaining"]) == (1, 1)  # poison is newest
        second = json.loads(await server_mod.backfill_embeddings(limit=2))
        assert (second["new_embeddings"], second["failed"], second["remaining"]) == (1, 1, 0)

    @pytest.mark.anyio
    async def test_lost_database_stops_the_check(self, provider, monkeypatch) -> None:
        provider.up = False
        for i in range(5):
            await self._save(f"n{i}")
        provider.up = True
        server_mod._embedding_down = False
        found = _store().get_entries_without_embeddings(TEST_OWNER, "mock")

        def boom(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("database")

        monkeypatch.setattr(_store(), "upsert_embedding", boom)
        monkeypatch.setattr(_store(), "get_entry_by_id", boom)
        with pytest.raises(server_mod._ProviderBroken):
            server_mod._embed_entries(TEST_OWNER, found)
        assert len(provider.texts) == 1

    @pytest.mark.anyio
    async def test_backfill_after_an_outage_skips_only_bad_entries(self, provider) -> None:
        provider.up = False
        for d in ("a", "b", "poison"):
            await self._save(d)
        provider.up = True  # back, but no write or search has noticed yet
        assert server_mod._embedding_down
        result = json.loads(await server_mod.backfill_embeddings())
        assert (result["new_embeddings"], result["failed"]) == (2, 1)

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "timeout",
        [TimeoutError("timed out"), urllib.error.URLError(TimeoutError("timed out"))],
    )
    async def test_no_probe_after_a_timeout(self, provider, monkeypatch, timeout) -> None:
        """A probe could wait as long again, so a timeout counts as an outage at once."""

        def hung(texts: list[str]) -> list[list[float]]:
            provider.failures += 1
            raise timeout

        monkeypatch.setattr(provider, "embed", hung)
        await self._save("a")
        assert provider.failures == 1
        assert server_mod._embedding_down

    @pytest.mark.anyio
    async def test_nothing_happens_with_embeddings_off(self, provider, monkeypatch, caplog) -> None:
        monkeypatch.setattr(provider, "model_name", "")
        self._due()
        await self._save("a")
        assert provider.texts == []
        assert not caplog.records
        assert server_mod._next_catch_up == {}

    @pytest.mark.anyio
    async def test_wrong_dimensions_are_explained(self, provider, caplog) -> None:
        provider.dimensions = 5
        await self._save("a")
        assert "returned 768 values, but AWARENESS_EMBEDDING_DIMENSIONS is 5" in caplog.text

    @pytest.mark.anyio
    async def test_each_outage_is_logged(self, provider, caplog) -> None:
        for outage in (1, 2):
            provider.up = False
            await self._save(f"outage {outage}")
            assert caplog.text.count("it will be retried") == outage
            provider.up = True
            await server_mod.search(query="anything")

    @pytest.mark.anyio
    async def test_a_write_starts_the_check(self, provider) -> None:
        provider.up = False
        await self._save("a")
        provider.up = True
        self._due()
        await self._save("b")
        assert self._unindexed() == set()

    def test_one_check_at_a_time(self, provider, monkeypatch) -> None:
        runs: list[str] = []
        monkeypatch.setattr(server_mod, "_run_catch_up", runs.append)
        monkeypatch.setattr(server_mod, "_catch_up_running", False)
        self._due()
        server_mod._embedding_worked("one")
        server_mod._embedding_worked("two")
        assert runs == ["one"]
        server_mod._catch_up_running = False
        server_mod._embedding_worked("two")
        assert runs == ["one", "two"]

    def test_check_runs_at_most_hourly(self, provider, monkeypatch) -> None:
        """Embeds a moment apart start one check, not one each (#470)."""
        assert server_mod._CATCH_UP_INTERVAL == 3600  # the docs say hourly
        clock = [1000.0]
        monkeypatch.setattr(server_mod, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        runs: list[str] = []
        monkeypatch.setattr(server_mod, "_catch_up", runs.append)
        self._due()
        server_mod._embedding_worked(TEST_OWNER)
        assert runs == [TEST_OWNER]
        clock[0] += 1
        server_mod._embedding_worked(TEST_OWNER)
        clock[0] += server_mod._CATCH_UP_INTERVAL - 2
        server_mod._embedding_worked(TEST_OWNER)
        assert runs == [TEST_OWNER]
        clock[0] += 1
        server_mod._embedding_worked(TEST_OWNER)
        assert runs == [TEST_OWNER, TEST_OWNER]

    @pytest.mark.anyio
    async def test_check_gets_past_a_page_of_failures(self, provider, monkeypatch) -> None:
        """More failing entries than a page don't hide the good ones behind them (#470)."""
        monkeypatch.setattr(server_mod, "_CATCH_UP_PAGE", 2)
        provider.up = False
        await self._save("good")  # oldest, so it comes after the failures
        provider.up = True
        for i in range(3):
            await self._save(f"poison {i}")
        server_mod._embedding_down = False
        assert self._unindexed() == {"good", "poison 0", "poison 1", "poison 2"}
        server_mod._run_catch_up(TEST_OWNER)
        assert self._unindexed() == {"poison 0", "poison 1", "poison 2"}

    def test_check_covers_only_the_callers_entries(self, provider) -> None:
        for owner in (TEST_OWNER, "other-owner"):
            _store().add(
                owner,
                Entry(
                    id=f"entry-of-{owner}",
                    type=EntryType.NOTE,
                    source="s",
                    tags=[],
                    created=now_utc(),
                    expires=None,
                    data={"description": f"note of {owner}"},
                ),
            )
        try:
            self._due()
            server_mod._embedding_worked("other-owner")
            assert len(provider.texts) == 1
            assert "note of other-owner" in provider.texts[0]
            assert self._unindexed() == {f"note of {TEST_OWNER}"}
        finally:
            _store().clear("other-owner")

    @pytest.mark.anyio
    async def test_check_that_cannot_start_does_not_break_search(
        self, provider, monkeypatch, caplog
    ) -> None:
        def no_threads(**_: Any) -> Any:
            raise RuntimeError("can't start new thread")

        monkeypatch.setattr(server_mod, "threading", SimpleNamespace(Thread=no_threads))
        self._due()
        assert "degraded" not in json.loads(await server_mod.search(query="anything"))
        assert not server_mod._catch_up_running
        assert "can't start new thread" in caplog.text

    @pytest.mark.anyio
    async def test_check_tries_each_entry_once(self, provider, monkeypatch) -> None:
        """It ends even if the saved entries still look outdated."""
        for i in range(3):
            await self._save(f"n{i}")
        entries = _store().get_entries(TEST_OWNER)
        monkeypatch.setattr(_store(), "get_stale_embeddings", lambda *a, **k: entries)
        provider.texts.clear()
        server_mod._catch_up(TEST_OWNER)
        assert len(provider.texts) == 3

    @pytest.mark.anyio
    async def test_check_failure_is_retried(self, provider, monkeypatch) -> None:
        def boom(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("database")

        monkeypatch.setattr(_store(), "get_stale_embeddings", boom)
        self._due()
        await server_mod.search(query="anything")
        assert not server_mod._catch_up_running
        assert server_mod._embedding_down

    @pytest.mark.anyio
    async def test_write_survives_store_failures(self, provider, monkeypatch, caplog) -> None:
        def boom(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("database")

        with monkeypatch.context() as m:
            m.setattr(_store(), "upsert_embedding", boom)
            await self._save("a")
            assert "saving embeddings fails: RuntimeError: database" in caplog.text
            m.setattr(_store(), "get_entry_by_id", boom)
            await self._save("b")
            assert server_mod._embedding_down
        assert self._unindexed() == {"a", "b"}

    @pytest.mark.anyio
    async def test_entry_deleted_during_its_embed(self, provider, monkeypatch, caplog) -> None:
        """Before or after the embedding is saved, it's neither a failure nor an outage."""
        s = _store()
        upsert = s.upsert_embedding

        def delete(entry_id: str) -> None:
            with s._pool.connection() as conn, conn.cursor() as cur:
                cur.execute("DELETE FROM entries WHERE id = %s", (entry_id,))

        def delete_first(owner: str, entry_id: str, *args: Any) -> None:
            delete(entry_id)
            upsert(owner, entry_id, *args)

        def delete_after(owner: str, entry_id: str, *args: Any) -> None:
            upsert(owner, entry_id, *args)
            delete(entry_id)

        for replacement in (delete_first, delete_after):
            monkeypatch.setattr(s, "upsert_embedding", replacement)
            await self._save("a")
        assert not [r for r in caplog.records if r.levelname == "WARNING"]

    def test_deleted_entry_is_skipped(self, provider) -> None:
        server_mod._do_embed(TEST_OWNER, "gone")
        assert provider.texts == []
        assert not server_mod._embedding_down

    @pytest.mark.anyio
    async def test_backfill_counts_what_is_left(self, provider) -> None:
        ids = [await self._save(f"n{i}") for i in range(3)]
        for entry_id in ids:
            _store().update_entry(TEST_OWNER, entry_id, {"description": f"x{entry_id}"})
        first = json.loads(await server_mod.backfill_embeddings(limit=2))
        assert (first["refreshed_embeddings"], first["remaining"]) == (2, 1)
        second = json.loads(await server_mod.backfill_embeddings(limit=2))
        assert (second["refreshed_embeddings"], second["remaining"]) == (1, 0)


class TestSlowProvider:
    """Waiting on the embedding provider holds up nobody else (#446)."""

    @pytest.fixture
    def provider(self, monkeypatch: pytest.MonkeyPatch) -> Any:
        provider = _FakeProvider()
        monkeypatch.setattr(server_mod, "_embedding_provider", provider)
        return provider

    @staticmethod
    def _add_note() -> None:
        _store().add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="s",
                tags=[],
                created=now_utc(),
                expires=None,
                data={"description": "d"},
            ),
        )

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("tool", "kwargs"),
        [("search", {"query": "q"}), ("get_knowledge", {"hint": "q"}), ("backfill_embeddings", {})],
    )
    async def test_other_calls_run_while_one_waits(
        self, provider, monkeypatch, tool, kwargs
    ) -> None:
        release = threading.Event()
        embed = provider.embed

        def waiting_embed(texts: list[str]) -> list[list[float]]:
            assert release.wait(timeout=5), "the event loop was blocked"
            return embed(texts)

        self._add_note()
        monkeypatch.setattr(provider, "embed", waiting_embed)

        async def other_client() -> None:
            await server_mod.get_stats()
            release.set()

        await asyncio.gather(getattr(server_mod, tool)(**kwargs), other_client())
        assert provider.texts

    @pytest.mark.anyio
    async def test_slow_provider_is_given_up_on_but_not_skipped(
        self, provider, monkeypatch, caplog
    ) -> None:
        release = threading.Event()
        embed = provider.embed

        def slow_embed(texts: list[str]) -> list[list[float]]:
            release.wait(timeout=30)
            return embed(texts)

        monkeypatch.setattr(provider, "embed", slow_embed)
        monkeypatch.setattr(tools_mod, "QUERY_EMBEDDING_TIMEOUT", 0.2)
        started = time.monotonic()
        try:
            page = json.loads(await server_mod.search(query="q"))
        finally:
            release.set()
        assert time.monotonic() - started < 2
        assert page["degraded"]["reason"] == "embeddings_timeout"
        assert "took more than" in caplog.text
        monkeypatch.setattr(provider, "embed", embed)
        assert "degraded" not in json.loads(await server_mod.search(query="q"))

    @pytest.mark.anyio
    async def test_outage_is_remembered_until_embeddings_work(self, provider, monkeypatch) -> None:
        checks: list[bool] = []

        def is_available() -> bool:
            checks.append(provider.up)
            return provider.up

        monkeypatch.setattr(provider, "is_available", is_available)
        provider.up = False
        for _ in range(3):
            page = json.loads(await server_mod.search(query="q"))
            assert page["degraded"]["reason"] == "embeddings_unavailable"
        assert len(checks) == 1
        provider.up = True
        self._add_note()
        json.loads(await server_mod.backfill_embeddings())  # an embedding works again
        assert "degraded" not in json.loads(await server_mod.search(query="q"))

    @pytest.mark.anyio
    async def test_after_an_outage_one_search_checks_at_a_time(self, provider, monkeypatch) -> None:
        release = threading.Event()
        checks: list[int] = []

        def is_available() -> bool:
            checks.append(1)
            release.wait(timeout=5)
            return True

        monkeypatch.setattr(provider, "is_available", is_available)
        monkeypatch.setattr(server_mod, "_query_retry_at", 1.0)  # an outage, now over

        async def later() -> dict[str, Any]:
            await asyncio.sleep(0.05)
            page = json.loads(await server_mod.search(query="q"))
            release.set()
            return page

        first, second = await asyncio.gather(server_mod.search(query="q"), later())
        assert len(checks) == 1
        assert "degraded" not in json.loads(first)
        assert "degraded" in second

    @pytest.mark.anyio
    async def test_one_backfill_at_a_time(self, provider, monkeypatch) -> None:
        release = threading.Event()
        embed = provider.embed

        def waiting_embed(texts: list[str]) -> list[list[float]]:
            release.wait(timeout=5)
            return embed(texts)

        self._add_note()
        monkeypatch.setattr(provider, "embed", waiting_embed)

        async def second() -> str:
            await asyncio.sleep(0.05)
            try:
                return await server_mod.backfill_embeddings()
            finally:
                release.set()

        first, other = await asyncio.gather(
            server_mod.backfill_embeddings(), second(), return_exceptions=True
        )
        assert json.loads(first)["new_embeddings"] == 1
        assert isinstance(other, ToolError)
        assert "already running" in str(other)

    @pytest.mark.anyio
    @pytest.mark.parametrize("tool", ["search", "get_knowledge"])
    async def test_a_search_does_not_block_other_requests(
        self, provider, monkeypatch, tool
    ) -> None:
        """The search only ends once another coroutine has run while it waits."""
        started, other_ran = threading.Event(), threading.Event()
        real = server_mod.store.hybrid_search
        waited: list[bool] = []

        def waiting_search(*args: Any, **kwargs: Any) -> Any:
            started.set()
            waited.append(other_ran.wait(timeout=5))
            return real(*args, **kwargs)

        async def other_request() -> None:
            while not started.is_set():
                await asyncio.sleep(0.01)
            other_ran.set()

        self._add_note()
        monkeypatch.setattr(server_mod.store, "hybrid_search", waiting_search)
        text = {"query": "note"} if tool == "search" else {"hint": "note"}
        await asyncio.wait_for(
            asyncio.gather(getattr(server_mod, tool)(**text), other_request()), timeout=20
        )
        assert waited and all(waited)

    @pytest.mark.anyio
    async def test_one_users_backfill_does_not_block_another(self, provider, monkeypatch) -> None:
        release = threading.Event()
        embed = provider.embed

        def waiting_embed(texts: list[str]) -> list[list[float]]:
            release.wait(timeout=5)
            return embed(texts)

        self._add_note()
        monkeypatch.setattr(provider, "embed", waiting_embed)

        async def other_user() -> str:
            await asyncio.sleep(0.05)
            token = server_mod._owner_ctx.set("someone-else")
            try:
                return await server_mod.backfill_embeddings()
            finally:
                server_mod._owner_ctx.reset(token)
                release.set()

        first, other = await asyncio.gather(server_mod.backfill_embeddings(), other_user())
        assert json.loads(first)["new_embeddings"] == 1
        assert json.loads(other)["status"] == "ok"

    @pytest.mark.anyio
    async def test_backfill_limit_is_capped(self, provider, monkeypatch) -> None:
        seen: list[int] = []
        backfill = tools_mod._backfill

        def recording(oid: str, limit: int) -> str:
            seen.append(limit)
            return backfill(oid, limit)

        monkeypatch.setattr(tools_mod, "_backfill", recording)
        await server_mod.backfill_embeddings(limit=100000)
        await server_mod.backfill_embeddings(limit=0)
        assert seen == [tools_mod.BACKFILL_MAX_LIMIT, 1]

    @pytest.mark.anyio
    async def test_a_timed_out_check_after_an_outage_keeps_skipping(
        self, provider, monkeypatch
    ) -> None:
        release = threading.Event()
        embed = provider.embed

        def slow_embed(texts: list[str]) -> list[list[float]]:
            release.wait(timeout=30)
            return embed(texts)

        monkeypatch.setattr(provider, "embed", slow_embed)
        monkeypatch.setattr(tools_mod, "QUERY_EMBEDDING_TIMEOUT", 0.2)
        monkeypatch.setattr(server_mod, "_query_retry_at", 1.0)  # an outage, now over
        try:
            await server_mod.search(query="q")  # the check, which times out
            started = time.monotonic()
            page = json.loads(await server_mod.search(query="q"))
        finally:
            release.set()
        assert time.monotonic() - started < 0.1  # skipped, not waited for
        assert page["degraded"]["reason"] == "embeddings_unavailable"

    @pytest.mark.anyio
    async def test_queries_do_not_wait_behind_the_default_executor(self, provider) -> None:
        release = threading.Event()
        loop = asyncio.get_running_loop()
        blockers = [loop.run_in_executor(None, release.wait, 5) for _ in range(64)]
        try:
            page = json.loads(await asyncio.wait_for(server_mod.search(query="q"), 3))
        finally:
            release.set()
            await asyncio.gather(*blockers)
        assert "degraded" not in page

    @pytest.mark.anyio
    async def test_a_late_failure_is_logged_quietly(self, provider, monkeypatch, caplog) -> None:
        release = threading.Event()
        failed = threading.Event()

        def late_failure(texts: list[str]) -> list[list[float]]:
            release.wait(timeout=5)
            failed.set()
            raise RuntimeError("late")

        monkeypatch.setattr(provider, "embed", late_failure)
        monkeypatch.setattr(tools_mod, "QUERY_EMBEDDING_TIMEOUT", 0.1)
        with caplog.at_level("DEBUG", logger=tools_mod.logger.name):
            await server_mod.search(query="q")
            release.set()
            assert await asyncio.to_thread(failed.wait, 5)
            await asyncio.sleep(0.1)
        late = [r for r in caplog.records if r.exc_info]
        assert [r.levelname for r in late] == ["DEBUG"]

    @pytest.mark.anyio
    async def test_a_canceled_backfill_still_counts_until_it_ends(
        self, provider, monkeypatch
    ) -> None:
        release = threading.Event()
        started = threading.Event()
        embed = provider.embed

        def waiting_embed(texts: list[str]) -> list[list[float]]:
            started.set()
            release.wait(timeout=5)
            return embed(texts)

        self._add_note()
        monkeypatch.setattr(provider, "embed", waiting_embed)
        first = asyncio.ensure_future(server_mod.backfill_embeddings())
        assert await asyncio.to_thread(started.wait, 5)
        first.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await first  # the call has ended; its work hasn't
        try:
            with pytest.raises(ToolError, match="already running"):
                await server_mod.backfill_embeddings()
        finally:
            release.set()
        for _ in range(50):
            if TEST_OWNER not in tools_mod._backfills_running:
                break
            await asyncio.sleep(0.05)
        assert json.loads(await server_mod.backfill_embeddings())["status"] == "ok"

    @pytest.mark.anyio
    async def test_one_failed_query_does_not_affect_the_next(self, provider) -> None:
        assert "degraded" in json.loads(await server_mod.search(query="poison"))
        assert "degraded" not in json.loads(await server_mod.search(query="q"))


# ---------------------------------------------------------------------------
# Backfill embeddings tool
# ---------------------------------------------------------------------------


class TestBackfillEmbeddings:
    @pytest.mark.anyio
    async def test_no_provider_returns_error(self, monkeypatch) -> None:
        from mcp_awareness.embeddings import NullEmbedding

        monkeypatch.setattr(server_mod, "_embedding_provider", NullEmbedding())
        with pytest.raises(ToolError) as exc_info:
            await server_mod.backfill_embeddings()
        error = _parse_tool_error(exc_info)["error"]
        assert error["code"] == "unavailable"
        assert "Set AWARENESS_EMBEDDING_PROVIDER" in error["message"]
        assert error["retryable"] is False

    @pytest.mark.anyio
    async def test_provider_down_is_not_reported_as_unset(self, monkeypatch) -> None:
        """A provider that's down isn't reported as one that was never set (#477)."""
        provider = _FakeProvider()
        provider.up = False
        monkeypatch.setattr(server_mod, "_embedding_provider", provider)
        with pytest.raises(ToolError) as exc_info:
            await server_mod.backfill_embeddings()
        down = _parse_tool_error(exc_info)["error"]
        assert "isn't answering properly or doesn't have the model 'mock'" in down["message"]
        assert "AWARENESS_EMBEDDING_PROVIDER" not in down["message"]
        assert down["retryable"] is True

    @pytest.mark.anyio
    async def test_backfill_creates_embeddings(self, monkeypatch) -> None:
        class MockProvider:
            model_name = "mock"
            dimensions = 768

            def embed(self, texts: list[str]) -> list[list[float]]:
                return [[1.0] + [0.0] * 767 for _ in texts]

            def is_available(self) -> bool:
                return True

        monkeypatch.setattr(server_mod, "_embedding_provider", MockProvider())

        # Create entries without embeddings
        s = _store()
        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        now = now_utc()
        for i in range(3):
            s.add(
                TEST_OWNER,
                Entry(
                    id=make_id(),
                    type=EntryType.NOTE,
                    source="test",
                    tags=[],
                    created=now,
                    expires=None,
                    data={"description": f"note-{i}"},
                ),
            )

        result = json.loads(await server_mod.backfill_embeddings(limit=10))
        assert result["status"] == "ok"
        assert result["new_embeddings"] == 3
        assert result["remaining"] == 0

    @pytest.mark.anyio
    async def test_backfill_refreshes_stale(self, monkeypatch) -> None:
        """backfill re-embeds entries whose text changed since embedding."""

        class MockProvider:
            model_name = "mock"
            dimensions = 768

            def embed(self, texts: list[str]) -> list[list[float]]:
                return [[1.0] + [0.0] * 767 for _ in texts]

            def is_available(self) -> bool:
                return True

        monkeypatch.setattr(server_mod, "_embedding_provider", MockProvider())

        s = _store()
        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        now = now_utc()
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={"description": "original"},
        )
        s.add(TEST_OWNER, entry)

        # First backfill — creates embedding
        result = json.loads(await server_mod.backfill_embeddings(limit=10))
        assert result["new_embeddings"] == 1

        # Update the entry text
        s.update_entry(TEST_OWNER, entry.id, {"description": "changed text"})

        # Second backfill — should refresh the stale embedding
        result = json.loads(await server_mod.backfill_embeddings(limit=10))
        assert result["refreshed_embeddings"] == 1


# ---------------------------------------------------------------------------
# hint parameter on get_knowledge
# ---------------------------------------------------------------------------


class TestGetKnowledgeHint:
    @pytest.mark.anyio
    async def test_hint_reranks_results(self, monkeypatch) -> None:
        """hint param re-orders results by semantic similarity."""

        call_count = 0

        class MockProvider:
            model_name = "mock"
            dimensions = 768

            def embed(self, texts: list[str]) -> list[list[float]]:
                nonlocal call_count
                call_count += 1
                v = [0.0] * 768
                v[0] = 1.0
                return [v for _ in texts]

            def is_available(self) -> bool:
                return True

        monkeypatch.setattr(server_mod, "_embedding_provider", MockProvider())

        s = _store()
        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        now = now_utc()
        e1 = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["finance"],
            created=now,
            expires=None,
            data={"description": "NAS disk health"},
        )
        e2 = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["finance"],
            created=now,
            expires=None,
            data={"description": "401k retirement"},
        )
        s.add(TEST_OWNER, e1)
        s.add(TEST_OWNER, e2)
        vec = [0.0] * 768
        vec[0] = 1.0
        s.upsert_embedding(TEST_OWNER, e1.id, "mock", 768, "h1", vec)
        s.upsert_embedding(TEST_OWNER, e2.id, "mock", 768, "h2", vec)

        result = json.loads(
            await server_mod.get_knowledge(tags=["finance"], hint="retirement savings")
        )["entries"]
        assert len(result) == 2
        # With hint, results should include similarity scores
        assert "similarity" in result[0]

    @pytest.mark.anyio
    async def test_hint_list_mode_includes_similarity(self, monkeypatch) -> None:
        """hint in list mode includes similarity scores."""

        class MockProvider:
            model_name = "mock"
            dimensions = 768

            def embed(self, texts: list[str]) -> list[list[float]]:
                v = [0.0] * 768
                v[0] = 1.0
                return [v for _ in texts]

            def is_available(self) -> bool:
                return True

        monkeypatch.setattr(server_mod, "_embedding_provider", MockProvider())

        s = _store()
        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        now = now_utc()
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["test"],
            created=now,
            expires=None,
            data={"description": "test entry"},
        )
        s.add(TEST_OWNER, entry)
        vec = [0.0] * 768
        vec[0] = 1.0
        s.upsert_embedding(TEST_OWNER, entry.id, "mock", 768, "h1", vec)

        result = json.loads(
            await server_mod.get_knowledge(tags=["test"], hint="test", mode="list")
        )["entries"]
        assert len(result) == 1
        assert "similarity" in result[0]
        assert "data" not in result[0]

    @pytest.mark.anyio
    @pytest.mark.parametrize("offset", [0, 50])
    async def test_hint_scores_every_entry_on_the_page(self, monkeypatch, offset) -> None:
        """hint ranks the page even when 50 other matching entries are closer (#428)."""
        from datetime import timedelta

        class MockProvider:
            model_name = "mock"
            dimensions = 768

            def embed(self, texts: list[str]) -> list[list[float]]:
                v = [0.0] * 768
                v[0] = 1.0
                return [v for _ in texts]

            def is_available(self) -> bool:
                return True

        monkeypatch.setattr(server_mod, "_embedding_provider", MockProvider())
        s = _store()
        start = now_utc() - timedelta(hours=1)
        far: list[str] = []
        # The 10 newest entries are the farthest from the hint; the 50 older ones
        # are closer, so a search over every matching entry ranks the page last.
        for i in range(60):
            cosine = 0.9 if i < 50 else 0.2 - i / 1000
            entry = Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="hint-cap",
                tags=["hint-cap"],
                created=start + timedelta(seconds=i),
                expires=None,
                data={"description": f"entry {i}"},
            )
            s.add(TEST_OWNER, entry)
            vec = [0.0] * 768
            vec[0], vec[1] = cosine, (1 - cosine**2) ** 0.5
            s.upsert_embedding(TEST_OWNER, entry.id, "mock", 768, "h", vec)
            if i >= 50:
                far.append(entry.id)
        page = json.loads(
            await server_mod.get_knowledge(
                tags=["hint-cap"], hint="zebra", limit=10, offset=offset, mode="list"
            )
        )
        entries = page["entries"]
        assert len(entries) == 10
        assert all("similarity" in e for e in entries)
        # With no word match, similarity is the same on both pages: it's the rank.
        # The cosine tells the pages apart (#479).
        assert [e["similarity"] for e in entries] == [round(1 / (61 + i), 4) for i in range(10)]
        cosines = [e["cosine_similarity"] for e in entries]
        assert cosines == (
            [0.15, 0.149, 0.148, 0.147, 0.146, 0.145, 0.144, 0.143, 0.142, 0.141]
            if offset == 0
            else [0.9] * 10
        )
        if offset == 0:
            # Ranked by the hint, not by recency: the oldest of the 10 is closest.
            assert [e["id"] for e in entries] == far
            assert page["has_more"] is True

    @pytest.mark.anyio
    @pytest.mark.parametrize("mode", [None, "list"])
    async def test_hint_scores_without_an_embedding(self, monkeypatch, mode) -> None:
        """A word match with no embedding is ranked but has no cosine; no match, no score."""
        monkeypatch.setattr(server_mod, "_embedding_provider", _FakeProvider())
        s = _store()
        texts = ("zebra crossing", "disk health", "an embedded note")
        ids = [make_id() for _ in texts]
        for entry_id, text in zip(ids, texts, strict=True):
            s.add(
                TEST_OWNER,
                Entry(
                    id=entry_id,
                    type=EntryType.NOTE,
                    source="hint-none",
                    tags=["hint-none"],
                    created=now_utc(),
                    expires=None,
                    data={"description": text},
                ),
            )
        s.upsert_embedding(TEST_OWNER, ids[2], "mock", 768, "h", [1.0] + [0.0] * 767)
        entries = json.loads(
            await server_mod.get_knowledge(tags=["hint-none"], hint="zebra", mode=mode)
        )["entries"]
        found = {e["id"]: e for e in entries}
        assert "similarity" in found[ids[0]]
        assert "cosine_similarity" not in found[ids[0]]
        assert found[ids[2]]["cosine_similarity"] == 1.0
        assert entries[-1]["id"] == ids[1]
        assert not {"similarity", "cosine_similarity"} & found[ids[1]].keys()

    @pytest.mark.anyio
    async def test_hint_without_provider_falls_back(self) -> None:
        """hint is silently ignored when no embedding provider is available."""
        s = _store()
        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        now = now_utc()
        s.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=["test"],
                created=now,
                expires=None,
                data={"description": "test note"},
            ),
        )
        # Default NullEmbedding — hint should be ignored, not error
        result = json.loads(await server_mod.get_knowledge(tags=["test"], hint="something"))[
            "entries"
        ]
        assert len(result) == 1
        assert "similarity" not in result[0]


# ---------------------------------------------------------------------------
# Entry relationships (get_related)
# ---------------------------------------------------------------------------


class TestGetRelated:
    """Links are saved and found with the tools only, as an agent does it (#644)."""

    TAGS: ClassVar[dict[str, Any]] = {"source": "test", "tags": ["x"]}

    async def _note(self, description: str = "a note", **more: Any) -> str:
        reply = await server_mod.remember(**self.TAGS, description=description, **more)
        return str(json.loads(reply)["id"])

    async def _record(self, content: Any = None, **more: Any) -> str:
        if _store().find_schema(TEST_OWNER, "s:1") is None:
            await server_mod.register_schema(
                source="test", tags=[], description="s", family="s", version="1", schema={}
            )
        reply = await server_mod.create_record(
            **self.TAGS,
            description="a record",
            logical_key="r",
            schema_ref="s",
            schema_version="1",
            content=content,
            **more,
        )
        return str(json.loads(reply)["id"])

    async def _related(self, entry_id: str) -> list[str]:
        full = json.loads(await server_mod.get_related(entry_id=entry_id))
        listed = json.loads(await server_mod.get_related(entry_id=entry_id, mode="list"))
        assert [e["id"] for e in full] == [e["id"] for e in listed]
        assert not any("data" in e for e in listed)
        return sorted(e["id"] for e in full)

    def _history(self, entry_id: str) -> list[Any]:
        entry = _store().get_entry_by_id(TEST_OWNER, entry_id)
        assert entry is not None
        return [change["changed"] for change in entry.data.get("changelog", [])]

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("tool", "said"),
        [
            ("remember", {"description": "a note"}),
            ("remember", {"description": "a living note", "logical_key": "k"}),
            ("learn_pattern", {"description": "when x, expect y"}),
            ("add_context", {"description": "happening now"}),
            ("remind", {"goal": "do it"}),
            ("create_record", {"description": "r", "logical_key": "r", "content": {}}),
        ],
    )
    async def test_every_save_tool_links_both_ways(self, tool: str, said: dict[str, Any]) -> None:
        if tool == "create_record":
            await server_mod.register_schema(
                source="test", tags=[], description="s", family="s", version="1", schema={}
            )
            said = {**said, "schema_ref": "s", "schema_version": "1"}
        first, second = await self._note("first"), await self._note("second")
        result = await server_mod.mcp.call_tool(
            tool, {**self.TAGS, **said, "related_ids": [first, second, first]}
        )
        saved = json.loads(result.content[0].text)["id"]
        assert await self._related(saved) == sorted([first, second])
        assert await self._related(first) == [saved]

    @pytest.mark.anyio
    async def test_linked_to_each_other_comes_once(self) -> None:
        a = await self._note()
        b = await self._note(related_ids=[a])
        await server_mod.update_entry(entry_id=a, related_ids=[b])
        assert await self._related(a) == [b]

    @pytest.mark.anyio
    async def test_update_replaces_and_removes_links(self) -> None:
        a, b = await self._note("a"), await self._note("b")
        entry = await self._note("c", related_ids=[a])
        await server_mod.update_entry(entry_id=entry, related_ids=[b])
        assert await self._related(entry) == [b]
        await server_mod.update_entry(entry_id=entry, description="new words")
        assert await self._related(entry) == [b]
        await server_mod.update_entry(entry_id=entry, related_ids=[])
        assert await self._related(entry) == []
        assert self._history(entry) == [
            {"related_ids": [a]},
            {"description": "c"},
            {"related_ids": [b]},
        ]

    @pytest.mark.anyio
    async def test_saving_again_keeps_links_unless_told(self) -> None:
        a, b = await self._note("a"), await self._note("b")
        entry = await self._note("v1", logical_key="k", related_ids=[a])
        assert await self._note("v2", logical_key="k") == entry
        assert await self._related(entry) == [a]
        await self._note("v2", logical_key="k", related_ids=[b])
        assert await self._related(entry) == [b]
        await self._note("v2", logical_key="k", related_ids=[])
        assert await self._related(entry) == []
        assert self._history(entry)[1:] == [{"related_ids": [a]}, {"related_ids": [b]}]

    @pytest.mark.anyio
    async def test_an_entry_in_the_trash_is_skipped_until_restored(self) -> None:
        a, b = await self._note("a"), await self._note("b")
        entry = await self._note("c", related_ids=[a])
        await server_mod.delete_entry(entry_id=a)
        assert await self._related(entry) == []
        # Giving the whole list again mustn't fail or drop the link.
        await server_mod.update_entry(entry_id=entry, related_ids=[a, b])
        assert await self._related(entry) == [b]
        await server_mod.restore_entry(entry_id=a)
        assert await self._related(entry) == sorted([a, b])

    @pytest.mark.anyio
    @pytest.mark.parametrize("change", [False, True])
    async def test_an_unknown_id_is_refused(self, change: bool) -> None:
        a = await self._note("a")
        theirs = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now_utc(),
            expires=None,
            data={"description": "another owner's"},
        )
        _store().add("someone-else", theirs)
        links = [a, "design:edge", theirs.id, "x" * 101]
        with pytest.raises(ToolError) as exc_info:
            if change:
                await server_mod.update_entry(entry_id=a, description="b", related_ids=links[1:])
            else:
                await self._note("b", related_ids=links)
        error = _parse_tool_error(exc_info)["error"]
        assert (error["code"], error["param"]) == ("invalid_parameter", "related_ids")
        assert error["message"] == (
            f"No entry has this ID: 'design:edge', '{theirs.id}', '{'x' * 100}'."
            " Use an entry's id, not its logical_key. Nothing was saved."
        )
        assert [e.data["description"] for e in _store().get_entries(TEST_OWNER)] == ["a"]

    @pytest.mark.anyio
    async def test_no_link_to_itself(self) -> None:
        a, r = await self._note(logical_key="k"), await self._record()
        for save in (
            server_mod.update_entry(entry_id=a, related_ids=[a]),
            self._note(logical_key="k", related_ids=[a]),
            self._record(related_ids=[r]),
        ):
            with pytest.raises(ToolError) as exc_info:
                await save
            assert "can't be linked to itself" in _parse_tool_error(exc_info)["error"]["message"]
        assert await self._related(a) == await self._related(r) == []

    @pytest.mark.anyio
    async def test_a_purged_link_can_be_saved_again(self) -> None:
        """Otherwise a note saved with the same links every time starts to fail."""
        a, b = await self._note("a"), await self._note("b")
        entry = await self._note("v1", logical_key="k", related_ids=[a])
        record = await self._record(related_ids=[a])
        with _store()._pool.connection() as conn:
            conn.execute("DELETE FROM entries WHERE id = %s", (a,))
        await self._note("v2", logical_key="k", related_ids=[a, b])
        await server_mod.update_entry(entry_id=entry, description="v3", related_ids=[a, b])
        assert await self._record(content={"v": 2}, related_ids=[a, b]) == record
        assert await self._related(entry) == await self._related(record) == [b]
        with pytest.raises(ToolError):
            await self._note("new", related_ids=[a])

    @pytest.mark.anyio
    async def test_no_links_given_to_an_entry_without_any_changes_nothing(self) -> None:
        entry = await self._note(logical_key="k")
        await self._note(logical_key="k", related_ids=[])
        await server_mod.update_entry(entry_id=entry, related_ids=[])
        assert self._history(entry) == []
        saved = _store().get_entry_by_id(TEST_OWNER, entry)
        assert saved is not None and saved.updated is None

    @pytest.mark.anyio
    @pytest.mark.parametrize("by_key", [False, True])
    async def test_empty_content_is_still_a_change(self, by_key: bool) -> None:
        """Only for links is an empty list the same as none."""
        record = await self._record(content=None)
        if by_key:
            await self._record(content=[])
        else:
            await server_mod.update_entry(entry_id=record, content=[])
        saved = _store().get_entry_by_id(TEST_OWNER, record)
        assert saved is not None and saved.data["content"] == []

    @pytest.mark.anyio
    async def test_an_update_of_nothing_names_related_ids(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.update_entry(entry_id=await self._note())
        assert "language, related_ids" in _parse_tool_error(exc_info)["error"]["message"]

    @pytest.mark.anyio
    async def test_at_most_50_links(self) -> None:
        ids = [await self._note(f"note {n}") for n in range(51)]
        entry = await self._note("full", related_ids=[*ids[:50], ids[0]])
        assert len(await self._related(entry)) == 50
        with pytest.raises(ToolError) as exc_info:
            await server_mod.update_entry(entry_id=entry, related_ids=ids)
        assert "50 links at most, and this has 51" in exc_info.value.args[0]

    @pytest.mark.anyio
    async def test_not_found(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.get_related(entry_id="nonexistent")
        assert _parse_tool_error(exc_info)["error"]["code"] == "not_found"

    @pytest.mark.anyio
    async def test_no_relations(self) -> None:
        assert await self._related(await self._note()) == []


# ---------------------------------------------------------------------------
# Semantic search integration tests (require Ollama)
# ---------------------------------------------------------------------------

_OLLAMA_URL = os.environ.get("AWARENESS_OLLAMA_URL", "http://localhost:11434")
_ollama_available: bool | None = None


def _is_ollama_available() -> bool:
    global _ollama_available
    if _ollama_available is None:
        p = OllamaEmbedding(base_url=_OLLAMA_URL)
        _ollama_available = p.is_available()
    return _ollama_available


skip_no_ollama = pytest.mark.skipif(
    "not _is_ollama_available()",
    reason="Ollama not available",
)


class TestSemanticSearchIntegration:
    """End-to-end tests with real Ollama embeddings."""

    @skip_no_ollama
    @pytest.mark.anyio
    async def test_write_and_search_round_trip(self, monkeypatch) -> None:
        """remember → semantic_search finds entry by meaning."""
        provider = OllamaEmbedding(base_url=_OLLAMA_URL)
        monkeypatch.setattr(server_mod, "_embedding_provider", provider)

        # Write two entries with different topics
        await server_mod.remember(
            source="test-rag",
            tags=["finance"],
            description="401k contribution limits increased to $23,500 for 2026",
            learned_from="test",
        )
        await server_mod.remember(
            source="test-rag",
            tags=["infra"],
            description="NAS RAID array rebuilt after replacing drive sdb",
            learned_from="test",
        )

        # Wait for background embedding threads to embed BOTH entries
        import time

        for _ in range(30):
            page = json.loads(await server_mod.semantic_search(query="retirement savings"))
            result = page["entries"]
            if len(result) >= 2:
                break
            time.sleep(0.5)
        assert len(result) >= 2
        # The finance entry should rank higher than the infra entry
        assert "401k" in result[0]["data"]["description"]
        assert result[0]["similarity"] > result[1]["similarity"]

    @pytest.mark.anyio
    async def test_every_tool_that_saves_an_entry_embeds_it(self, monkeypatch) -> None:
        """Each saved entry is sent for embedding, so search can find it by meaning (#445)."""
        from mcp_awareness.embeddings import should_embed

        sent: list[Entry] = []
        monkeypatch.setattr(server_mod, "_generate_embedding", sent.append)
        src: dict[str, Any] = {"source": "s", "tags": ["t"]}
        await server_mod.report_status(**src, metrics={"cpu": 1}, inventory=None)
        await server_mod.report_alert(
            **src, alert_id="a", level="warning", alert_type="threshold", message="m"
        )
        await server_mod.learn_pattern(**src, description="d", conditions={}, effect="e")
        await server_mod.remember(**src, description="d")
        await server_mod.remember(**src, description="d", logical_key="k")
        await server_mod.add_context(**src, description="d")
        await server_mod.remind(goal="g", **src)
        await server_mod.set_preference(key="k", value="v")
        await server_mod.register_schema(
            **src, description="d", family="schema:x", version="1", schema={"type": "object"}
        )
        await server_mod.create_record(
            **src,
            description="d",
            logical_key="r",
            schema_ref="schema:x",
            schema_version="1",
            content={},
        )
        # Text in an unsupported language also saves an alert about it.
        await server_mod.remember(**src, description="这是一个用中文写的关于家庭网络备份的笔记")
        saved = _store().get_entries(TEST_OWNER)
        assert any(e.data.get("alert_id") == "unsupported-language-zh" for e in saved)
        assert {e.id for e in sent} == {e.id for e in saved}
        # A new entry type needs a call above, unless it's never embedded.
        embeddable = {
            t
            for t in EntryType
            if should_embed(
                Entry(id="x", type=t, source="s", tags=[], created=now_utc(), expires=None, data={})
            )
        }
        assert {e.type for e in sent} == embeddable

    @pytest.mark.anyio
    async def test_update_entry_embeds_the_changed_text(self, monkeypatch) -> None:
        sent: list[Entry] = []
        monkeypatch.setattr(server_mod, "_generate_embedding", sent.append)
        saved = json.loads(await server_mod.remember(source="s", tags=["t"], description="old"))
        await server_mod.update_entry(entry_id=saved["id"], description="new")
        assert [(e.id, e.data["description"]) for e in sent][1:] == [(saved["id"], "new")]

    @skip_no_ollama
    @pytest.mark.anyio
    async def test_generate_embedding_on_write(self, monkeypatch) -> None:
        """_generate_embedding fires on remember and creates an embedding."""
        provider = OllamaEmbedding(base_url=_OLLAMA_URL)
        monkeypatch.setattr(server_mod, "_embedding_provider", provider)

        result = json.loads(
            await server_mod.remember(
                source="test-rag",
                tags=["test"],
                description="This is a test entry for embedding generation",
                learned_from="test",
            )
        )
        entry_id = result["id"]

        # Wait for background embedding thread pool to drain
        import time

        for _ in range(20):
            s = _store()
            missing = s.get_entries_without_embeddings(TEST_OWNER, "granite-embedding:278m")
            if entry_id not in [e.id for e in missing]:
                break
            time.sleep(0.5)

        # Verify embedding was created in the store
        s = _store()
        missing = s.get_entries_without_embeddings(TEST_OWNER, "granite-embedding:278m")
        missing_ids = [e.id for e in missing]
        assert entry_id not in missing_ids


# ---------------------------------------------------------------------------
# Owner context + main() coverage
# ---------------------------------------------------------------------------


def test_owner_id_returns_default(monkeypatch):
    """_owner_id() returns DEFAULT_OWNER when no contextvar is set."""
    monkeypatch.setattr(server_mod, "DEFAULT_OWNER", "test-default")
    assert server_mod._owner_id() == "test-default"


def test_owner_id_returns_contextvar():
    """_owner_id() returns contextvar value when set."""
    token = server_mod._owner_ctx.set("ctx-user")
    try:
        assert server_mod._owner_id() == "ctx-user"
    finally:
        server_mod._owner_ctx.reset(token)


def test_main_handles_keyboard_interrupt(monkeypatch):
    """main() catches KeyboardInterrupt and exits cleanly."""
    monkeypatch.setattr(server_mod, "_sync_custom_prompts", lambda **kw: None)
    monkeypatch.setattr(server_mod, "_run", _raise_keyboard_interrupt)
    # Should not raise
    server_mod.main()


def _raise_keyboard_interrupt():
    raise KeyboardInterrupt


def test_fallback_user_on_getpass_failure(monkeypatch):
    """When getpass.getuser() fails, _fallback_user resolves to 'system'."""
    import importlib

    from mcp_awareness import tools as tools_mod

    monkeypatch.setattr("getpass.getuser", lambda: (_ for _ in ()).throw(OSError("no tty")))
    monkeypatch.delenv("AWARENESS_DEFAULT_OWNER", raising=False)
    importlib.reload(server_mod)
    assert server_mod.DEFAULT_OWNER == "system"
    # Restore — reload server, then reload tools so the @mcp.tool() decorators
    # re-bind to the fresh MCPServer instance. Without this, server_mod.mcp
    # ends up with an empty tool registry and other tests that introspect it
    # (e.g., TestWriteResponseShapes::test_exemption_registry_no_stale_entries)
    # see no registered write tools and fail.
    importlib.reload(server_mod)
    importlib.reload(tools_mod)


# ---------------------------------------------------------------------------
# Date validation tests
# ---------------------------------------------------------------------------


class TestDateValidation:
    @pytest.mark.anyio
    async def test_get_alerts_malformed_since(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.get_alerts(since="not-a-date")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert body["error"]["param"] == "since"

    @pytest.mark.anyio
    async def test_get_knowledge_malformed_since(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.get_knowledge(since="not-a-date")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"

    @pytest.mark.anyio
    async def test_get_knowledge_malformed_until(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.get_knowledge(until="2026-13-45")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"

    @pytest.mark.anyio
    async def test_get_knowledge_malformed_created_after(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.get_knowledge(created_after="bad")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"

    @pytest.mark.anyio
    async def test_remind_malformed_deliver_at(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.remind(
                goal="test", source="test", tags=["test"], deliver_at="not-a-date"
            )
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"

    @pytest.mark.anyio
    async def test_get_deleted_malformed_since(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.get_deleted(since="not-a-date")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"

    @pytest.mark.anyio
    async def test_semantic_search_malformed_since(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.semantic_search(query="test", since="not-a-date")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"

    @pytest.mark.anyio
    async def test_get_knowledge_malformed_created_before(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.get_knowledge(created_before="nope")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert body["error"]["param"] == "created_before"

    @pytest.mark.anyio
    async def test_get_reads_malformed_since(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.get_reads(since="not-a-date")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert body["error"]["param"] == "since"

    @pytest.mark.anyio
    async def test_get_actions_malformed_since(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.get_actions(since="not-a-date")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert body["error"]["param"] == "since"

    @pytest.mark.anyio
    async def test_get_unread_malformed_since(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.get_unread(since="not-a-date")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert body["error"]["param"] == "since"

    @pytest.mark.anyio
    async def test_get_activity_malformed_since(self) -> None:
        with pytest.raises(ToolError) as exc_info:
            await server_mod.get_activity(since="not-a-date")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert body["error"]["param"] == "since"

    @pytest.mark.anyio
    async def test_semantic_search_malformed_since_with_provider(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Date validation in semantic_search now happens before provider check."""

        with pytest.raises(ToolError) as exc_info:
            await server_mod.semantic_search(query="test", since="not-a-date")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert body["error"]["param"] == "since"

    @pytest.mark.anyio
    async def test_semantic_search_malformed_until_with_provider(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Date validation for until in semantic_search now happens before provider check."""

        with pytest.raises(ToolError) as exc_info:
            await server_mod.semantic_search(query="test", until="2026-99-99")
        body = _parse_tool_error(exc_info)
        assert body["error"]["code"] == "invalid_parameter"
        assert body["error"]["param"] == "until"

    @pytest.mark.anyio
    async def test_get_alerts_valid_date_still_works(self) -> None:
        result = await server_mod.get_alerts(since="2026-03-30T00:00:00Z")
        parsed = json.loads(result)
        assert isinstance(parsed, dict)
        assert "entries" in parsed
        assert isinstance(parsed["entries"], list)


# ---------------------------------------------------------------------------
# MCP tool-level SQL injection tests
# ---------------------------------------------------------------------------


class TestToolLevelInjectionSafety:
    """End-to-end tests proving SQL injection via MCP tool parameters is safe."""

    @pytest.mark.anyio
    async def test_remember_with_injection_in_source(self) -> None:
        """SQL injection in source parameter is safely parameterized."""
        malicious = "'; DROP TABLE entries; --"
        result = await server_mod.remember(
            source=malicious,
            tags=["injection-test"],
            description="testing source injection",
        )
        parsed = json.loads(result)
        assert parsed["status"] == "ok"
        # Verify we can retrieve it back
        knowledge = json.loads(await server_mod.get_knowledge(source=malicious))
        assert len(knowledge["entries"]) == 1
        assert knowledge["entries"][0]["source"] == malicious

    @pytest.mark.anyio
    async def test_remember_with_injection_in_description(self) -> None:
        """SQL injection in description is stored verbatim, not executed."""
        malicious = "'; DELETE FROM entries WHERE '1'='1"
        result = await server_mod.remember(
            source="test",
            tags=["injection-test"],
            description=malicious,
        )
        parsed = json.loads(result)
        assert parsed["status"] == "ok"
        knowledge = json.loads(await server_mod.get_knowledge(tags=["injection-test"]))
        found = [e for e in knowledge["entries"] if e["data"]["description"] == malicious]
        assert len(found) == 1

    @pytest.mark.anyio
    async def test_get_knowledge_with_injection_in_tags(self) -> None:
        """SQL injection in tag filter parameter is safely parameterized."""
        malicious_tag = "test' OR '1'='1' --"
        # Create a normal entry
        await server_mod.remember(source="test", tags=["safe-tag"], description="normal entry")
        # Query with malicious tag — should return nothing, not all entries
        result = json.loads(await server_mod.get_knowledge(tags=[malicious_tag]))
        assert len(result["entries"]) == 0

    @pytest.mark.anyio
    async def test_remember_with_format_placeholders_in_fields(self) -> None:
        """Python format strings in entry fields don't break SQL composition."""
        result = await server_mod.remember(
            source="{where}",
            tags=["{order_by}", "{0}"],
            description="{limit_clause} {__class__}",
        )
        parsed = json.loads(result)
        assert parsed["status"] == "ok"
        entry_id = parsed["id"]
        knowledge = json.loads(await server_mod.get_knowledge(source="{where}"))
        found = [e for e in knowledge["entries"] if e["id"] == entry_id]
        assert len(found) == 1
        assert found[0]["source"] == "{where}"
        assert "{order_by}" in found[0]["tags"]

    @pytest.mark.anyio
    async def test_get_actions_with_injection_in_platform(self) -> None:
        """SQL injection in platform filter is safely parameterized."""
        malicious_platform = "'; DROP TABLE actions; --"
        result = json.loads(await server_mod.get_actions(platform=malicious_platform, limit=5))
        # Should return empty, not error or execute injection
        assert isinstance(result["entries"], list)

    @pytest.mark.anyio
    async def test_delete_entry_with_injection_in_tags(self) -> None:
        """SQL injection in tag-based delete is safely parameterized."""
        malicious_tag = "'; DROP TABLE entries; --"
        result = json.loads(await server_mod.delete_entry(tags=[malicious_tag], confirm=True))
        # Should succeed with 0 deleted, not execute injection
        assert result["status"] == "ok"
        assert result["trashed"] == 0


# ---------------------------------------------------------------------------
# Write-tool response-shape regression tests (#243)
# ---------------------------------------------------------------------------


class TestWriteResponseShapes:
    """Sentinel-scan regression tests for write-tool response payload echoes (#243).

    Wraps caller-supplied STRING inputs in recognizable sentinels, walks each
    write tool's response, and asserts no sentinel appears at any path that
    does not terminate at an exempt key. ``ECHO_EXEMPTIONS`` is the executable
    spec for what counts as a primary handle (allowed to round-trip) vs
    payload echo (forbidden).

    Limitation: only catches STRING echoes. If a future write tool ever
    echoes a numeric or boolean payload field, this test will not detect it.
    The current 13 write tools only echo strings; numeric inputs (TTLs,
    counts) are not echoed back. A future contributor adding an echoed
    numeric field must broaden the test machinery here.
    """

    # Per-tool exemption registry — the executable spec for what counts as
    # a handle vs payload. Add new write tools here. The completeness tests
    # below cross-check this against the MCPServer tool registry.
    ECHO_EXEMPTIONS: ClassVar[dict[str, set[str]]] = {
        "report_status": {"source"},  # upsert key
        "report_alert": {"alert_id"},  # upsert key
        "learn_pattern": set(),
        "remember": set(),  # `action` (when present) is server-derived, not exempt-listed
        "update_entry": set(),
        "suppress_alert": set(),
        "add_context": set(),
        "set_preference": {"key", "scope"},  # compound upsert key
        "delete_entry": {  # IDOR contract from #234 + bulk-mode confirmation UX
            "entry_id",
            "tags",
            "source",
            "entry_type",
        },
        "restore_entry": {"entry_id", "tags"},  # handles
        "acted_on": {"entry_id", "action"},  # handle + caller-supplied effect label
        "remind": set(),
        # "id" here means the caller-supplied entry_id (lookup target),
        # NOT a server-generated entry id like other tools' responses
        "update_intention": {"id"},
        "register_schema": set(),  # response is server-derived id + logical_key
        "create_record": set(),  # response contains only server-derived fields
    }

    # Tools registered on _srv.mcp that are NOT write tools — explicitly
    # excluded so the completeness test passes. Updating this list is the
    # only thing required when a new READ tool is added.
    _NON_WRITE_TOOLS: ClassVar[set[str]] = {
        "get_briefing",
        "get_alerts",
        "get_status",
        "get_knowledge",
        "get_suppressions",
        "get_stats",
        "get_tags",
        "get_deleted",
        "get_reads",
        "get_actions",
        "get_unread",
        "get_activity",
        "get_intentions",
        "search",
        "semantic_search",
        "backfill_embeddings",
        "get_related",
    }

    @staticmethod
    def _sentinel(sentinels: set[str], label: str) -> str:
        """Mint a unique sentinel string and register it for later scanning."""
        import uuid

        val = f"SNTL_{label}_{uuid.uuid4().hex[:8]}"
        sentinels.add(val)
        return val

    @staticmethod
    def _find_leaks(
        obj: object,
        sentinels: set[str],
        exempt_keys: set[str],
        containing_key: str | None = None,
    ) -> list[tuple[str | None, str]]:
        """Walk obj recursively; return [(containing_key, sentinel)] for
        sentinel string values whose enclosing dict key is not in exempt_keys.

        ``containing_key`` is the most recent dict key on the descent path.
        Walking into a list preserves the containing key, so a sentinel value
        inside ``response["tags"][0]`` is guarded by the ``tags`` exemption,
        not by a synthetic list-index path element.
        """
        leaks: list[tuple[str | None, str]] = []
        if isinstance(obj, str):
            if obj in sentinels and containing_key not in exempt_keys:
                leaks.append((containing_key, obj))
        elif isinstance(obj, dict):
            for k, v in obj.items():
                leaks.extend(
                    TestWriteResponseShapes._find_leaks(
                        v, sentinels, exempt_keys, containing_key=str(k)
                    )
                )
        elif isinstance(obj, list):
            for v in obj:
                # Preserve containing_key when descending into a list — the
                # exemption applies to values nested inside an exempt field.
                leaks.extend(
                    TestWriteResponseShapes._find_leaks(
                        v, sentinels, exempt_keys, containing_key=containing_key
                    )
                )
        return leaks

    async def _invoke_with_sentinels(self, tool_name: str, sentinels: set[str]) -> str:
        """Per-tool sentinel-wrapped invocation. Each branch creates whatever
        prerequisites the tool needs, sentinel-wraps every string payload field,
        and returns the raw JSON response."""
        s = self._sentinel
        if tool_name == "report_status":
            return await server_mod.report_status(
                source=s(sentinels, "source"),
                tags=[s(sentinels, "tag")],
                metrics={"cpu": 50},
            )
        if tool_name == "report_alert":
            return await server_mod.report_alert(
                source=s(sentinels, "src"),
                tags=[s(sentinels, "tag")],
                alert_id=s(sentinels, "alert_id"),
                level="warning",
                alert_type="threshold",
                message=s(sentinels, "msg"),
            )
        if tool_name == "learn_pattern":
            return await server_mod.learn_pattern(
                source=s(sentinels, "src"),
                tags=[s(sentinels, "tag")],
                description=s(sentinels, "desc"),
                effect=s(sentinels, "effect"),
            )
        if tool_name == "remember":
            return await server_mod.remember(
                source=s(sentinels, "src"),
                tags=[s(sentinels, "tag")],
                description=s(sentinels, "desc"),
            )
        if tool_name == "update_entry":
            created = await server_mod.remember(source="setup", tags=["setup"], description="setup")
            eid = json.loads(created)["id"]
            return await server_mod.update_entry(
                entry_id=eid,
                description=s(sentinels, "desc"),
                tags=[s(sentinels, "tag")],
            )
        if tool_name == "suppress_alert":
            return await server_mod.suppress_alert(
                source=s(sentinels, "src"),
                tags=[s(sentinels, "tag")],
                metric=s(sentinels, "metric"),
                reason=s(sentinels, "reason"),
            )
        if tool_name == "add_context":
            return await server_mod.add_context(
                source=s(sentinels, "src"),
                tags=[s(sentinels, "tag")],
                description=s(sentinels, "desc"),
            )
        if tool_name == "set_preference":
            return await server_mod.set_preference(
                key=s(sentinels, "key"),
                value=s(sentinels, "value"),
                scope=s(sentinels, "scope"),
            )
        if tool_name == "delete_entry":
            # Bulk dry-run mode exercises the tags exemption (echoed for
            # operator confirmation UX). The single-id mode's IDOR contract
            # is verified by existing tests in TestDeleteEntryTool.
            return await server_mod.delete_entry(tags=[s(sentinels, "tag")])
        if tool_name == "restore_entry":
            # Tags-mode restore exercises the tags exemption
            tag = s(sentinels, "tag")
            created = await server_mod.remember(source="setup", tags=[tag], description="setup")
            eid = json.loads(created)["id"]
            await server_mod.delete_entry(entry_id=eid)
            return await server_mod.restore_entry(tags=[tag])
        if tool_name == "acted_on":
            created = await server_mod.remember(source="setup", tags=["setup"], description="setup")
            eid = json.loads(created)["id"]
            return await server_mod.acted_on(
                entry_id=eid,
                action=s(sentinels, "action"),
                platform=s(sentinels, "platform"),
                detail=s(sentinels, "detail"),
                tags=[s(sentinels, "tag")],
            )
        if tool_name == "remind":
            return await server_mod.remind(
                goal=s(sentinels, "goal"),
                source=s(sentinels, "src"),
                tags=[s(sentinels, "tag")],
                constraints=s(sentinels, "constraints"),
            )
        if tool_name == "update_intention":
            created = await server_mod.remind(goal="setup", source="setup", tags=["setup"])
            eid = json.loads(created)["id"]
            # state must be a valid INTENTION_STATE — can't sentinel-wrap
            return await server_mod.update_intention(
                entry_id=eid,
                state="fired",
                reason=s(sentinels, "reason"),
            )
        if tool_name == "register_schema":
            return await server_mod.register_schema(
                source=s(sentinels, "src"),
                tags=[s(sentinels, "tag")],
                description=s(sentinels, "desc"),
                family="schema:sentinel-test",
                version="1.0.0",
                schema={"type": "object"},
            )
        if tool_name == "create_record":
            # Register a schema first (not sentinel-wrapped — it's a prerequisite)
            await server_mod.register_schema(
                source="setup",
                tags=[],
                description="setup",
                family="schema:sentinel-record-test",
                version="1.0.0",
                schema={"type": "object"},
            )
            return await server_mod.create_record(
                source=s(sentinels, "src"),
                tags=[s(sentinels, "tag")],
                description=s(sentinels, "desc"),
                logical_key="sentinel-record-key",
                schema_ref="schema:sentinel-record-test",
                schema_version="1.0.0",
                content={"key": "value"},
            )
        raise ValueError(f"Unknown tool in registry: {tool_name}")

    @pytest.mark.anyio
    @pytest.mark.parametrize("tool_name", sorted(ECHO_EXEMPTIONS.keys()))
    async def test_no_caller_input_echoed(self, tool_name: str) -> None:
        """For each write tool, no caller-supplied string appears in the
        response under a non-exempt key."""
        sentinels: set[str] = set()
        raw = await self._invoke_with_sentinels(tool_name, sentinels)
        response = json.loads(raw)
        exempt = self.ECHO_EXEMPTIONS[tool_name]
        leaks = self._find_leaks(response, sentinels, exempt)
        assert not leaks, (
            f"{tool_name} echoed caller payload at non-exempt path(s): {leaks}. "
            f"Either drop the echo or add the field name to ECHO_EXEMPTIONS"
            f"['{tool_name}'] if it is a primary handle."
        )

    def test_write_tool_registry_complete(self) -> None:
        """Every write tool registered on _srv.mcp must be in ECHO_EXEMPTIONS.

        Catches the failure mode where a new write tool is added but its
        response-shape contract is never declared.
        """
        registered = set(server_mod.mcp._tool_manager._tools.keys())
        write_tools = registered - self._NON_WRITE_TOOLS
        missing = write_tools - set(self.ECHO_EXEMPTIONS.keys())
        assert not missing, (
            f"Write tools missing from ECHO_EXEMPTIONS: {sorted(missing)}. "
            f"Add each to ECHO_EXEMPTIONS (with its exempt handles, if any) "
            f"and add a sentinel-wrapped invocation in _invoke_with_sentinels. "
            f"If the new tool is a READ tool, add it to _NON_WRITE_TOOLS instead."
        )

    def test_exemption_registry_no_stale_entries(self) -> None:
        """Every key in ECHO_EXEMPTIONS must correspond to a registered tool.

        Catches stale entries when tools are renamed or removed.
        """
        registered = set(server_mod.mcp._tool_manager._tools.keys())
        stale = set(self.ECHO_EXEMPTIONS.keys()) - registered
        assert not stale, (
            f"Stale ECHO_EXEMPTIONS entries (tool no longer registered): "
            f"{sorted(stale)}. Remove from ECHO_EXEMPTIONS and from "
            f"_invoke_with_sentinels."
        )


class TestServerHealth:
    """The server reports failures of what it depends on into Awareness (#484)."""

    @pytest.fixture
    def provider(self, monkeypatch: pytest.MonkeyPatch) -> _FakeProvider:
        provider = _FakeProvider()
        # A test above reloads the server module, which can leave another default owner.
        monkeypatch.setattr(server_mod, "DEFAULT_OWNER", TEST_OWNER)
        monkeypatch.setattr(server_mod, "_embedding_provider", provider)
        monkeypatch.setattr(server_mod._embedding_pool, "submit", lambda fn, *args: fn(*args))
        # No index check starts on its own thread; the tests that need one run it.
        monkeypatch.setattr(server_mod, "_CATCH_UP_RETRY", float("inf"))
        # conftest turns the writes off for other tests; here they run right away.
        monkeypatch.setattr(server_mod._health_pool, "submit", lambda fn, *args: fn(*args))
        return provider

    @pytest.fixture
    def writes(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
        """What the health report writes, in order: alert ids, and "status"."""
        s = _store()
        written: list[str] = []
        upsert_alert, upsert_status = s.upsert_alert, s.upsert_status

        def alert(owner: str, source: str, tags: list[str], alert_id: str, data: Any) -> Entry:
            written.append(alert_id)
            return upsert_alert(owner, source, tags, alert_id, data)

        def status(owner: str, source: str, tags: list[str], data: Any) -> Entry:
            written.append("status")
            return upsert_status(owner, source, tags, data)

        monkeypatch.setattr(s, "upsert_alert", alert)
        monkeypatch.setattr(s, "upsert_status", status)
        return written

    @staticmethod
    async def _save(description: str = "d") -> None:
        await server_mod.remember(source="s", tags=["t"], description=description, learned_from="t")

    @staticmethod
    def _alerts(owner: str = TEST_OWNER) -> list[Entry]:
        return _store().get_active_alerts(owner, source=server_mod.HEALTH_SOURCE)

    @staticmethod
    def _rows(owner: str = TEST_OWNER) -> list[Entry]:
        return _store().get_entries(owner, source=server_mod.HEALTH_SOURCE)

    @staticmethod
    def _status(owner: str = TEST_OWNER) -> dict[str, Any]:
        status = _store().get_latest_status(owner, server_mod.HEALTH_SOURCE)
        assert status is not None
        return status.data

    @pytest.mark.anyio
    async def test_outage_raises_one_alert(self, provider, writes) -> None:
        provider.up = False
        await self._save()
        [alert] = self._alerts()
        assert alert.data["alert_id"] == "embedding-provider"
        assert alert.data["level"] == "warning"
        assert alert.tags == ["awareness-server", "health"]
        assert alert.data["message"].startswith(
            "Embeddings with mock are failing (the provider is unavailable)."
        )
        assert "'it will be retried'" in alert.data["message"]
        assert self._status()["metrics"] == {"embeddings": "failing"}
        assert "ttl_sec" not in self._status()  # an idle server isn't stale
        briefing = json.loads(await server_mod.get_briefing())
        assert briefing["attention_needed"]
        assert briefing["sources"][server_mod.HEALTH_SOURCE]["status"] == "warning"

    @pytest.mark.anyio
    async def test_alert_names_the_new_cause(self, provider, writes) -> None:
        """An outage whose cause changes updates its alert at once, and only once."""
        provider.up = False
        await self._save()
        exc = server_mod._ProviderBroken(f"{server_mod._SAVING_FAILS}: X")
        exc.__cause__ = RuntimeError("x")
        writes.clear()
        for _ in range(2):
            server_mod._health_failed("embeddings", exc)
        assert writes == ["embedding-provider", "status"]
        [alert] = self._alerts()
        assert server_mod._SAVE_REFUSED in alert.data["message"]
        assert "the provider is unavailable" not in alert.data["message"]

    @pytest.mark.anyio
    async def test_repeated_failures_write_nothing(self, provider, writes) -> None:
        provider.up = False
        for i in range(5):
            await self._save(f"n{i}")
        server_mod._query_retry_at = 0.0  # let a search find the outage too
        await server_mod.search(query="q")
        assert writes == ["embedding-provider", "status"]
        assert len(self._rows()) == 2

    @pytest.mark.anyio
    async def test_recovery_resolves_the_alert(self, provider, writes) -> None:
        provider.up = False
        await self._save()
        provider.up = True
        await self._save()
        assert self._alerts() == []
        [alert] = [e for e in self._rows() if e.type == EntryType.ALERT]
        assert alert.data["resolved"] is True
        assert self._status()["metrics"] == {"embeddings": "ok"}
        assert writes == ["embedding-provider", "status", "embedding-provider", "status"]
        await self._save()
        await server_mod.search(query="q")
        assert len(writes) == 4  # working is news only once

    @pytest.mark.anyio
    async def test_search_finds_an_outage(self, provider, writes) -> None:
        provider.up = False
        await server_mod.search(query="q")
        [alert] = self._alerts()
        assert "the provider is unavailable" in alert.data["message"]

    @pytest.mark.anyio
    async def test_first_success_ends_an_earlier_process_alert(self, provider, writes) -> None:
        data = {"alert_id": "embedding-provider", "level": "warning", "alert_type": "structural",
                "message": "m", "resolved": False}  # fmt: skip
        _store().upsert_alert(TEST_OWNER, server_mod.HEALTH_SOURCE, [], "embedding-provider", data)
        writes.clear()
        await self._save()
        assert self._alerts() == []
        assert writes == ["embedding-provider", "status"]

    @pytest.mark.anyio
    async def test_first_success_without_an_alert_writes_only_the_status(
        self, provider, writes
    ) -> None:
        await self._save()
        assert writes == ["status"]
        assert self._status()["metrics"] == {"embeddings": "ok"}

    @pytest.mark.anyio
    async def test_failing_write_goes_no_further(
        self, provider, writes, monkeypatch, caplog
    ) -> None:
        """It's tried again at the next failure or success a minute or more later, not at
        every one."""
        clock = [1000.0]
        monkeypatch.setattr(server_mod, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        s = _store()
        upsert_alert = s.upsert_alert

        def boom(*args: Any) -> Any:
            raise psycopg.OperationalError("db down")

        monkeypatch.setattr(s, "upsert_alert", boom)
        provider.up = False
        await self._save()
        page = json.loads(await server_mod.search(query="q"))
        assert "degraded" in page
        await self._save()
        assert caplog.text.count("own health couldn't be recorded") == 1  # no retry per request
        monkeypatch.setattr(s, "upsert_alert", upsert_alert)
        clock[0] += server_mod._HEALTH_RETRY - 1
        await self._save()
        assert self._alerts() == []
        clock[0] += 1
        await self._save()
        [alert] = self._alerts()
        assert alert.data["alert_id"] == "embedding-provider"
        await self._save()
        assert writes == ["embedding-provider", "status"]

    @pytest.mark.anyio
    async def test_failed_resolve_is_tried_again(self, provider, writes, monkeypatch) -> None:
        clock = [1000.0]
        monkeypatch.setattr(server_mod, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        provider.up = False
        await self._save()
        provider.up = True
        s = _store()
        get_active = s.get_active_alerts

        def boom(*args: Any, **kwargs: Any) -> Any:
            raise psycopg.OperationalError("db down")

        monkeypatch.setattr(s, "get_active_alerts", boom)
        await self._save()
        monkeypatch.setattr(s, "get_active_alerts", get_active)
        await self._save()
        assert len(self._alerts()) == 1  # within the retry wait
        clock[0] += server_mod._HEALTH_RETRY
        await self._save()
        assert self._alerts() == []

    @pytest.mark.anyio
    async def test_reraised_when_another_process_resolves_it(
        self, provider, writes, monkeypatch
    ) -> None:
        """Process B finds embeddings working while process A's still fail."""
        clock = [1000.0]
        monkeypatch.setattr(server_mod, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        names = ("_health", "_index_failing", "_health_unwritten", "_health_reassert_at")
        a = {n: getattr(server_mod, n) for n in names}
        provider.up = False
        await self._save()  # A raises the alert
        for n in names:
            monkeypatch.setattr(server_mod, n, type(a[n])())
        monkeypatch.setattr(server_mod, "_health_seed", None)
        provider.up = True
        await self._save()  # B resolves it
        assert self._alerts() == []
        for n in names:
            monkeypatch.setattr(server_mod, n, a[n])
        provider.up = False
        writes.clear()
        clock[0] += server_mod._HEALTH_STATUS_INTERVAL - 1
        await self._save()  # A, within the interval: nothing
        assert writes == []
        clock[0] += 1
        await self._save()  # A raises it again
        assert [x.data["alert_id"] for x in self._alerts()] == ["embedding-provider"]
        assert self._status()["metrics"]["embeddings"] == "failing"
        assert writes == ["embedding-provider", "status"]

    def test_exit_hook_cancels_queued_writes(self, monkeypatch) -> None:
        """The exit hook shuts the pool down and cancels writes not yet started."""
        import concurrent.futures

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        gate = threading.Event()
        pool.submit(gate.wait, 10)
        queued = pool.submit(lambda: None)
        monkeypatch.setattr(server_mod, "_health_pool", pool)
        server_mod._drop_queued_health_writes()
        gate.set()
        assert queued.cancelled()
        pool.shutdown()

    def test_shutdown_drops_the_write(self, provider, monkeypatch) -> None:
        def closed(*args: Any) -> Any:
            raise RuntimeError("cannot schedule new futures after shutdown")

        monkeypatch.setattr(server_mod._health_pool, "submit", closed)
        server_mod._health_failed("embeddings", RuntimeError("x"))  # doesn't raise
        assert server_mod._health["embeddings"]["state"] == "failing"

    @pytest.mark.anyio
    async def test_goes_to_the_default_owner(self, provider, writes, monkeypatch) -> None:
        operator, caller = "health-operator", "health-caller"
        monkeypatch.setattr(server_mod, "DEFAULT_OWNER", operator)
        token = server_mod._owner_ctx.set(caller)
        try:
            provider.up = False
            await self._save()
            assert [a.data["alert_id"] for a in self._alerts(operator)] == ["embedding-provider"]
            assert self._rows(caller) == []
        finally:
            server_mod._owner_ctx.reset(token)
            _store().clear(operator)
            _store().clear(caller)

    @pytest.mark.anyio
    async def test_writes_are_not_embedded(self, provider, writes, monkeypatch) -> None:
        """Embedding them could fail, and report the failure again."""
        provider.up = False
        submitted: list[Any] = []
        monkeypatch.setattr(server_mod._embedding_pool, "submit", lambda *a: submitted.append(a))
        server_mod._health_failed("embeddings", RuntimeError("x"))
        assert writes == ["embedding-provider", "status"]
        assert submitted == []

    def test_index_check_failure_and_recovery(self, provider, writes, monkeypatch) -> None:
        clock = [1000.0]
        monkeypatch.setattr(server_mod, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        # Embeddings already work, so embedding what the check writes is no news.
        server_mod._health["embeddings"] = {"state": "ok", "since": "earlier"}
        s = _store()
        find = s.get_entries_without_embeddings

        def boom(*args: Any, **kwargs: Any) -> Any:
            raise psycopg.OperationalError("secret-host refused")

        monkeypatch.setattr(s, "get_entries_without_embeddings", boom)
        server_mod._run_catch_up(TEST_OWNER)
        [alert] = self._alerts()
        assert alert.data["alert_id"] == "search-index-check"
        assert "(OperationalError)" in alert.data["message"]
        assert "secret-host" not in json.dumps(alert.data)
        server_mod._run_catch_up(TEST_OWNER)
        assert writes == ["search-index-check", "status"]

        monkeypatch.setattr(s, "get_entries_without_embeddings", find)
        server_mod._run_catch_up(TEST_OWNER)
        assert self._alerts() == []
        assert self._status()["metrics"]["index_check"] == "ok"
        checked = self._status()["metrics"]["last_index_check"]
        assert writes[2:] == ["search-index-check", "status"]

        server_mod._run_catch_up(TEST_OWNER)  # within the interval: nothing new to say
        assert len(writes) == 4
        clock[0] += server_mod._HEALTH_STATUS_INTERVAL
        server_mod._run_catch_up(TEST_OWNER)
        assert writes[4:] == ["status"]
        assert self._status()["metrics"]["last_index_check"] >= checked

    def test_provider_failing_in_the_check_is_the_embeddings_alert(self, provider, writes) -> None:
        provider.up = False
        _store().add(
            TEST_OWNER,
            Entry(id=make_id(), type=EntryType.NOTE, source="s", tags=[], created=now_utc(),
                  expires=None, data={"description": "d"}),
        )  # fmt: skip
        server_mod._run_catch_up(TEST_OWNER)
        assert [a.data["alert_id"] for a in self._alerts()] == ["embedding-provider"]

    def test_failure_reason_has_no_exception_text(self) -> None:
        reason = server_mod._failure_reason
        broken = server_mod._ProviderBroken
        try:
            try:
                raise urllib.error.URLError("host.internal:11434 refused")
            except urllib.error.URLError as exc:
                raise broken("URLError: host.internal:11434 refused") from exc
        except broken as wrapped:
            assert reason(wrapped) == "URLError"
        try:
            try:
                raise psycopg.OperationalError("db.internal")
            except psycopg.OperationalError as exc:
                raise broken(f"{server_mod._SAVING_FAILS}: OperationalError: db.internal") from exc
        except broken as wrapped:
            assert reason(wrapped) == "the database won't save embeddings: OperationalError"
        assert reason(broken("mock is unavailable")) == "the provider is unavailable"
        assert reason(TimeoutError("slow")) == "TimeoutError"

    @pytest.mark.parametrize("fails_first", [True, False])
    def test_writes_keep_the_order_of_the_changes(
        self, provider, writes, monkeypatch, fails_first
    ) -> None:
        """A change's write is queued before that of a change after it on another thread."""
        queued: list[tuple[Any, ...]] = []
        first, release = threading.Event(), threading.Event()

        def gated_submit(fn: Any, *args: Any) -> None:
            if not first.is_set():
                first.set()
                assert release.wait(timeout=10)
            queued.append((fn, *args))

        monkeypatch.setattr(server_mod._health_pool, "submit", gated_submit)
        fail = (server_mod._health_failed, ("embeddings", RuntimeError("x")))
        work = (server_mod._health_ok, ("embeddings",))
        if not fails_first:
            server_mod._health["embeddings"] = {"state": "failing", "since": "t", "error": "E"}
        changes = [fail, work] if fails_first else [work, fail]
        earlier, later = (threading.Thread(target=fn, args=args) for fn, args in changes)
        earlier.start()
        assert first.wait(timeout=10)
        later.start()
        later.join(timeout=0.3)  # it waits for the earlier change's write to be queued
        release.set()
        earlier.join(timeout=10)
        later.join(timeout=10)
        for fn, *args in queued:
            fn(*args)
        expected = [] if fails_first else ["embedding-provider"]
        assert [a.data["alert_id"] for a in self._alerts()] == expected
        assert self._status()["metrics"] == {"embeddings": "ok" if fails_first else "failing"}

    def test_embeddings_turned_off_end_earlier_alerts(self, provider, writes, monkeypatch) -> None:
        for alert_id in ("embedding-provider", "search-index-check"):
            data = {"alert_id": alert_id, "level": "warning", "alert_type": "structural",
                    "message": "m", "resolved": False}  # fmt: skip
            _store().upsert_alert(TEST_OWNER, server_mod.HEALTH_SOURCE, [], alert_id, data)
        monkeypatch.setattr(server_mod, "_embedding_provider", NullEmbedding())
        server_mod._health_startup()
        assert self._alerts() == []
        assert self._status()["metrics"] == {"embeddings": "disabled", "index_check": "disabled"}

    def test_embeddings_turned_on_write_nothing_at_startup(self, provider, writes) -> None:
        server_mod._health_startup()
        assert writes == []

    def test_main_checks_health_at_startup(self, monkeypatch) -> None:
        started: list[bool] = []
        monkeypatch.setattr(server_mod, "_sync_custom_prompts", lambda **_: None)
        monkeypatch.setattr(server_mod, "_health_startup", lambda: started.append(True))
        monkeypatch.setattr(server_mod, "_run", lambda: None)
        server_mod.main()
        assert started == [True]

    def test_database_errors_in_an_embed_are_not_an_embeddings_outage(
        self, provider, writes, monkeypatch, caplog
    ) -> None:
        def timeout(*args: Any, **kwargs: object) -> Any:
            raise psycopg_pool.PoolTimeout("couldn't get a connection")

        monkeypatch.setattr(_store(), "get_entry_by_id", timeout)
        server_mod._do_embed(TEST_OWNER, "any")
        assert "it will be retried (couldn't get a connection)" in caplog.text
        assert writes == []
        assert "embeddings" not in server_mod._health

    def test_index_check_alert_ends_when_every_owner_passes(
        self, provider, writes, monkeypatch
    ) -> None:
        server_mod._health["embeddings"] = {"state": "ok", "since": "earlier"}
        s = _store()
        find = s.get_entries_without_embeddings

        def fails_for_a(owner: str, *args: Any, **kwargs: Any) -> Any:
            if owner == "owner-a":
                raise psycopg.OperationalError("db down")
            return find(owner, *args, **kwargs)

        monkeypatch.setattr(s, "get_entries_without_embeddings", fails_for_a)
        server_mod._run_catch_up("owner-a")
        server_mod._run_catch_up("owner-b")
        assert [a.data["alert_id"] for a in self._alerts()] == ["search-index-check"]
        monkeypatch.setattr(s, "get_entries_without_embeddings", find)
        server_mod._run_catch_up("owner-a")
        assert self._alerts() == []

    @pytest.mark.anyio
    async def test_search_timing_out_after_an_outage(self, provider, writes, monkeypatch) -> None:
        release = threading.Event()

        def slow_embed(texts: list[str]) -> list[list[float]]:
            release.wait(timeout=30)
            return [[1.0] + [0.0] * 767 for _ in texts]

        monkeypatch.setattr(provider, "embed", slow_embed)
        monkeypatch.setattr(tools_mod, "QUERY_EMBEDDING_TIMEOUT", 0.2)
        server_mod._health["embeddings"] = {"state": "ok", "since": "earlier"}
        server_mod._query_retry_at = 1.0  # an outage is under way, and its wait is over
        try:
            await server_mod.search(query="q")
        finally:
            release.set()
        [alert] = self._alerts()
        assert "(TimeoutError)" in alert.data["message"]

    def test_status_keeps_what_an_earlier_process_reported(self, provider, writes) -> None:
        earlier = {
            "metrics": {"embeddings": "ok", "index_check": "failing", "last_index_check": "t0"},
            "inventory": {"index_check": {"state": "failing", "since": "t0", "error": "E"}},
        }
        _store().upsert_status(TEST_OWNER, server_mod.HEALTH_SOURCE, [], earlier)
        server_mod._health_failed("embeddings", RuntimeError("x"))
        status = self._status()
        assert status["metrics"] == {
            "embeddings": "failing", "index_check": "failing", "last_index_check": "t0"
        }  # fmt: skip
        assert status["inventory"]["index_check"]["error"] == "E"
        assert status["inventory"]["embeddings"]["error"] == "RuntimeError"


class TestReplySize:
    """What a reply leaves out, because an agent pays for every character of it."""

    @pytest.mark.anyio
    async def test_a_page_has_a_largest_size(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """So that a few calls can't use up the server's memory (#561)."""
        monkeypatch.setattr("mcp_awareness.helpers.MAX_QUERY_LIMIT", 2)
        monkeypatch.setattr("mcp_awareness.tools.MAX_QUERY_LIMIT", 2)
        for i in range(3):
            await server_mod.remember(source="s", tags=[], description=str(i), learned_from="t")
        page = json.loads(await server_mod.get_knowledge(source="s", limit=20000))
        assert (len(page["entries"]), page["limit"], page["has_more"]) == (2, 2, True)
        rest = json.loads(await server_mod.get_knowledge(source="s", limit=20000, offset=2))
        assert (len(rest["entries"]), rest["has_more"]) == (1, False)
        for i in range(3):
            await server_mod.remind(source="s", tags=[], goal=str(i), learned_from="t")
        rest = json.loads(await server_mod.get_intentions(limit=20000, offset=2))
        assert (len(rest["entries"]), rest["offset"], rest["has_more"]) == (1, 2, False)
        for wrong in ({"limit": -1}, {"offset": -1}):
            with pytest.raises(ToolError, match="must be non-negative"):
                await server_mod.get_intentions(**wrong)
        for read in (server_mod.get_intentions, server_mod.get_unread):
            page = json.loads(await read(limit=20000))
            assert (len(page["entries"]), page["limit"], page["has_more"]) == (2, 2, True)

    @pytest.mark.anyio
    async def test_old_versions_only_when_asked_for(self) -> None:
        """An often-updated note once made a search reply of 129,000 characters (#598)."""
        first = json.loads(await server_mod.remember(source="s", tags=["t"], description="old one"))
        await server_mod.update_entry(entry_id=first["id"], description="new one")
        entry = server_mod.store.get_entry_by_id(server_mod._owner_id(), first["id"])
        assert entry is not None and "changelog" in entry.data
        assert "changelog" not in entry.to_dict()["data"]
        assert "changelog" in entry.data  # only the copy lost it

        asked = json.loads(await server_mod.remind(goal="water plants", source="s", tags=["t"]))
        await server_mod.update_intention(entry_id=asked["id"], state="active", reason="now")
        pointer = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="s",
            tags=[],
            created=now_utc(),
            expires=None,
            data={"description": "points at it", "related_ids": [first["id"]]},
        )
        server_mod.store.add(server_mod._owner_id(), pointer)
        found = {
            "get_related": await server_mod.get_related(entry_id=pointer.id),
            "search": await server_mod.search(query="new one"),
            "get_intentions": await server_mod.get_intentions(),
            "get_knowledge": await server_mod.get_knowledge(tags=["t"]),
        }
        await server_mod.delete_entry(entry_id=first["id"])
        found["get_deleted"] = await server_mod.get_deleted()
        assert "old one" in await server_mod.get_deleted(include_history="true")
        with pytest.raises(ToolError, match="include_history"):  # get_knowledge's third value
            await server_mod.get_deleted(include_history="only")
        await server_mod.restore_entry(entry_id=first["id"])
        for name, reply in found.items():
            expected = asked["id"] if name == "get_intentions" else first["id"]
            assert expected in reply and "changelog" not in reply, name
        history = await server_mod.get_knowledge(tags=["t"], include_history="true")
        assert "old one" in history
        # The way to an intention's history that the tools describe.
        history = await server_mod.get_knowledge(entry_type="intention", include_history="true")
        assert asked["id"] in history and "changelog" in history

    @pytest.mark.anyio
    async def test_no_spacing(self) -> None:
        text = "Zoë — 東京, می‌خواهم"
        made = await server_mod.remember(source="s", tags=["t"], description=text)
        full = await server_mod.get_knowledge(tags=["t"])
        for reply in (made, full, await server_mod.get_knowledge(tags=["t"], mode="list")):
            assert "\n" not in reply and '": ' not in reply
        assert text in full
        with pytest.raises(ToolError) as refused:
            await server_mod.get_status(source="Zoë")
        assert "Zoë" in str(refused.value) and '": ' not in str(refused.value)

    def test_one_way_to_make_a_reply(self) -> None:
        for name in ("tools", "resources"):
            code = (Path(server_mod.__file__).parent / f"{name}.py").read_text()
            assert "json.dumps" not in code and "indent=" not in code

    @pytest.mark.parametrize(
        "char",
        "\u115f\u1160\u17b4\uffa0\U0001bca0\U0001d173\U0001d17a"
        "\x7f\x85\x9b\x9f\xad\u061c\u180e\u200b\u200e\u200f\u2028\u2029\u202a\u202e\u2060\u2066"
        "\u2069\u206f\u3164\ufeff\ufff9\ufffb\ud800\udfff\U000e0001\U000e0041\U000e0100\U000e01ef",
    )
    def test_characters_that_stay_escaped(self, char: str) -> None:
        reply = to_reply({"text": f"a{char}b"})
        assert reply.isascii() and "\\u" in reply
        assert json.loads(reply) == {"text": f"a{char}b"}

    def test_characters_ordinary_text_needs(self) -> None:
        assert to_reply("نمی‌خواهم 👩‍💻 ❤️") == '"نمی‌خواهم 👩‍💻 ❤️"'

    @pytest.mark.anyio
    async def test_json_content_can_be_searched(self) -> None:
        """A client's JSON content arrives parsed, and was stored as \\uXXXX."""
        kept = {"city": "東京", "broken": "\ud800"}
        made = await server_mod.remember(source="s", tags=["t"], description="a", content=kept)
        entry_id = json.loads(made)["id"]
        for city in ("東京", "大阪"):
            kept["city"] = city
            await server_mod.update_entry(entry_id=entry_id, content=kept)
            entry = server_mod.store.get_entry_by_id(server_mod._owner_id(), entry_id)
            assert entry is not None and city in entry.data["content"]
            assert json.loads(entry.data["content"]) == kept
