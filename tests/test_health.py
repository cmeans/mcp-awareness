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

import json
import socket
import threading
import time
from collections.abc import Iterator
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
        probe = Probe("c", hang, ttl=0.0)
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
        probe = Probe("c", hang, ttl=60.0)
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


async def _get(app: Any, path: str) -> tuple[int, dict[str, Any], dict[bytes, bytes]]:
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

    await app({"type": "http", "path": path, "method": "GET", "headers": []}, receive, send)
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


def _built_app(monkeypatch: pytest.MonkeyPatch, mount: str, auth: bool) -> Any:
    from unittest.mock import MagicMock, patch

    monkeypatch.setattr(server_mod, "TRANSPORT", "streamable-http")
    monkeypatch.setattr(server_mod, "MOUNT_PATH", mount)
    monkeypatch.setattr(server_mod, "AUTH_REQUIRED", auth)
    monkeypatch.setattr(server_mod, "JWT_SECRET", "test-secret-key-long-enough-for-hs256")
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
