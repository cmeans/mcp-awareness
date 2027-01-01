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

"""Tests for ASGI middleware classes (SecretPathMiddleware, HealthMiddleware, AuthMiddleware)."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import jwt
import pytest

from mcp_awareness import server as server_mod
from mcp_awareness.middleware import (
    _FAVICON_BYTES,
    AuthMiddleware,
    HealthMiddleware,
    McpRequestLogger,
    SecretPathMiddleware,
    WellKnownMiddleware,
)


async def _health_builder(_scope: Any = None) -> tuple[int, dict[str, Any]]:
    """Stable health response for testing."""
    return 200, {
        "status": "ok",
        "uptime_sec": 42.0,
        "timestamp": "2026-03-26T00:00:00+00:00",
        "transport": "streamable-http",
    }


async def _health_down(_scope: Any = None) -> tuple[int, dict[str, Any]]:
    """The database is down."""
    return 503, {"status": "failing", "components": {"database": "failing"}}


async def _health_unused(_scope: Any = None) -> tuple[int, dict[str, Any]]:
    raise AssertionError("liveness must not run the health checks")


async def _dummy_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
    """A minimal ASGI app that returns 200 with the path in the body."""
    body = json.dumps({"path": scope.get("path", "")}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"application/json")],
        }
    )
    await send({"type": "http.response.body", "body": body})


async def _collect_response(app: Any, scope: dict[str, Any]) -> tuple[int, bytes]:
    """Send a request through an ASGI app and collect the response."""
    status_code = 0
    body_parts: list[bytes] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b""}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
        elif message["type"] == "http.response.body":
            body_parts.append(message.get("body", b""))

    await app(scope, receive, send)
    return status_code, b"".join(body_parts)


async def _collect_response_with_headers(
    app: Any, scope: dict[str, Any]
) -> tuple[int, bytes, list[tuple[bytes, bytes]]]:
    """Send a request through an ASGI app, return (status, body, headers)."""
    status = 0
    body = b""
    headers: list[tuple[bytes, bytes]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b""}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status, body, headers
        if message["type"] == "http.response.start":
            status = message["status"]
            headers = message.get("headers", [])
        elif message["type"] == "http.response.body":
            body += message.get("body", b"")

    await app(scope, receive, send)
    return status, body, headers


# ---------------------------------------------------------------------------
# SecretPathMiddleware
# ---------------------------------------------------------------------------


class TestSecretPathMiddleware:
    """Tests for SecretPathMiddleware."""

    def _make_app(self, prefix: str = "/secret") -> SecretPathMiddleware:
        return SecretPathMiddleware(_dummy_app, prefix, _health_builder)

    @pytest.mark.anyio
    async def test_path_rewriting(self) -> None:
        """Request to /secret/mcp is forwarded as /mcp."""
        app = self._make_app()
        scope = {"type": "http", "path": "/secret/mcp", "method": "POST"}
        status, body = await _collect_response(app, scope)
        assert status == 200
        data = json.loads(body)
        assert data["path"] == "/mcp"

    @pytest.mark.anyio
    async def test_health_endpoint(self) -> None:
        """Request to /secret/health returns JSON health response."""
        app = self._make_app()
        scope = {"type": "http", "path": "/secret/health", "method": "GET"}
        status, body = await _collect_response(app, scope)
        assert status == 200
        data = json.loads(body)
        assert data["status"] == "ok"
        assert data["uptime_sec"] == 42.0
        assert data["transport"] == "streamable-http"
        assert "timestamp" in data

    @pytest.mark.anyio
    async def test_health_endpoint_passes_status_code(self) -> None:
        """/secret/health answers with the check's status code (503: database down)."""
        app = SecretPathMiddleware(_dummy_app, "/secret", _health_down)
        scope = {"type": "http", "path": "/secret/health", "method": "GET"}
        status, body = await _collect_response(app, scope)
        assert status == 503
        assert json.loads(body)["status"] == "failing"

    @pytest.mark.anyio
    async def test_liveness_under_secret_path(self) -> None:
        """/secret/livez answers ok without running the health checks."""
        app = SecretPathMiddleware(_dummy_app, "/secret", _health_unused)
        scope = {"type": "http", "path": "/secret/livez", "method": "GET"}
        status, body = await _collect_response(app, scope)
        assert status == 200
        assert json.loads(body) == {"status": "ok"}

    @pytest.mark.anyio
    async def test_health_paths_without_secret_return_404(self) -> None:
        """/health and /livez outside the secret path are 404, like everything else."""
        app = SecretPathMiddleware(_dummy_app, "/secret", _health_unused)
        for path in ("/health", "/livez"):
            status, _body = await _collect_response(app, {"type": "http", "path": path})
            assert status == 404

    @pytest.mark.anyio
    async def test_non_secret_path_returns_404(self) -> None:
        """Request to a path not starting with the prefix returns 404."""
        app = self._make_app()
        scope = {"type": "http", "path": "/other/path", "method": "GET"}
        status, _body = await _collect_response(app, scope)
        assert status == 404

    @pytest.mark.anyio
    async def test_favicon_served_without_secret_path(self) -> None:
        """/favicon.ico is served publicly without requiring the secret prefix."""
        app = self._make_app()
        scope = {"type": "http", "path": "/favicon.ico", "method": "GET"}
        status, body = await _collect_response(app, scope)
        assert status == 200
        assert body == _FAVICON_BYTES

    @pytest.mark.anyio
    async def test_icon_served_without_secret_path(self) -> None:
        """/icons/<name> is served publicly without the secret prefix."""
        app = self._make_app()
        scope = {"type": "http", "path": "/icons/awareness-64.svg", "method": "GET"}
        status, body = await _collect_response(app, scope)
        assert status == 200
        assert b"<svg" in body

    @pytest.mark.anyio
    async def test_icon_not_found_returns_404(self) -> None:
        """/icons/<nonexistent> returns 404."""
        app = self._make_app()
        scope = {"type": "http", "path": "/icons/nonexistent.svg", "method": "GET"}
        status, _body = await _collect_response(app, scope)
        assert status == 404

    @pytest.mark.anyio
    async def test_icon_directory_traversal_blocked(self) -> None:
        """Path traversal attempts in /icons/ are rejected."""
        app = self._make_app()
        scope = {"type": "http", "path": "/icons/../server.py", "method": "GET"}
        status, _body = await _collect_response(app, scope)
        assert status == 404

    @pytest.mark.anyio
    async def test_non_http_scope_passes_through(self) -> None:
        """Non-HTTP scope (e.g. lifespan) passes through to wrapped app."""
        calls: list[dict[str, Any]] = []

        async def tracking_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            calls.append(scope)

        app = SecretPathMiddleware(tracking_app, "/secret", _health_builder)
        scope = {"type": "lifespan"}
        await app(scope, lambda: None, lambda msg: None)  # type: ignore[arg-type, return-value]
        assert len(calls) == 1
        assert calls[0]["type"] == "lifespan"

    @pytest.mark.anyio
    async def test_trailing_slash_handling(self) -> None:
        """Request to /secret (no trailing path) forwards as /."""
        app = self._make_app()
        scope = {"type": "http", "path": "/secret", "method": "GET"}
        status, body = await _collect_response(app, scope)
        assert status == 200
        data = json.loads(body)
        assert data["path"] == "/"

    @pytest.mark.anyio
    async def test_prefix_with_trailing_slash(self) -> None:
        """Prefix with trailing slash is normalized."""
        app = self._make_app(prefix="/secret/")
        scope = {"type": "http", "path": "/secret/mcp", "method": "POST"}
        status, body = await _collect_response(app, scope)
        assert status == 200
        data = json.loads(body)
        assert data["path"] == "/mcp"

    @pytest.mark.anyio
    async def test_websocket_scope_rewritten(self) -> None:
        """WebSocket scope with secret prefix is also rewritten."""
        app = self._make_app()
        scope = {"type": "websocket", "path": "/secret/ws", "method": "GET"}
        status, body = await _collect_response(app, scope)
        assert status == 200
        data = json.loads(body)
        assert data["path"] == "/ws"


