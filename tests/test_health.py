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

"""/health's live checks (#485): the database, the embedding provider, time limits."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import psycopg_pool
import pytest

from mcp_awareness import server as server_mod
from mcp_awareness.embeddings import NullEmbedding, OllamaEmbedding
from mcp_awareness.health import Probe, check_components
from mcp_awareness.middleware import HealthMiddleware, SecretPathMiddleware
from mcp_awareness.postgres_store import PostgresStore


def _probe(result: bool, name: str = "c") -> Probe:
    return Probe(name, lambda: result, ttl=0.0)


def _dead_url() -> str:
    """An http URL nothing listens on."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return f"http://127.0.0.1:{port}"


class _Abort(BaseException):
    """Kills a check's thread the way SystemExit would."""


class _Hang:
    """A check that blocks until released, counting how often it was started."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.calls = 0

    def __call__(self) -> bool:
        self.calls += 1
        self.release.wait(30)
        return True


# ---------------------------------------------------------------------------
# Probe
# ---------------------------------------------------------------------------


class TestProbe:
    @pytest.mark.anyio
    async def test_true_is_ok(self) -> None:
        assert await _probe(True).ok(1.0) is True

    @pytest.mark.anyio
    async def test_false_is_failing(self) -> None:
        assert await _probe(False).ok(1.0) is False

    @pytest.mark.anyio
    async def test_raising_is_failing(self) -> None:
        def broken() -> bool:
            raise RuntimeError("boom")

        assert await Probe("c", broken, ttl=0.0).ok(1.0) is False

    @pytest.mark.anyio
    async def test_hung_check_returns_within_limit(self) -> None:
        hang = _Hang()
        try:
            started = time.monotonic()
            assert await Probe("c", hang, ttl=0.0).ok(0.3) is False
            assert time.monotonic() - started < 1.0
        finally:
            hang.release.set()

    @pytest.mark.anyio
    async def test_hung_check_is_not_started_again(self) -> None:
        """Polling while a check hangs waits for that run: one thread, one connection."""
        hang = _Hang()
        probe = Probe("c", hang, ttl=0.0, abandon_after=60.0)
        try:
            for _ in range(3):
                assert await probe.ok(0.1) is False
            assert hang.calls == 1
        finally:
            hang.release.set()

    @pytest.mark.anyio
    async def test_late_result_is_used(self) -> None:
        """A run that outlasted one request's limit answers the next request."""
        hang = _Hang()
        probe = Probe("c", hang, ttl=60.0)
        assert await probe.ok(0.1) is False
        hang.release.set()
        assert await probe.ok(1.0) is True
        assert hang.calls == 1

    @pytest.mark.anyio
    async def test_result_is_cached_for_ttl(self) -> None:
        calls: list[int] = []

        def check() -> bool:
            calls.append(1)
            return True

        probe = Probe("c", check, ttl=60.0)
        assert await probe.ok(1.0) and await probe.ok(1.0)
        assert len(calls) == 1

    @pytest.mark.anyio
    async def test_runs_again_after_ttl(self) -> None:
        results = [False, True]
        probe = Probe("c", lambda: results.pop(0), ttl=0.05, max_stale=0.0)
        assert await probe.ok(1.0) is False
        time.sleep(0.1)
        assert await probe.ok(1.0) is True

    @pytest.mark.anyio
    async def test_waiting_on_a_hung_check_adds_no_callbacks(self) -> None:
        """Requests that give up on a hung run don't each leave a callback on it."""
        hang = _Hang()
        probe = Probe("c", hang, ttl=60.0, abandon_after=60.0)
        try:
            for _ in range(50):
                assert await probe.ok(0.001) is False
            assert probe._running is not None
            assert len(probe._running._done_callbacks) <= 1  # type: ignore[attr-defined]
            assert hang.calls == 1
        finally:
            hang.release.set()
        # The shared wait still gets the late result.
        assert await probe.ok(1.0) is True

    @pytest.mark.anyio
    async def test_base_exception_ends_the_run(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A check killed by a BaseException fails, and the next request runs it again."""
        died: list[Any] = []
        monkeypatch.setattr(threading, "excepthook", died.append)
        results: list[bool] = []

        def check() -> bool:
            if not results:
                results.append(True)
                raise _Abort
            return True

        probe = Probe("c", check, ttl=0.0)
        assert await probe.ok(1.0) is False
        assert await probe.ok(1.0) is True
        deadline = time.monotonic() + 2.0
        while not died and time.monotonic() < deadline:  # the hook runs after the run ends
            time.sleep(0.01)
        assert died[0].exc_type is _Abort

    @pytest.mark.anyio
    async def test_slow_recheck_answers_with_last_result(self) -> None:
        """While a slow re-check runs, the last result answers, within max_stale."""
        hang = _Hang()
        calls: list[int] = []

        def check() -> bool:
            calls.append(1)
            if len(calls) > 1:
                return hang()
            return True

        probe = Probe("c", check, ttl=0.05, max_stale=30.0)
        assert await probe.ok(1.0) is True
        time.sleep(0.1)
        try:
            started = time.monotonic()
            assert await probe.ok(1.0) is True
            assert await probe.ok(1.0) is True
            assert time.monotonic() - started < 0.5
            assert len(calls) == 2  # one re-check, still running
        finally:
            hang.release.set()

    @pytest.mark.anyio
    async def test_result_past_max_stale_waits(self) -> None:
        """A last result older than max_stale isn't used: the request waits, then fails."""
        hang = _Hang()
        calls: list[int] = []

        def check() -> bool:
            calls.append(1)
            if len(calls) > 1:
                return hang()
            return True

        probe = Probe("c", check, ttl=0.05, max_stale=0.1)
        assert await probe.ok(1.0) is True
        time.sleep(0.15)
        try:
            assert await probe.ok(0.2) is False
        finally:
            hang.release.set()

    @pytest.mark.anyio
    async def test_stuck_run_is_abandoned(self) -> None:
        """A run stuck past abandon_after (a dead connection) gives way to a fresh one."""
        stuck = _Hang()
        calls: list[int] = []

        def check() -> bool:
            calls.append(1)
            if len(calls) == 1:
                stuck()
                return False  # the dead connection's late answer
            return True

        probe = Probe("c", check, ttl=60.0, abandon_after=0.1)
        try:
            assert await probe.ok(0.05) is False
            time.sleep(0.15)
            assert await probe.ok(1.0) is True  # a fresh run, back to working
            assert len(calls) == 2
        finally:
            stuck.release.set()
        # The abandoned run's late failure doesn't replace the fresh run's success.
        abandoned = probe._abandoned
        assert abandoned is not None
        assert abandoned.result(timeout=2.0) is False
        assert await probe.ok(1.0) is True

    @pytest.mark.anyio
    async def test_one_abandoned_run_at_a_time(self) -> None:
        """While an abandoned run is still stuck, a stuck replacement isn't abandoned too."""
        hang = _Hang()
        probe = Probe("c", hang, ttl=0.0, abandon_after=0.05)
        try:
            for _ in range(4):
                assert await probe.ok(0.01) is False
                time.sleep(0.08)
            assert hang.calls == 2  # the first, abandoned, and its replacement
        finally:
            hang.release.set()

    def test_abandon_after_defaults_to_ten_times_the_limit(self) -> None:
        hang = _Hang()
        probe = Probe("c", hang, ttl=0.0)
        try:
            assert asyncio.run(probe.ok(0.01)) is False
            time.sleep(0.15)  # past 10 x 0.01 s
            asyncio.run(probe.ok(0.01))
            assert hang.calls == 2
        finally:
            hang.release.set()

    def test_run_shared_across_event_loops(self) -> None:
        """A run started under one event loop is waited on from another one."""
        hang = _Hang()
        probe = Probe("c", hang, ttl=60.0, abandon_after=60.0)
        assert asyncio.run(probe.ok(0.05)) is False
        threading.Timer(0.2, hang.release.set).start()
        assert asyncio.run(probe.ok(2.0)) is True
        assert hang.calls == 1

    @pytest.mark.anyio
    async def test_logs_one_line_per_outage(self, caplog: pytest.LogCaptureFixture) -> None:
        """WARNING when it starts failing, with the class only; INFO when it's back."""
        results: list[Any] = [
            RuntimeError("db at secret-host.internal"),
            RuntimeError("again"),
            False,
            True,
            True,
            ValueError("x"),
        ]

        def check() -> bool:
            r = results.pop(0)
            if isinstance(r, Exception):
                raise r
            return bool(r)

        probe = Probe("outage-log", check, ttl=0.0, max_stale=0.0)
        with caplog.at_level(logging.INFO, logger="mcp_awareness.health"):
            for _ in range(6):
                await probe.ok(1.0)
        # Only this probe's: a check an earlier test left hanging can log late.
        lines = [
            (r.levelname, r.getMessage()) for r in caplog.records if "outage-log" in r.getMessage()
        ]
        assert lines == [
            ("WARNING", "Health check: outage-log is failing (RuntimeError)"),
            ("INFO", "Health check: outage-log is working again"),
            ("WARNING", "Health check: outage-log is failing (ValueError)"),
        ]
        assert "secret-host" not in caplog.text

    @pytest.mark.anyio
    async def test_logs_timeout_and_stuck(self, caplog: pytest.LogCaptureFixture) -> None:
        hang = _Hang()
        probe = Probe("stuck-log", hang, ttl=0.0, abandon_after=0.05)
        try:
            with caplog.at_level(logging.INFO, logger="mcp_awareness.health"):
                await probe.ok(0.01)
                await probe.ok(0.01)  # still failing: no second line
                time.sleep(0.08)
                await probe.ok(0.01)  # abandoned
        finally:
            hang.release.set()
        warnings = [
            r.getMessage()
            for r in caplog.records
            if r.levelname == "WARNING" and "stuck-log" in r.getMessage()
        ]
        assert warnings == [
            "Health check: stuck-log is failing (took longer than 0.01 s)",
            "Health check: stuck-log has been stuck for more than 0.05 s; starting another",
        ]

    def test_check_runs_on_a_daemon_thread(self) -> None:
        """So a check that hangs can't hold up exit."""
        probe = Probe("c", lambda: threading.current_thread().daemon, ttl=0.0)
        assert asyncio.run(probe.ok(1.0)) is True

    def test_max_stale_defaults_to_twice_ttl(self) -> None:
        assert Probe("c", lambda: True, ttl=30.0)._max_stale == 60.0


# ---------------------------------------------------------------------------
# check_components: the states
# ---------------------------------------------------------------------------


class TestCheckComponents:
    @pytest.mark.anyio
    async def test_all_ok(self) -> None:
        code, body = await check_components(_probe(True), _probe(True))
        assert code == 200
        assert body == {"status": "ok", "components": {"database": "ok", "embeddings": "ok"}}

    @pytest.mark.anyio
    async def test_embeddings_down_is_degraded(self) -> None:
        code, body = await check_components(_probe(True), _probe(False))
        assert code == 200
        assert body == {
            "status": "degraded",
            "components": {"database": "ok", "embeddings": "failing"},
        }

    @pytest.mark.anyio
    async def test_embeddings_failing_in_use_is_degraded(self) -> None:
        """The provider answers, but embedding has been failing (#484's state)."""
        code, body = await check_components(_probe(True), _probe(True), lambda: True)
        assert code == 200
        assert body["status"] == "degraded"
        assert body["components"]["embeddings"] == "failing"

    @pytest.mark.anyio
    async def test_database_down_is_503(self) -> None:
        code, body = await check_components(_probe(False), _probe(True))
        assert code == 503
        assert body == {
            "status": "failing",
            "components": {"database": "failing", "embeddings": "ok"},
        }

    @pytest.mark.anyio
    async def test_everything_down_is_503(self) -> None:
        code, body = await check_components(_probe(False), _probe(False))
        assert code == 503
        assert body["components"] == {"database": "failing", "embeddings": "failing"}

    @pytest.mark.anyio
    async def test_embeddings_disabled_is_ok(self) -> None:
        code, body = await check_components(_probe(True), None)
        assert code == 200
        assert body == {
            "status": "ok",
            "components": {"database": "ok", "embeddings": "disabled"},
        }

    @pytest.mark.anyio
    async def test_checks_run_at_once_within_one_limit(self) -> None:
        db, emb = _Hang(), _Hang()
        try:
            started = time.monotonic()
            code, _ = await check_components(
                Probe("database", db, ttl=0.0), Probe("embeddings", emb, ttl=0.0), timeout=0.3
            )
            assert code == 503
            assert time.monotonic() - started < 0.55
        finally:
            db.release.set()
            emb.release.set()


# ---------------------------------------------------------------------------
# The server's /health, with a real Postgres
# ---------------------------------------------------------------------------

_SECRETS = (
    "10.20.30.40",
    "db-host.internal",
    "hunter2",
    "leaky-host.invalid",
    "secret-model-xyz",
)


class _Provider:
    """An embedding provider that answers, and embeds unless told not to."""

    model_name = "m"
    dimensions = 3

    def __init__(self, works: bool = True) -> None:
        self.works = works
        self.embedded: list[list[str]] = []

    def is_available(self) -> bool:
        return True

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.embedded.append(texts)
        if not self.works:
            raise RuntimeError("model fails")
        return [[0.1, 0.2, 0.3] for _ in texts]


class _BrokenStore:
    """A store whose database answers with an error that names hosts and passwords."""

    def ping(self, timeout: float) -> None:
        raise psycopg.OperationalError(
            'connection to server at "db-host.internal" (10.20.30.40) failed: '
            "password authentication failed for user hunter2"
        )


class _HungStore:
    def __init__(self) -> None:
        self.hang = _Hang()

    def ping(self, timeout: float) -> None:
        self.hang()


class _NoStore:
    """Any use of the store fails the test: liveness must never touch it."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"liveness touched the store ({name})")


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """The server module with fresh probes (no cached results) and embeddings off."""
    monkeypatch.setattr(
        server_mod, "_database_probe", Probe("database", server_mod._ping_database, ttl=1.0)
    )
    monkeypatch.setattr(
        server_mod,
        "_embeddings_probe",
        Probe("embeddings", server_mod._embeddings_available, ttl=30.0),
    )
    monkeypatch.setattr(server_mod, "_embedding_provider", NullEmbedding())
    monkeypatch.setattr(server_mod, "_oauth_proxy", None)
    yield server_mod


@pytest.fixture
def live_store(
    server: Any, pg_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[PostgresStore]:
    s = PostgresStore(pg_dsn, min_pool=1, max_pool=1)
    monkeypatch.setattr(server, "store", s)
    yield s
    s._pool.close()


async def _get(
    app: Any, path: str, token: str | None = None
) -> tuple[int, dict[str, Any], dict[bytes, bytes]]:
    status = 0
    body = b""
    headers: dict[bytes, bytes] = {}

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b""}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status, body, headers
        if message["type"] == "http.response.start":
            status = message["status"]
            headers = dict(message.get("headers", []))
        elif message["type"] == "http.response.body":
            body += message.get("body", b"")

    headers_in = [(b"authorization", f"Bearer {token}".encode())] if token else []
    await app({"type": "http", "path": path, "method": "GET", "headers": headers_in}, receive, send)
    return status, json.loads(body), headers


async def _unused_app(scope: Any, receive: Any, send: Any) -> None:
    raise AssertionError("health paths must not reach the MCP app")


class TestServerHealth:
    @pytest.mark.anyio
    async def test_ok_with_embeddings_disabled(self, server: Any, live_store: Any) -> None:
        status, body, headers = await _get(
            HealthMiddleware(_unused_app, server._health_check), "/health"
        )
        assert status == 200
        assert body["status"] == "ok"
        assert body["components"] == {"database": "ok", "embeddings": "disabled"}
        # The fields the reply had before #485 are still there.
        assert body["transport"] == server.TRANSPORT
        assert "uptime_sec" in body and "timestamp" in body
        assert headers[b"cache-control"] == b"no-store"

    @pytest.mark.anyio
    async def test_ok_with_embeddings_available(
        self, server: Any, live_store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = OllamaEmbedding(base_url=_dead_url(), model="m")
        monkeypatch.setattr(provider, "is_available", lambda: True)
        monkeypatch.setattr(server, "_embedding_provider", provider)
        code, body = await server._health_check()
        assert code == 200
        assert body["status"] == "ok"
        assert body["components"] == {"database": "ok", "embeddings": "ok"}

    @pytest.mark.anyio
    async def test_dead_embedding_provider_is_degraded(
        self, server: Any, live_store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            server, "_embedding_provider", OllamaEmbedding(base_url=_dead_url(), model="m")
        )
        code, body = await server._health_check()
        assert code == 200
        assert body["status"] == "degraded"
        assert body["components"] == {"database": "ok", "embeddings": "failing"}

    @pytest.mark.anyio
    async def test_remembered_embedding_failure_is_degraded(
        self, server: Any, live_store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = OllamaEmbedding(base_url=_dead_url(), model="m")
        monkeypatch.setattr(provider, "is_available", lambda: True)
        monkeypatch.setattr(server, "_embedding_provider", provider)
        monkeypatch.setitem(server._health, "embeddings", {"state": "failing"})
        code, body = await server._health_check()
        assert (code, body["status"]) == (200, "degraded")

    @pytest.mark.anyio
    async def test_provider_back_after_outage_ends_it(
        self, server: Any, live_store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The provider answers again after an outage: one tiny embed ends the outage."""
        provider = _Provider()
        recovered: list[int] = []
        monkeypatch.setattr(server, "_embedding_provider", provider)
        monkeypatch.setitem(server._health, "embeddings", {"state": "failing", "error": "X"})

        def recover(expected: Any = None) -> bool:
            assert expected is server._health["embeddings"]  # the state read before the embed
            recovered.append(1)
            server._health["embeddings"] = {"state": "ok"}
            return True

        monkeypatch.setattr(server, "_embedding_recovered", recover)
        code, body = await server._health_check()
        assert (code, body["status"], body["components"]["embeddings"]) == (200, "ok", "ok")
        assert provider.embedded == [["test"]]
        assert recovered == [1]

    @pytest.mark.anyio
    async def test_recovery_ends_the_real_outage(
        self, server: Any, live_store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Through the real _embedding_recovered: the health state goes back to ok."""
        monkeypatch.setattr(server, "_embedding_provider", _Provider())
        monkeypatch.setitem(server._health, "embeddings", {"state": "failing", "error": "X"})
        monkeypatch.setattr(server, "_embedding_down", True)
        code, body = await server._health_check()
        assert (code, body["status"]) == (200, "ok")
        assert server._health["embeddings"]["state"] == "ok"
        assert server._embedding_down is False

    @pytest.mark.anyio
    async def test_provider_answers_but_cant_embed_stays_degraded(
        self, server: Any, live_store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = _Provider(works=False)
        monkeypatch.setattr(server, "_embedding_provider", provider)
        monkeypatch.setitem(server._health, "embeddings", {"state": "failing", "error": "X"})
        code, body = await server._health_check()
        assert (code, body["status"]) == (200, "degraded")
        assert server._health["embeddings"]["state"] == "failing"

    @pytest.mark.anyio
    async def test_saving_outage_isnt_ended_by_an_embed(
        self, server: Any, live_store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An outage in saving embeddings is the database's: an embed can't prove it over."""
        provider = _Provider()
        monkeypatch.setattr(server, "_embedding_provider", provider)
        error = f"{server._SAVE_REFUSED}: OperationalError"
        monkeypatch.setitem(server._health, "embeddings", {"state": "failing", "error": error})
        code, body = await server._health_check()
        assert (code, body["status"]) == (200, "degraded")
        assert provider.embedded == []

    @pytest.mark.anyio
    async def test_no_embed_when_nothing_failed(
        self, server: Any, live_store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = _Provider()
        monkeypatch.setattr(server, "_embedding_provider", provider)
        code, body = await server._health_check()
        assert (code, body["status"]) == (200, "ok")
        assert provider.embedded == []

    @pytest.mark.anyio
    async def test_saving_outage_after_provider_outage_isnt_ended(
        self,
        server: Any,
        live_store: Any,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Provider down, then back but saving fails: the embed can't end that outage."""
        monkeypatch.setattr(server, "_embedding_provider", _Provider())
        monkeypatch.setattr(server, "_embedding_down", False)
        server._embedding_outage("o", "embedding failed", server._ProviderBroken("refused"))
        since = server._health["embeddings"]["since"]
        try:
            raise server._ProviderBroken(f"{server._SAVING_FAILS}: X") from RuntimeError("x")
        except server._ProviderBroken as exc:
            server._embedding_outage("o", "saving failed", exc)
        state = server._health["embeddings"]
        assert state["error"].startswith(server._SAVE_REFUSED)
        assert state["since"] == since  # the same outage
        with caplog.at_level(logging.INFO):
            code, body = await server._health_check()
        assert (code, body["status"]) == (200, "degraded")
        assert server._health["embeddings"]["state"] == "failing"
        assert server._embedding_down is True
        assert "Embeddings are working again" not in caplog.text

    @pytest.mark.anyio
    async def test_failure_during_the_recovery_embed_stands(
        self, server: Any, live_store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A failure recorded while the probe embeds isn't overwritten by its success."""

        class _Racing(_Provider):
            def embed(self, texts: list[str]) -> list[list[float]]:
                exc = server._ProviderBroken(f"{server._SAVING_FAILS}: X")
                exc.__cause__ = RuntimeError("x")
                server._health_failed("embeddings", exc)  # saving fails meanwhile
                return super().embed(texts)

        monkeypatch.setattr(server, "_embedding_provider", _Racing())
        monkeypatch.setattr(server, "_embedding_down", True)
        monkeypatch.setitem(
            server._health, "embeddings", {"state": "failing", "since": "t", "error": "X"}
        )
        code, body = await server._health_check()
        assert (code, body["status"]) == (200, "degraded")
        state = server._health["embeddings"]
        assert state["state"] == "failing"
        assert state["error"].startswith(server._SAVE_REFUSED)
        assert server._embedding_down is True

    def test_same_failure_again_keeps_the_state(self, server: Any) -> None:
        exc = server._ProviderBroken("refused")
        server._health_failed("embeddings", exc)
        first = server._health["embeddings"]
        server._health_failed("embeddings", server._ProviderBroken("refused again"))
        assert server._health["embeddings"] is first

    @pytest.mark.anyio
    async def test_closed_pool_is_503(self, server: Any, live_store: PostgresStore) -> None:
        live_store._pool.close()
        code, body = await server._health_check()
        assert code == 503
        assert body["status"] == "failing"
        assert body["components"]["database"] == "failing"

    @pytest.mark.anyio
    async def test_exhausted_pool_answers_within_limit(
        self, server: Any, live_store: PostgresStore
    ) -> None:
        """Every connection is taken: the check gives up instead of queueing."""
        with live_store._pool.connection():
            started = time.monotonic()
            code, body = await server._health_check()
            elapsed = time.monotonic() - started
        assert code == 503
        assert body["components"]["database"] == "failing"
        assert elapsed < server.HEALTH_TIMEOUT + 1.0

    def test_ping_gives_up_on_exhausted_pool(self, live_store: PostgresStore) -> None:
        """ping waits its own timeout for a connection, not the pool's 30 s default."""
        live_store.ping(1.0)
        with live_store._pool.connection():
            started = time.monotonic()
            with pytest.raises(psycopg_pool.PoolTimeout):
                live_store.ping(0.3)
            assert time.monotonic() - started < 2.0

    @pytest.mark.anyio
    async def test_hung_database_answers_within_limit(
        self, server: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        hung = _HungStore()
        monkeypatch.setattr(server, "store", hung)
        try:
            started = time.monotonic()
            code, body = await server._health_check()
            elapsed = time.monotonic() - started
        finally:
            hung.hang.release.set()
        assert code == 503
        assert body["components"]["database"] == "failing"
        assert elapsed < server.HEALTH_TIMEOUT + 1.0

    @pytest.mark.anyio
    async def test_reply_names_no_detail(
        self, server: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No error text, host, user, password or model in the reply."""
        monkeypatch.setattr(server, "store", _BrokenStore())
        monkeypatch.setattr(
            server,
            "_embedding_provider",
            OllamaEmbedding(base_url="http://leaky-host.invalid:11434", model="secret-model-xyz"),
        )
        status, body, _ = await _get(HealthMiddleware(_unused_app, server._health_check), "/health")
        assert status == 503
        text = json.dumps(body)
        for secret in _SECRETS:
            assert secret not in text
        assert set(body) == {"status", "components", "uptime_sec", "timestamp", "transport"}
        assert set(body["components"].values()) <= {"ok", "failing", "disabled"}

    @pytest.mark.anyio
    async def test_liveness_never_touches_the_store(
        self, server: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(server, "store", _NoStore())

        def no_provider() -> Any:
            raise AssertionError("liveness touched the embedding provider")

        monkeypatch.setattr(server, "_get_embedding_provider", no_provider)
        for app, path in (
            (HealthMiddleware(_unused_app, server._health_check), "/livez"),
            (SecretPathMiddleware(_unused_app, "/s3cret", server._health_check), "/s3cret/livez"),
        ):
            status, body, headers = await _get(app, path)
            assert status == 200
            assert body == {"status": "ok"}
            assert headers[b"cache-control"] == b"no-store"

    @pytest.mark.anyio
    async def test_secret_path_health_checks_live(self, server: Any, live_store: Any) -> None:
        app = SecretPathMiddleware(_unused_app, "/s3cret", server._health_check)
        status, body, _ = await _get(app, "/s3cret/health")
        assert status == 200
        assert body["components"]["database"] == "ok"
        live_store._pool.close()
        server._database_probe = Probe("database", server._ping_database, ttl=0.0)
        status, body, _ = await _get(app, "/s3cret/health")
        assert status == 503


# ---------------------------------------------------------------------------
# The OAuth proxy's counts stay off /<mount>/health when sign-in is on
# ---------------------------------------------------------------------------


_SIGNING_SECRET = "test" * 10  # long enough for HS256


def _token(secret: str = _SIGNING_SECRET, expired: bool = False) -> str:
    import jwt

    now = datetime.now(UTC)
    exp = now - timedelta(hours=1) if expired else now + timedelta(hours=1)
    return jwt.encode(
        {"sub": "alice", "iat": now - timedelta(hours=2), "exp": exp}, secret, "HS256"
    )


def _built_app(monkeypatch: pytest.MonkeyPatch, mount: str, auth: bool) -> Any:
    from unittest.mock import MagicMock, patch

    monkeypatch.setattr(server_mod, "TRANSPORT", "streamable-http")
    monkeypatch.setattr(server_mod, "MOUNT_PATH", mount)
    monkeypatch.setattr(server_mod, "AUTH_REQUIRED", auth)
    monkeypatch.setattr(server_mod, "JWT_SECRET", _SIGNING_SECRET)
    monkeypatch.setattr(server_mod, "JWT_ALGORITHM", "HS256")
    monkeypatch.setattr(server_mod, "OAUTH_ISSUER", "")
    monkeypatch.setattr(server_mod.mcp, "streamable_http_app", lambda **_: MagicMock())
    captured: list[Any] = []

    def fake_config(app: Any, **kwargs: Any) -> MagicMock:
        captured.append(app)
        return MagicMock()

    with patch("uvicorn.Config", side_effect=fake_config), patch("anyio.run"):
        server_mod._run()
    return captured[0]


class TestProxyStatsExposure:
    @pytest.fixture
    def proxy(self, server: Any, live_store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        stats = {"enabled": True, "completed_flows": 3}
        monkeypatch.setattr(
            server, "_oauth_proxy", type("P", (), {"health_stats": lambda self: stats})()
        )

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("mount", "auth", "path", "shown"),
        [
            ("/s3cret", True, "/s3cret/health", False),  # newly public: no counts
            ("/s3cret", False, "/s3cret/health", True),  # public before, as before
            ("", True, "/health", True),  # root /health: as on main
            ("", False, "/health", True),
        ],
    )
    async def test_oauth_proxy_block(
        self,
        proxy: None,
        monkeypatch: pytest.MonkeyPatch,
        mount: str,
        auth: bool,
        path: str,
        shown: bool,
    ) -> None:
        app = _built_app(monkeypatch, mount, auth)
        status, body, _ = await _get(app, path)
        assert status == 200
        assert body["components"]["database"] == "ok"
        assert ("oauth_proxy" in body) is shown

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("token", "shown"),
        [
            (_token(), True),  # signed in: sees the counts, as before #485
            (_token(secret="another-secret-long-enough-for-hs256!"), False),  # bad signature
            (_token(expired=True), False),
            ("not-a-jwt", False),
        ],
    )
    async def test_token_on_mount_health(
        self, proxy: None, monkeypatch: pytest.MonkeyPatch, token: str, shown: bool
    ) -> None:
        """A token /<mount>/health accepts shows the counts; any other never gets a 401."""
        app = _built_app(monkeypatch, "/s3cret", True)
        status, body, _ = await _get(app, "/s3cret/health", token)
        assert status == 200
        assert body["components"]["database"] == "ok"
        assert ("oauth_proxy" in body) is shown

    @pytest.mark.anyio
    async def test_invalid_token_with_database_down_is_503(
        self, proxy: None, monkeypatch: pytest.MonkeyPatch, server: Any, live_store: PostgresStore
    ) -> None:
        app = _built_app(monkeypatch, "/s3cret", True)
        live_store._pool.close()
        status, body, _ = await _get(app, "/s3cret/health", "not-a-jwt")
        assert status == 503
        assert "oauth_proxy" not in body
        # A valid token still sees the counts, with the 503.
        monkeypatch.setattr(
            server, "_database_probe", Probe("database", server._ping_database, 0.0)
        )
        status, body, _ = await _get(app, "/s3cret/health", _token())
        assert status == 503
        assert "oauth_proxy" in body

    @pytest.mark.anyio
    async def test_token_with_hung_database_answers_in_time(
        self, server: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A signed-in poll with the database hung gets its 503 within the limit."""
        hung = _HungStore()
        monkeypatch.setattr(server, "store", hung)
        monkeypatch.setattr(
            server, "_oauth_proxy", type("P", (), {"health_stats": lambda self: {}})()
        )
        app = _built_app(monkeypatch, "/s3cret", True)
        try:
            started = time.monotonic()
            status, body, _ = await _get(app, "/s3cret/health", _token())
            elapsed = time.monotonic() - started
        finally:
            hung.hang.release.set()
        assert status == 503
        assert "oauth_proxy" in body
        assert elapsed < server.HEALTH_TIMEOUT + 1.0