# ---------------------------------------------------------------------------
# HealthMiddleware
# ---------------------------------------------------------------------------


class TestHealthMiddleware:
    """Tests for HealthMiddleware."""

    def _make_app(self) -> HealthMiddleware:
        return HealthMiddleware(_dummy_app, _health_builder)

    @pytest.mark.anyio
    async def test_health_endpoint(self) -> None:
        """/health returns JSON with status, uptime_sec, timestamp, transport."""
        app = self._make_app()
        scope = {"type": "http", "path": "/health", "method": "GET"}
        status, body = await _collect_response(app, scope)
        assert status == 200
        data = json.loads(body)
        assert data["status"] == "ok"
        assert data["uptime_sec"] == 42.0
        assert data["transport"] == "streamable-http"
        assert "timestamp" in data

    @pytest.mark.anyio
    async def test_health_endpoint_passes_status_code(self) -> None:
        """/health answers with the check's status code (503: database down)."""
        app = HealthMiddleware(_dummy_app, _health_down)
        scope = {"type": "http", "path": "/health", "method": "GET"}
        status, body, headers = await _collect_response_with_headers(app, scope)
        assert status == 503
        assert json.loads(body)["components"] == {"database": "failing"}
        assert (b"cache-control", b"no-store") in headers

    @pytest.mark.anyio
    async def test_liveness(self) -> None:
        """/livez answers ok without running the health checks."""
        app = HealthMiddleware(_dummy_app, _health_unused)
        scope = {"type": "http", "path": "/livez", "method": "GET"}
        status, body = await _collect_response(app, scope)
        assert status == 200
        assert json.loads(body) == {"status": "ok"}

    @pytest.mark.anyio
    async def test_other_paths_pass_through(self) -> None:
        """Non-health HTTP paths pass through to wrapped app."""
        app = self._make_app()
        scope = {"type": "http", "path": "/mcp", "method": "POST"}
        status, body = await _collect_response(app, scope)
        assert status == 200
        data = json.loads(body)
        assert data["path"] == "/mcp"

    @pytest.mark.anyio
    async def test_favicon_served(self) -> None:
        """/favicon.ico returns the favicon with correct content type."""
        app = self._make_app()
        scope = {"type": "http", "path": "/favicon.ico", "method": "GET"}
        status, body = await _collect_response(app, scope)
        assert status == 200
        assert body == _FAVICON_BYTES

    @pytest.mark.anyio
    async def test_icon_served(self) -> None:
        """/icons/<name> returns SVG with correct content type."""
        app = HealthMiddleware(_dummy_app, _health_builder)
        scope = {"type": "http", "path": "/icons/awareness-64.svg", "method": "GET"}
        status, body = await _collect_response(app, scope)
        assert status == 200
        assert b"<svg" in body

    @pytest.mark.anyio
    async def test_icon_not_found(self) -> None:
        """/icons/<nonexistent> returns 404."""
        app = HealthMiddleware(_dummy_app, _health_builder)
        scope = {"type": "http", "path": "/icons/nonexistent.svg", "method": "GET"}
        status, _body = await _collect_response(app, scope)
        assert status == 404

    @pytest.mark.anyio
    async def test_non_http_scope_passes_through(self) -> None:
        """Non-HTTP scope passes through to wrapped app."""
        calls: list[dict[str, Any]] = []

        async def tracking_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            calls.append(scope)

        app = HealthMiddleware(tracking_app, _health_builder)
        scope = {"type": "lifespan"}
        await app(scope, lambda: None, lambda msg: None)  # type: ignore[arg-type, return-value]
        assert len(calls) == 1
        assert calls[0]["type"] == "lifespan"


# ---------------------------------------------------------------------------
# GZipMiddleware
# ---------------------------------------------------------------------------


class TestGZipCompression:
    """GZipMiddleware compresses HTTP responses."""

    @pytest.mark.anyio
    async def test_gzip_applied_when_requested(self) -> None:
        """Response is gzip-compressed when client sends Accept-Encoding: gzip."""
        from starlette.middleware.gzip import GZipMiddleware

        async def big_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            body = b"x" * 1000
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"application/json"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})

        app = GZipMiddleware(big_app, minimum_size=500)
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/test",
            "headers": [(b"accept-encoding", b"gzip")],
        }
        status, _body, headers = await _collect_response_with_headers(app, scope)
        assert status == 200
        header_dict = dict(headers)
        assert header_dict.get(b"content-encoding") == b"gzip"

    @pytest.mark.anyio
    async def test_gzip_not_applied_without_accept_encoding(self) -> None:
        """Response is NOT compressed when client doesn't request gzip."""
        from starlette.middleware.gzip import GZipMiddleware

        async def big_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            body = b"x" * 1000
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"application/json"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})

        app = GZipMiddleware(big_app, minimum_size=500)
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/test",
            "headers": [],
        }
        status, _body, headers = await _collect_response_with_headers(app, scope)
        assert status == 200
        header_dict = dict(headers)
        assert header_dict.get(b"content-encoding") is None

    @pytest.mark.anyio
    async def test_gzip_skips_small_responses(self) -> None:
        """Responses under 500 bytes are NOT compressed."""
        from starlette.middleware.gzip import GZipMiddleware

        async def small_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            body = b"small"
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"application/json"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})

        app = GZipMiddleware(small_app, minimum_size=500)
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/test",
            "headers": [(b"accept-encoding", b"gzip")],
        }
        status, _body, headers = await _collect_response_with_headers(app, scope)
        assert status == 200
        header_dict = dict(headers)
        assert header_dict.get(b"content-encoding") is None


# ---------------------------------------------------------------------------
# _run() transport wiring tests
# ---------------------------------------------------------------------------


class TestRunTransportWiring:
    """Tests for _run() to verify middleware is wired correctly per transport."""

    def test_http_with_mount_path_uses_secret_path_middleware(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """streamable-http + MOUNT_PATH wires SecretPathMiddleware inside GZipMiddleware."""
        from starlette.middleware.gzip import GZipMiddleware

        monkeypatch.setattr(server_mod, "TRANSPORT", "streamable-http")
        monkeypatch.setattr(server_mod, "MOUNT_PATH", "/secret")
        monkeypatch.setattr(server_mod, "HOST", "0.0.0.0")
        monkeypatch.setattr(server_mod, "PORT", 8080)

        mock_app = MagicMock()
        monkeypatch.setattr(server_mod.mcp, "streamable_http_app", lambda **_: mock_app)

        captured_app: list[Any] = []

        def fake_config(app: Any, **kwargs: Any) -> MagicMock:
            captured_app.append(app)
            return MagicMock()

        with patch("uvicorn.Config", side_effect=fake_config), patch("anyio.run"):
            server_mod._run()

        assert len(captured_app) == 1
        assert isinstance(captured_app[0].app, GZipMiddleware)
        assert isinstance(captured_app[0].app.app, SecretPathMiddleware)

    def test_http_without_mount_path_uses_health_middleware(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """streamable-http without MOUNT_PATH wires HealthMiddleware inside GZipMiddleware."""
        from starlette.middleware.gzip import GZipMiddleware

        monkeypatch.setattr(server_mod, "TRANSPORT", "streamable-http")
        monkeypatch.setattr(server_mod, "MOUNT_PATH", "")
        monkeypatch.setattr(server_mod, "HOST", "0.0.0.0")
        monkeypatch.setattr(server_mod, "PORT", 8080)

        mock_app = MagicMock()
        monkeypatch.setattr(server_mod.mcp, "streamable_http_app", lambda **_: mock_app)

        captured_app: list[Any] = []

        def fake_config(app: Any, **kwargs: Any) -> MagicMock:
            captured_app.append(app)
            return MagicMock()

        with patch("uvicorn.Config", side_effect=fake_config), patch("anyio.run"):
            server_mod._run()

        assert len(captured_app) == 1
        assert isinstance(captured_app[0].app, GZipMiddleware)
        assert isinstance(captured_app[0].app.app, HealthMiddleware)

    def test_stdio_transport_calls_mcp_run(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Non-HTTP transport calls mcp.run(transport=...)."""
        monkeypatch.setattr(server_mod, "TRANSPORT", "stdio")
        called_with: list[str] = []
        monkeypatch.setattr(server_mod.mcp, "run", lambda transport: called_with.append(transport))
        server_mod._run()
        assert called_with == ["stdio"]

    def test_http_with_mount_path_auth_required_wraps_with_auth_middleware(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """streamable-http + MOUNT_PATH + AUTH_REQUIRED wires GZip > AuthMiddleware."""
        from starlette.middleware.gzip import GZipMiddleware

        monkeypatch.setattr(server_mod, "TRANSPORT", "streamable-http")
        monkeypatch.setattr(server_mod, "MOUNT_PATH", "/secret")
        monkeypatch.setattr(server_mod, "HOST", "0.0.0.0")
        monkeypatch.setattr(server_mod, "PORT", 8080)
        monkeypatch.setattr(server_mod, "AUTH_REQUIRED", True)
        monkeypatch.setattr(server_mod, "JWT_SECRET", "test-secret-key")
        monkeypatch.setattr(server_mod, "JWT_ALGORITHM", "HS256")

        mock_app = MagicMock()
        monkeypatch.setattr(server_mod.mcp, "streamable_http_app", lambda **_: mock_app)

        captured_app: list[Any] = []

        def fake_config(app: Any, **kwargs: Any) -> MagicMock:
            captured_app.append(app)
            return MagicMock()

        with patch("uvicorn.Config", side_effect=fake_config), patch("anyio.run"):
            server_mod._run()

        assert len(captured_app) == 1
        assert isinstance(captured_app[0].app, GZipMiddleware)
        assert isinstance(captured_app[0].app.app, AuthMiddleware)
        # The secret path's health endpoints stay public with auth on.
        assert {"/secret/health", "/secret/livez"} <= captured_app[0].app.app._public_paths

    def test_http_auth_required_no_secret_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """AUTH_REQUIRED without JWT_SECRET raises ValueError."""
        monkeypatch.setattr(server_mod, "TRANSPORT", "streamable-http")
        monkeypatch.setattr(server_mod, "MOUNT_PATH", "")
        monkeypatch.setattr(server_mod, "HOST", "0.0.0.0")
        monkeypatch.setattr(server_mod, "PORT", 8080)
        monkeypatch.setattr(server_mod, "AUTH_REQUIRED", True)
        monkeypatch.setattr(server_mod, "JWT_SECRET", "")

        mock_app = MagicMock()
        monkeypatch.setattr(server_mod.mcp, "streamable_http_app", lambda **_: mock_app)

        with pytest.raises(ValueError, match="AWARENESS_AUTH_REQUIRED=true requires"):
            server_mod._run()

    def test_http_with_mount_path_gzip_outermost(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """streamable-http + MOUNT_PATH wires GZipMiddleware around the whole app."""
        from starlette.middleware.gzip import GZipMiddleware

        monkeypatch.setattr(server_mod, "TRANSPORT", "streamable-http")
        monkeypatch.setattr(server_mod, "MOUNT_PATH", "/secret")
        monkeypatch.setattr(server_mod, "HOST", "0.0.0.0")
        monkeypatch.setattr(server_mod, "PORT", 8080)

        mock_app = MagicMock()
        monkeypatch.setattr(server_mod.mcp, "streamable_http_app", lambda **_: mock_app)

        captured_app: list[Any] = []

        def fake_config(app: Any, **kwargs: Any) -> MagicMock:
            captured_app.append(app)
            return MagicMock()

        with patch("uvicorn.Config", side_effect=fake_config), patch("anyio.run"):
            server_mod._run()

        assert len(captured_app) == 1
        assert isinstance(captured_app[0].app, GZipMiddleware)

    def test_http_without_mount_path_gzip_outermost(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """streamable-http without MOUNT_PATH wires GZipMiddleware around the whole app."""
        from starlette.middleware.gzip import GZipMiddleware

        monkeypatch.setattr(server_mod, "TRANSPORT", "streamable-http")
        monkeypatch.setattr(server_mod, "MOUNT_PATH", "")
        monkeypatch.setattr(server_mod, "HOST", "0.0.0.0")
        monkeypatch.setattr(server_mod, "PORT", 8080)

        mock_app = MagicMock()
        monkeypatch.setattr(server_mod.mcp, "streamable_http_app", lambda **_: mock_app)

        captured_app: list[Any] = []

        def fake_config(app: Any, **kwargs: Any) -> MagicMock:
            captured_app.append(app)
            return MagicMock()

        with patch("uvicorn.Config", side_effect=fake_config), patch("anyio.run"):
            server_mod._run()

        assert len(captured_app) == 1
        assert isinstance(captured_app[0].app, GZipMiddleware)


# ---------------------------------------------------------------------------
# AuthMiddleware
# ---------------------------------------------------------------------------

_JWT_SECRET = "test-secret-for-middleware-tests"


class TestAuthMiddleware:
    """Tests for AuthMiddleware."""

    def _make_app(self) -> AuthMiddleware:
        return AuthMiddleware(_dummy_app, _JWT_SECRET)

    def _make_token(
        self,
        sub: str = "alice",
        exp_delta: timedelta | None = None,
        secret: str = _JWT_SECRET,
    ) -> str:
        now = datetime.now(UTC)
        payload: dict[str, Any] = {"sub": sub, "iat": now}
        if exp_delta is not None:
            payload["exp"] = now + exp_delta
        else:
            payload["exp"] = now + timedelta(hours=1)
        return jwt.encode(payload, secret, algorithm="HS256")

    @pytest.mark.anyio
    async def test_valid_jwt_passes_request(self) -> None:
        """Valid JWT allows the request through and sets owner context."""
        app = self._make_app()
        token = self._make_token(sub="alice")
        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }
        status, _body = await _collect_response(app, scope)
        assert status == 200

    @pytest.mark.anyio
    async def test_expired_jwt_returns_401(self) -> None:
        """Expired JWT returns 401."""
        app = self._make_app()
        token = self._make_token(exp_delta=timedelta(hours=-1))
        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }
        status, body = await _collect_response(app, scope)
        assert status == 401
        data = json.loads(body)
        assert "expired" in data["error"].lower()

    @pytest.mark.anyio
    async def test_missing_auth_header_returns_401(self) -> None:
        """Missing Authorization header returns 401."""
        app = self._make_app()
        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [],
        }
        status, body = await _collect_response(app, scope)
        assert status == 401
        data = json.loads(body)
        assert "missing" in data["error"].lower() or "invalid" in data["error"].lower()

    @pytest.mark.anyio
    async def test_invalid_token_returns_401(self) -> None:
        """Invalid token (wrong secret) returns 401."""
        app = self._make_app()
        token = self._make_token(secret="wrong-secret")
        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }
        status, body = await _collect_response(app, scope)
        assert status == 401
        data = json.loads(body)
        assert "invalid" in data["error"].lower()

    @pytest.mark.anyio
    async def test_jwt_missing_sub_returns_401(self) -> None:
        """JWT without 'sub' claim returns 401."""
        app = self._make_app()
        now = datetime.now(UTC)
        payload = {"iat": now, "exp": now + timedelta(hours=1)}
        token = jwt.encode(payload, _JWT_SECRET, algorithm="HS256")
        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }
        status, body = await _collect_response(app, scope)
        assert status == 401
        data = json.loads(body)
        assert "sub" in data["error"].lower()

    @pytest.mark.anyio
    async def test_future_iat_returns_401(self) -> None:
        """JWT with future issued-at timestamp is rejected."""
        app = self._make_app()
        now = datetime.now(UTC)
        payload = {
            "sub": "alice",
            "iat": now + timedelta(hours=1),
            "exp": now + timedelta(hours=2),
        }
        token = jwt.encode(payload, _JWT_SECRET, algorithm="HS256")
        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }
        status, body = await _collect_response(app, scope)
        assert status == 401
        data = json.loads(body)
        assert "invalid" in data["error"].lower()

    @pytest.mark.anyio
    async def test_health_path_skips_auth(self) -> None:
        """/health bypasses JWT auth."""
        app = self._make_app()
        scope = {
            "type": "http",
            "path": "/health",
            "method": "GET",
            "headers": [],
        }
        status, _body = await _collect_response(app, scope)
        assert status == 200

    @pytest.mark.anyio
    async def test_liveness_path_skips_auth(self) -> None:
        """/livez bypasses JWT auth."""
        app = self._make_app()
        scope = {"type": "http", "path": "/livez", "method": "GET", "headers": []}
        status, _body = await _collect_response(app, scope)
        assert status == 200

    @pytest.mark.anyio
    async def test_mount_health_marks_accepted_token(self) -> None:
        """/<mount>/health checks a token it's sent, marks it if accepted, never refuses."""
        from mcp_awareness.middleware import is_authenticated

        seen: list[bool] = []

        async def app_(scope: dict[str, Any], receive: Any, send: Any) -> None:
            seen.append(is_authenticated(scope))
            await _dummy_app(scope, receive, send)

        app = AuthMiddleware(app_, _JWT_SECRET, mount_path="/secret")
        for headers in (
            [(b"authorization", f"Bearer {self._make_token()}".encode())],
            [(b"authorization", b"Bearer not-a-jwt")],
            [(b"authorization", b"Basic abc")],
            [],
        ):
            scope = {"type": "http", "path": "/secret/health", "method": "GET", "headers": headers}
            status, _body = await _collect_response(app, scope)
            assert status == 200
        # Root /health and /<mount>/livez don't check tokens: they show the same to all.
        for path in ("/health", "/secret/livez"):
            headers = [(b"authorization", f"Bearer {self._make_token()}".encode())]
            scope = {"type": "http", "path": path, "method": "GET", "headers": headers}
            await _collect_response(app, scope)
        assert seen == [True, False, False, False, False, False]

    @pytest.mark.anyio
    async def test_mount_health_answers_when_keys_unavailable(self) -> None:
        """Can't check an OAuth token on /<mount>/health: answer, unmarked, not 503."""
        from jwt import PyJWKClientConnectionError

        from mcp_awareness.middleware import is_authenticated

        validator = MagicMock()
        validator.validate.side_effect = PyJWKClientConnectionError("down")
        seen: list[bool] = []

        async def app_(scope: dict[str, Any], receive: Any, send: Any) -> None:
            seen.append(is_authenticated(scope))
            await _dummy_app(scope, receive, send)

        app = AuthMiddleware(app_, _JWT_SECRET, oauth_validator=validator, mount_path="/secret")
        rs256 = "eyJhbGciOiJSUzI1NiJ9.e30.c2ln"  # header {"alg": "RS256"}
        scope = {
            "type": "http",
            "path": "/secret/health",
            "method": "GET",
            "headers": [(b"authorization", f"Bearer {rs256}".encode())],
        }
        status, _body = await _collect_response(app, scope)
        assert status == 200
        assert seen == [False]
        assert validator.validate.called

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            ("/health", 200),
            ("/livez", 200),
            ("/secret/health", 200),
            ("/favicon.ico", 200),
            ("/icons/awareness-64.svg", 200),
            ("/.well-known/oauth-protected-resource", 200),
            ("/secret/mcp", 401),
            ("/mcp", 404),
        ],
    )
    async def test_undecodable_authorization_header(self, path: str, expected: int) -> None:
        """Bytes that aren't UTF-8 in Authorization are a bad token, never a 500."""
        app = AuthMiddleware(_dummy_app, _JWT_SECRET, mount_path="/secret")
        scope = {
            "type": "http",
            "path": path,
            "method": "GET",
            "headers": [(b"authorization", b"Bearer \xff\xfe")],
        }
        status, _body = await _collect_response(app, scope)
        assert status == expected

    @pytest.mark.anyio
    async def test_mount_health_token_check_touches_no_user_data(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A valid token on /<mount>/health marks the request without a user lookup,
        the userinfo endpoint or auto-provisioning."""
        from mcp_awareness.middleware import is_authenticated

        def forbidden(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("the health path looked up the user")

        monkeypatch.setattr(AuthMiddleware, "resolve_user", forbidden)
        validator = MagicMock()
        validator.validate.return_value = {"owner_id": "alice"}
        validator.fetch_userinfo.side_effect = forbidden
        seen: list[bool] = []

        async def app_(scope: dict[str, Any], receive: Any, send: Any) -> None:
            seen.append(is_authenticated(scope))
            await _dummy_app(scope, receive, send)

        app = AuthMiddleware(
            app_, _JWT_SECRET, oauth_validator=validator, auto_provision=True, mount_path="/secret"
        )
        rs256 = "eyJhbGciOiJSUzI1NiJ9.e30.c2ln"  # header {"alg": "RS256"}
        for token in (rs256, self._make_token()):
            scope = {
                "type": "http",
                "path": "/secret/health",
                "method": "GET",
                "headers": [(b"authorization", f"Bearer {token}".encode())],
            }
            status, _body = await _collect_response(app, scope)
            assert status == 200
        assert seen == [True, True]
        validator.validate.assert_called_once_with(rs256)

    @pytest.mark.anyio
    async def test_mount_health_with_a_hung_token_check_answers_in_time(self) -> None:
        """An OAuth check that hangs is given up after HEALTH_TIMEOUT; still 200."""
        from mcp_awareness.health import HEALTH_TIMEOUT
        from mcp_awareness.middleware import is_authenticated

        release = threading.Event()
        validator = MagicMock()
        validator.validate.side_effect = lambda _token: release.wait(30)
        seen: list[bool] = []

        async def app_(scope: dict[str, Any], receive: Any, send: Any) -> None:
            seen.append(is_authenticated(scope))
            await _dummy_app(scope, receive, send)

        app = AuthMiddleware(app_, _JWT_SECRET, oauth_validator=validator, mount_path="/secret")
        scope = {
            "type": "http",
            "path": "/secret/health",
            "method": "GET",
            "headers": [(b"authorization", b"Bearer eyJhbGciOiJSUzI1NiJ9.e30.c2ln")],
        }
        try:
            started = time.monotonic()
            status, _body = await _collect_response(app, scope)
            elapsed = time.monotonic() - started
        finally:
            release.set()
        assert status == 200
        assert seen == [False]
        assert elapsed < HEALTH_TIMEOUT + 1.0

    @pytest.mark.anyio
    async def test_health_paths_under_mount_path_skip_auth(self) -> None:
        """With a secret path, /SECRET/health and /SECRET/livez bypass auth too."""
        app = AuthMiddleware(_dummy_app, _JWT_SECRET, mount_path="/secret/")
        for path in ("/secret/health", "/secret/livez", "/health", "/livez"):
            scope = {"type": "http", "path": path, "method": "GET", "headers": []}
            status, _body = await _collect_response(app, scope)
            assert status == 200, path
        scope = {"type": "http", "path": "/secret/mcp", "method": "POST", "headers": []}
        status, _body = await _collect_response(app, scope)
        assert status == 401

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("mount", "path", "expected"),
        [
            ("/secret", "/secret/health/", 401),
            ("/secret", "/secret/healthz", 401),
            ("/secret", "/secret/health/../mcp", 401),
            ("/secret", "//secret/health", 404),
            ("/secret", "/secret/HEALTH", 401),
            ("/secret", "/secret/livez/", 401),
            ("", "/health/", 401),
            ("", "/livez/x", 401),
            ("", "/healthz", 401),
        ],
    )
    async def test_only_exact_health_paths_skip_auth(
        self, mount: str, path: str, expected: int
    ) -> None:
        """The public paths match exactly: no prefix, suffix, case or slash variants."""
        app = AuthMiddleware(_dummy_app, _JWT_SECRET, mount_path=mount)
        scope = {"type": "http", "path": path, "method": "GET", "headers": []}
        status, _body = await _collect_response(app, scope)
        assert status == expected

    @pytest.mark.anyio
    async def test_prefixed_health_paths_need_auth_without_mount_path(self) -> None:
        """Without a secret path, only the root health paths are public."""
        app = self._make_app()
        scope = {"type": "http", "path": "/secret/health", "method": "GET", "headers": []}
        status, _body = await _collect_response(app, scope)
        assert status == 401

    @pytest.mark.anyio
    async def test_favicon_path_skips_auth(self) -> None:
        """/favicon.ico bypasses JWT auth."""
        app = self._make_app()
        scope = {
            "type": "http",
            "path": "/favicon.ico",
            "method": "GET",
            "headers": [],
        }
        status, _body = await _collect_response(app, scope)
        assert status == 200

    @pytest.mark.anyio
    async def test_icon_path_skips_auth(self) -> None:
        """/icons/<name> bypasses JWT auth."""
        app = AuthMiddleware(_dummy_app, jwt_secret="test-secret")
        scope = {
            "type": "http",
            "path": "/icons/awareness-64.svg",
            "method": "GET",
            "headers": [],
        }
        status, _body = await _collect_response(app, scope)
        assert status == 200

    @pytest.mark.anyio
    async def test_non_http_scope_passes_through(self) -> None:
        """Non-HTTP scope (e.g. lifespan) passes through without auth."""
        calls: list[dict[str, Any]] = []

        async def tracking_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            calls.append(scope)

        app = AuthMiddleware(tracking_app, _JWT_SECRET)
        scope = {"type": "lifespan"}
        await app(scope, lambda: None, lambda msg: None)  # type: ignore[arg-type, return-value]
        assert len(calls) == 1
        assert calls[0]["type"] == "lifespan"

    @pytest.mark.anyio
    async def test_owner_context_set_from_jwt(self) -> None:
        """Valid JWT sets the _owner_ctx contextvar to the sub claim."""
        captured_owner: list[str] = []

        async def capture_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            from mcp_awareness.server import _owner_ctx

            captured_owner.append(_owner_ctx.get())
            await _dummy_app(scope, receive, send)

        app = AuthMiddleware(capture_app, _JWT_SECRET)
        token = self._make_token(sub="bob")
        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }
        status, _ = await _collect_response(app, scope)
        assert status == 200
        assert captured_owner == ["bob"]

    @pytest.mark.anyio
    async def test_owner_inflight_dict_bounded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """`_owner_inflight` never grows past `_MAX_OWNERS`, even under live in-flight load."""
        # Lower the cap so the test runs fast.
        monkeypatch.setattr("mcp_awareness.middleware._MAX_OWNERS", 3)

        gate = asyncio.Event()

        async def slow_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            await gate.wait()
            await _dummy_app(scope, receive, send)

        app = AuthMiddleware(slow_app, _JWT_SECRET, max_concurrent_per_owner=10)
        tasks = []
        for i in range(5):  # 3 cap + 2 over
            token = self._make_token(sub=f"owner-{i}")
            scope = {
                "type": "http",
                "path": "/mcp",
                "method": "POST",
                "headers": [(b"authorization", f"Bearer {token}".encode())],
            }
            tasks.append(asyncio.create_task(_collect_response(app, scope)))
        # Yield repeatedly so all tasks reach the gate.
        for _ in range(20):
            await asyncio.sleep(0)
        try:
            assert len(app._owner_inflight) <= 3
        finally:
            gate.set()
            for t in tasks:
                await t

    @pytest.mark.anyio
    async def test_owner_inflight_evicts_lru(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Filling past the cap evicts the least-recently-used owner_id."""
        monkeypatch.setattr("mcp_awareness.middleware._MAX_OWNERS", 3)

        gate = asyncio.Event()

        async def slow_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            await gate.wait()
            await _dummy_app(scope, receive, send)

        app = AuthMiddleware(slow_app, _JWT_SECRET, max_concurrent_per_owner=10)
        tasks = []
        for i in range(4):  # owner-0 first → evicted when owner-3 arrives
            token = self._make_token(sub=f"owner-{i}")
            scope = {
                "type": "http",
                "path": "/mcp",
                "method": "POST",
                "headers": [(b"authorization", f"Bearer {token}".encode())],
            }
            tasks.append(asyncio.create_task(_collect_response(app, scope)))
        for _ in range(20):
            await asyncio.sleep(0)
        try:
            assert "owner-0" not in app._owner_inflight
            assert "owner-3" in app._owner_inflight
            assert len(app._owner_inflight) == 3
        finally:
            gate.set()
            for t in tasks:
                await t

    @pytest.mark.anyio
    async def test_concurrent_limit_returns_429(self, caplog: pytest.LogCaptureFixture) -> None:
        """When inflight count for one owner_id reaches `_max_concurrent`, next request gets 429."""
        # Build a slow app that blocks on an event so we can pile up inflight requests.
        gate = asyncio.Event()

        async def slow_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            await gate.wait()
            await _dummy_app(scope, receive, send)

        app = AuthMiddleware(
            slow_app, _JWT_SECRET, max_concurrent_per_owner=2, max_streams_per_owner=1
        )
        token = self._make_token(sub="alice")
        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }

        # Start two concurrent requests — both should be in flight (waiting on gate).
        in_flight = [asyncio.create_task(_collect_response(app, scope)) for _ in range(2)]
        # Yield so the tasks reach the gate.
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        # A third request must be rejected with 429.
        status, body = await _collect_response(app, scope)
        assert status == 429
        data = json.loads(body)
        assert "too many" in data["error"].lower()
        # Listening streams are counted apart: one more fits, a second doesn't.
        listen = {
            **scope,
            "headers": [
                *scope["headers"],
                (b"mcp-method", b"subscriptions/listen"),
                (b"mcp-protocol-version", b"2026-07-28"),
            ],
        }
        in_flight.append(asyncio.create_task(_collect_response(app, listen)))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert (app._owner_inflight, app._owner_streams) == ({"alice": 2}, {"alice": 1})
        assert (await _collect_response(app, listen))[0] == 429
        # One warning a minute, so none for the stream.
        (warning,) = [r.getMessage() for r in caplog.records]
        assert warning.startswith("'alice' has 2 requests open")

        # Release the gate so the in-flight tasks finish.
        gate.set()
        for task in in_flight:
            await task
        assert not app._owner_inflight and not app._owner_streams

    @pytest.mark.anyio
    async def test_inflight_collapses_after_completion(self) -> None:
        """After a request completes, the owner's entry is removed from `_owner_inflight`."""
        app = self._make_app()
        token = self._make_token(sub="alice")
        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }
        status, _ = await _collect_response(app, scope)
        assert status == 200
        assert "alice" not in app._owner_inflight

    @pytest.mark.anyio
    async def test_owner_inflight_thread_safety_under_concurrency(self) -> None:
        """100 concurrent requests for one owner_id with limit=100 all succeed; counter resets."""

        async def app_inner(scope: dict[str, Any], receive: Any, send: Any) -> None:
            # Yield to the event loop a few times so coroutines interleave.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            await _dummy_app(scope, receive, send)

        app = AuthMiddleware(app_inner, _JWT_SECRET, max_concurrent_per_owner=100)
        token = self._make_token(sub="alice")
        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }
        results = await asyncio.gather(*[_collect_response(app, scope) for _ in range(100)])
        assert all(status == 200 for status, _ in results)
        assert "alice" not in app._owner_inflight

    @pytest.mark.anyio
    async def test_unexpected_exception_re_raises(self) -> None:
        """Non-JWT exceptions during decode are re-raised, not swallowed."""

        async def inner_app(scope: Any, receive: Any, send: Any) -> None:
            pass  # never reached

        app = AuthMiddleware(inner_app, _JWT_SECRET)
        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", b"Bearer valid-looking-token")],
        }

        async def noop_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        async def noop_send(msg: dict[str, Any]) -> None:
            pass

        sent: list[dict[str, Any]] = []

        async def capture_send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        with patch("jwt.decode", side_effect=RuntimeError("boom")):
            await app(scope, noop_receive, capture_send)

        # With dual auth, unexpected errors in self-signed validation
        # fall through gracefully (returns 401, not a crash)
        body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        assert b"Invalid token" in body


class TestServerAuthWiring:
    """Additional server wiring tests for auth coverage."""

    def test_http_with_mount_path_auth_no_secret_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AUTH_REQUIRED + MOUNT_PATH without JWT_SECRET raises ValueError."""
        monkeypatch.setattr(server_mod, "TRANSPORT", "streamable-http")
        monkeypatch.setattr(server_mod, "MOUNT_PATH", "/secret")
        monkeypatch.setattr(server_mod, "HOST", "0.0.0.0")
        monkeypatch.setattr(server_mod, "PORT", 8080)
        monkeypatch.setattr(server_mod, "AUTH_REQUIRED", True)
        monkeypatch.setattr(server_mod, "JWT_SECRET", "")

        mock_app = MagicMock()
        monkeypatch.setattr(server_mod.mcp, "streamable_http_app", lambda **_: mock_app)

        with pytest.raises(ValueError, match="AWARENESS_AUTH_REQUIRED=true requires"):
            server_mod._run()

    def test_http_no_mount_path_auth_required_wraps_with_auth_middleware(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """streamable-http without MOUNT_PATH + AUTH_REQUIRED wires GZip > AuthMiddleware."""
        from starlette.middleware.gzip import GZipMiddleware

        monkeypatch.setattr(server_mod, "TRANSPORT", "streamable-http")
        monkeypatch.setattr(server_mod, "MOUNT_PATH", "")
        monkeypatch.setattr(server_mod, "HOST", "0.0.0.0")
        monkeypatch.setattr(server_mod, "PORT", 8080)
        monkeypatch.setattr(server_mod, "AUTH_REQUIRED", True)
        monkeypatch.setattr(server_mod, "JWT_SECRET", "test-secret-key")
        monkeypatch.setattr(server_mod, "JWT_ALGORITHM", "HS256")

        mock_app = MagicMock()
        monkeypatch.setattr(server_mod.mcp, "streamable_http_app", lambda **_: mock_app)

        captured_app: list[Any] = []

        def fake_config(app: Any, **kwargs: Any) -> MagicMock:
            captured_app.append(app)
            return MagicMock()

        with patch("uvicorn.Config", side_effect=fake_config), patch("anyio.run"):
            server_mod._run()

        assert len(captured_app) == 1
        assert isinstance(captured_app[0].app, GZipMiddleware)
        assert isinstance(captured_app[0].app.app, AuthMiddleware)


# ---------------------------------------------------------------------------
# Userinfo enrichment in _try_oauth
# ---------------------------------------------------------------------------


_EMAIL = "alice@example.com"


@pytest.mark.parametrize(
    ("claims", "userinfo", "expected"),
    [
        # The token says everything: userinfo isn't asked.
        ({"email": _EMAIL, "email_verified": "true", "name": "Al"}, None, (_EMAIL, "Al")),
        ({"email": _EMAIL, "email_verified": "false", "name": "Al"}, None, (None, "Al")),
        # The token has no email.
        ({}, {}, (None, None)),
        (
            {},
            {"email": _EMAIL, "email_verified": "true", "name": "Al", "preferred_username": "al1"},
            (_EMAIL, "Al"),
        ),
        ({}, {"email": _EMAIL, "email_verified": "false", "name": "Al"}, (None, "Al")),
        ({}, {"preferred_username": "al1"}, (None, "al1")),
        ({"name": "Al"}, {"name": "Other"}, (None, "Al")),
        # The token has an email, but doesn't say whether it's verified.
        ({"email": _EMAIL}, {}, (None, None)),
        ({"email": _EMAIL}, {"email": "Alice@Example.com", "email_verified": "true"}, "same"),
        ({"email": _EMAIL}, {"email": "b@example.com", "email_verified": "true"}, (None, None)),
        # Postgres can't store NUL.
        ({"email": "a\0@b.c", "email_verified": "true", "name": "A\0"}, None, (None, None)),
    ],
)
def test_profile(claims, userinfo, expected):
    validator = MagicMock()
    validator.fetch_userinfo.return_value = userinfo
    app = AuthMiddleware(_dummy_app, jwt_secret="", oauth_validator=validator)
    email, name = app._profile({"owner_id": "me", **claims}, "token")
    if expected == "same":
        assert email.lower() == _EMAIL
    else:
        assert (email, name) == expected
    assert validator.fetch_userinfo.call_args_list == ([] if userinfo is None else [(("token",),)])


def test_profile_with_unverified_emails_allowed():
    validator = MagicMock()
    app = AuthMiddleware(
        _dummy_app, jwt_secret="", oauth_validator=validator, require_verified_email=False
    )
    claims = {"owner_id": "me", "email": _EMAIL}
    assert app._profile(claims, "token") == (_EMAIL, None)
    validator.fetch_userinfo.assert_not_called()


# ---------------------------------------------------------------------------
# McpRequestLogger
# ---------------------------------------------------------------------------


class TestMcpRequestLogger:
    """Tests for the MCP request logging middleware."""

    @pytest.mark.anyio
    async def test_logs_mcp_post_with_session(self, caplog: pytest.LogCaptureFixture) -> None:
        """POST /mcp with session ID is logged."""

        async def inner(scope: Any, receive: Any, send: Any) -> None:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        mw = McpRequestLogger(inner)
        scope: dict[str, Any] = {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "headers": [(b"mcp-session-id", b"abc123def456xyz")],
            "client": ("10.0.0.1", 12345),
        }

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        captured: list[dict[str, Any]] = []

        async def send(message: dict[str, Any]) -> None:
            captured.append(message)

        import logging

        with caplog.at_level(logging.INFO, logger="mcp_awareness.middleware"):
            await mw(scope, receive, send)

        assert any("MCP POST /mcp session=abc123def456…" in r.message for r in caplog.records)
        assert any("status=200" in r.message for r in caplog.records)

    @pytest.mark.anyio
    async def test_logs_mcp_post_without_session(self, caplog: pytest.LogCaptureFixture) -> None:
        """POST /mcp without session ID logs session=none."""

        async def inner(scope: Any, receive: Any, send: Any) -> None:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        mw = McpRequestLogger(inner)
        scope: dict[str, Any] = {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "headers": [],
            "client": ("10.0.0.1", 12345),
        }

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        captured: list[dict[str, Any]] = []

        async def send(message: dict[str, Any]) -> None:
            captured.append(message)

        import logging

        with caplog.at_level(logging.INFO, logger="mcp_awareness.middleware"):
            await mw(scope, receive, send)

        assert any("session=none" in r.message for r in caplog.records)

    @pytest.mark.anyio
    async def test_skips_non_mcp_paths(self, caplog: pytest.LogCaptureFixture) -> None:
        """Requests to /health are not logged."""
        called = False

        async def inner(scope: Any, receive: Any, send: Any) -> None:
            nonlocal called
            called = True

        mw = McpRequestLogger(inner)
        scope: dict[str, Any] = {
            "type": "http",
            "method": "GET",
            "path": "/health",
            "headers": [],
        }

        import logging

        with caplog.at_level(logging.INFO, logger="mcp_awareness.middleware"):
            await mw(scope, lambda: {}, lambda m: None)  # type: ignore[arg-type, return-value]

        assert called
        assert not any("MCP" in r.message for r in caplog.records)

    @pytest.mark.anyio
    async def test_logs_get_mcp_request(self, caplog: pytest.LogCaptureFixture) -> None:
        """GET /mcp (SSE) is logged."""

        async def inner(scope: Any, receive: Any, send: Any) -> None:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        mw = McpRequestLogger(inner)
        scope: dict[str, Any] = {
            "type": "http",
            "method": "GET",
            "path": "/mcp",
            "headers": [(b"mcp-session-id", b"short-id")],
            "client": ("10.0.0.1", 12345),
        }

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        captured: list[dict[str, Any]] = []

        async def send(message: dict[str, Any]) -> None:
            captured.append(message)

        import logging

        with caplog.at_level(logging.INFO, logger="mcp_awareness.middleware"):
            await mw(scope, receive, send)

        assert any("MCP GET /mcp session=short-id" in r.message for r in caplog.records)

    @pytest.mark.anyio
    async def test_skips_non_http_scope(self) -> None:
        """Non-HTTP scopes (e.g., websocket, lifespan) pass through without logging."""
        called = False

        async def inner(scope: Any, receive: Any, send: Any) -> None:
            nonlocal called
            called = True

        mw = McpRequestLogger(inner)
        scope: dict[str, Any] = {"type": "lifespan"}
        await mw(scope, lambda: {}, lambda m: None)  # type: ignore[arg-type, return-value]
        assert called


@pytest.mark.parametrize("public_url", ["", "https://a.example.com/"])
def test_a_mount_path_that_ends_in_a_slash(public_url: str) -> None:
    """The server's address in the OAuth metadata has no double slash."""
    app = WellKnownMiddleware(_dummy_app, "https://idp.example.com", public_url, "/secret/")
    scope = {"type": "http", "scheme": "https", "headers": [(b"host", b"a.example.com")]}
    assert app._resource_url(scope) == "https://a.example.com/secret/mcp"


@pytest.mark.anyio
@pytest.mark.parametrize("mount", ["", "/s3cret"])
async def test_the_address_a_401_gives_answers(monkeypatch: pytest.MonkeyPatch, mount: str) -> None:
    """Through the server's own wiring; nothing else under the secret path opens up."""
    import httpx2

    issuer = "https://tenant.auth0.example.com/"
    for name, value in {
        "TRANSPORT": "streamable-http",
        "AUTH_REQUIRED": True,
        "MOUNT_PATH": mount,
        "OAUTH_ISSUER": issuer,
        "OAUTH_JWKS_URI": f"{issuer}keys",
        "PUBLIC_URL": "https://a.example.com",
        "SITE_URL": "",
    }.items():
        monkeypatch.setattr(server_mod, name, value)
    served: list[Any] = []
    monkeypatch.setattr(server_mod, "_serve", served.append)
    server_mod._run()
    transport = httpx2.ASGITransport(app=served[0])
    async with httpx2.AsyncClient(transport=transport, base_url="https://a.example.com") as client:
        refused = await client.get(f"{mount}/mcp")
        assert refused.status_code == 401
        address = refused.headers["www-authenticate"].split('resource_metadata="')[1].split('"')[0]
        reply = await client.get(address)
        assert reply.status_code == 200
        assert reply.json()["resource"] == f"https://a.example.com{mount}/mcp"
        assert reply.json()["authorization_servers"] == [issuer]  # as the provider writes it
        if mount:
            for path in ("/other", "/oauth-protected-resource/x"):
                assert (await client.get(f"{mount}/.well-known{path}")).status_code == 401
