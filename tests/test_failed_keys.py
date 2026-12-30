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

"""An address that keeps sending named keys that don't work is slowed down (#421)."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import jwt
import pytest

import mcp_awareness.server as server_mod
from mcp_awareness import failed_keys, middleware
from mcp_awareness.agent_keys import key_hash, new_key
from mcp_awareness.failed_keys import MAX_FAILURES, WINDOW, FailedKeys, address_group
from mcp_awareness.middleware import AuthMiddleware
from mcp_awareness.oauth_proxy import OAuthProxyMiddleware

_SECRET = "test-secret-for-failed-keys-0123456789"
_HERE = "198.51.100.7"


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Any:
    class Clock:
        now = 1000.0

        def monotonic(self) -> float:
            return self.now

    clock = Clock()
    monkeypatch.setattr(failed_keys, "time", clock)
    return clock


class _Store:
    """Knows some keys; counts lookups."""

    def __init__(self) -> None:
        self.owners: dict[str, tuple[str, str]] = {}
        self.lookups = 0

    def add(self, owner: str = "alice") -> str:
        key = new_key()[1]
        self.owners[key_hash(key)] = (owner, "dev")
        return key

    def get_key_owner(self, hashed: str) -> tuple[str, str] | None:
        self.lookups += 1
        return self.owners.get(hashed)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    store = _Store()
    monkeypatch.setattr(server_mod, "store", store)
    return store


async def _ok(scope: Any, receive: Any, send: Any) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"{}"})


async def _send(
    app: AuthMiddleware,
    token: str,
    address: str = _HERE,
    path: str = "/mcp",
    client: str = "10.0.0.1",
) -> tuple[int, dict[bytes, bytes], bytes]:
    sent: list[Any] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b""}

    async def send(message: Any) -> None:
        sent.append(message)

    headers = [(b"authorization", f"Bearer {token}".encode())]
    if address:
        headers.append((b"cf-connecting-ip", address.encode("latin-1")))
    scope = {
        "type": "http",
        "path": path,
        "method": "POST",
        "headers": headers,
        "client": (client, 1),
    }
    await app(scope, receive, send)
    return sent[0]["status"], dict(sent[0]["headers"]), sent[1]["body"]


async def _fail(app: AuthMiddleware, times: int = MAX_FAILURES, address: str = _HERE) -> None:
    for _ in range(times):
        assert (await _send(app, new_key()[1], address))[0] == 401


class TestLimit:
    @pytest.mark.anyio
    async def test_refused_without_a_lookup_until_the_window_passes(
        self, store: _Store, clock: Any
    ) -> None:
        app = AuthMiddleware(_ok, _SECRET)
        await _fail(app)
        status, headers, body = await _send(app, new_key()[1])
        assert (status, headers[b"retry-after"]) == (429, b"60")
        assert "from this address" in json.loads(body)["error"]
        assert store.lookups == MAX_FAILURES
        clock.now += WINDOW - 0.5
        assert (await _send(app, new_key()[1]))[0] == 429
        clock.now += 1
        assert (await _send(app, store.add()))[0] == 200

    @pytest.mark.anyio
    async def test_spread_out_failures_are_not_limited(self, store: _Store, clock: Any) -> None:
        app = AuthMiddleware(_ok, _SECRET)
        for _ in range(MAX_FAILURES * 2):
            await _fail(app, 1)
            clock.now += WINDOW / MAX_FAILURES + 0.1

    @pytest.mark.anyio
    async def test_shared_address_keeps_working_keys_going(self, store: _Store, clock: Any) -> None:
        """A VPN or a home: someone else's bad keys don't stop a key that works."""
        app = AuthMiddleware(_ok, _SECRET)
        working, newcomer = store.add(), store.add()
        assert (await _send(app, working))[0] == 200
        await _fail(app)
        assert (await _send(app, working))[0] == 200
        assert (await _send(app, newcomer))[0] == 429
        # Still looked up each time: revoking stops it at once, and then it's unfamiliar.
        store.owners.pop(key_hash(working))
        assert (await _send(app, working))[0] == 401
        assert (await _send(app, working))[0] == 429

    @pytest.mark.anyio
    async def test_a_working_key_is_forgotten_after_a_while(
        self, store: _Store, clock: Any
    ) -> None:
        app = AuthMiddleware(_ok, _SECRET)
        working = store.add()
        assert (await _send(app, working))[0] == 200
        clock.now += failed_keys.REMEMBER_WORKING + 1
        await _fail(app)
        assert (await _send(app, working))[0] == 429

    @pytest.mark.anyio
    async def test_other_addresses_and_other_tokens_are_unaffected(self, store: _Store) -> None:
        app = AuthMiddleware(_ok, _SECRET)
        await _fail(app)
        assert (await _send(app, store.add(), "203.0.113.9"))[0] == 200
        signed = jwt.encode({"sub": "alice"}, _SECRET, algorithm="HS256")
        assert (await _send(app, signed))[0] == 200
        assert (await _send(app, "not-a-key"))[0] == 401

    @pytest.mark.anyio
    async def test_failed_signed_tokens_do_not_count(self, store: _Store) -> None:
        app = AuthMiddleware(_ok, _SECRET)
        for _ in range(MAX_FAILURES + 1):
            assert (await _send(app, "not-a-key"))[0] == 401
        assert (await _send(app, store.add()))[0] == 200

    @pytest.mark.anyio
    async def test_a_burst_at_once_is_cut_short(self, store: _Store) -> None:
        """Requests already waiting for a lookup are refused once the limit is reached."""
        app = AuthMiddleware(_ok, _SECRET)
        replies = await asyncio.gather(*(_send(app, new_key()[1]) for _ in range(200)))
        assert {r[0] for r in replies} == {401, 429}
        # A few more may start before the last failures are counted.
        assert store.lookups <= MAX_FAILURES + 2 * middleware._MAX_KEY_LOOKUPS
        assert app._key_lookups._value == middleware._MAX_KEY_LOOKUPS

    @pytest.mark.anyio
    async def test_a_database_failure_does_not_count(
        self, store: _Store, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fail(_: str) -> None:
            raise RuntimeError("db down")

        app = AuthMiddleware(_ok, _SECRET)
        with monkeypatch.context() as patch:
            patch.setattr(store, "get_key_owner", fail)
            for _ in range(MAX_FAILURES + 1):
                assert (await _send(app, new_key()[1]))[0] == 503
        assert (await _send(app, store.add()))[0] == 200

    @pytest.mark.anyio
    @pytest.mark.parametrize(("path", "status"), [("/m/mcp", 503), ("/m/health", 200)])
    async def test_counted_even_if_the_request_gave_up(
        self, store: _Store, monkeypatch: pytest.MonkeyPatch, path: str, status: int
    ) -> None:
        """A slow database is when the limit matters most."""
        monkeypatch.setattr(middleware, "_KEY_LOOKUP_TIMEOUT", 0.02)
        monkeypatch.setattr(middleware, "HEALTH_TIMEOUT", 0.02)
        app = AuthMiddleware(_ok, _SECRET, mount_path="/m")
        looked_up = store.get_key_owner

        def slow(hashed: str) -> tuple[str, str] | None:
            time.sleep(0.05)
            return looked_up(hashed)

        with monkeypatch.context() as patch:
            patch.setattr(store, "get_key_owner", slow)
            assert (await _send(app, new_key()[1], path=path))[0] == status
            await asyncio.sleep(0.1)
        assert [len(f) for f in app._failed_keys._failures.values()] == [1]
        assert app._key_lookups._value == middleware._MAX_KEY_LOOKUPS

    @pytest.mark.anyio
    async def test_malformed_keys_count(self, store: _Store) -> None:
        app = AuthMiddleware(_ok, _SECRET)
        for _ in range(MAX_FAILURES):
            assert (await _send(app, "awareness_mistyped"))[0] == 401
        assert (await _send(app, "awareness_mistyped"))[0] == 429
        assert store.lookups == 0

    @pytest.mark.anyio
    async def test_health_counts_and_never_refuses(self, store: _Store) -> None:
        app = AuthMiddleware(_ok, _SECRET, mount_path="/m")
        for _ in range(MAX_FAILURES + 1):
            assert (await _send(app, new_key()[1], path="/m/health"))[0] == 200
        assert store.lookups == MAX_FAILURES
        assert (await _send(app, new_key()[1], path="/m/mcp"))[0] == 429

    @pytest.mark.anyio
    async def test_logged_once_a_minute_without_the_key(
        self, store: _Store, caplog: pytest.LogCaptureFixture
    ) -> None:
        app = AuthMiddleware(_ok, _SECRET)
        await _fail(app)
        key = new_key()[1]
        for _ in range(3):
            await _send(app, key)
        lines = [r.getMessage() for r in caplog.records if "Too many named keys" in r.getMessage()]
        assert len(lines) == 1 and _HERE in lines[0]
        assert key not in caplog.text and key_hash(key) not in caplog.text


class TestAddress:
    @pytest.mark.parametrize(
        ("address", "group"),
        [
            ("198.51.100.7", "198.51.100.7"),
            ("::ffff:198.51.100.7", "198.51.100.7"),
            ("2001:db8:1:2:3:4:5:6", "2001:db8:1:2::/64"),
            ("2001:db8:1:2::9", "2001:db8:1:2::/64"),
            ("1.2.3.4, 5.6.7.8", "unknown"),
            ("made\nup", "unknown"),
        ],
    )
    def test_group(self, address: str, group: str) -> None:
        assert address_group(address) == group

    @pytest.mark.anyio
    async def test_header_that_is_not_text_is_not_a_500(self, store: _Store) -> None:
        assert (await _send(AuthMiddleware(_ok, _SECRET), new_key()[1], "\xff"))[0] == 401

    @pytest.mark.anyio
    async def test_without_a_trusted_header_the_connection_counts(self, store: _Store) -> None:
        """With no trusted headers, a caller can't choose the address it counts under."""
        app = AuthMiddleware(_ok, _SECRET, ip_headers=[])
        for n in range(MAX_FAILURES):
            await _send(app, new_key()[1], f"203.0.113.{n}")
        assert (await _send(app, new_key()[1], "203.0.113.99"))[0] == 429
        assert (await _send(app, new_key()[1], "203.0.113.99", client="10.0.0.2"))[0] == 401


@pytest.mark.parametrize(("ip_headers", "warns"), [([], False), (["X-Real-IP"], True)])
def test_no_warning_about_headers_when_none_are_expected(
    ip_headers: list[str], warns: bool, caplog: pytest.LogCaptureFixture
) -> None:
    proxy = OAuthProxyMiddleware(
        _ok,
        endpoints={"authorization_endpoint": "https://x/a", "token_endpoint": "https://x/t"},
        ip_headers=ip_headers,
    )
    for _ in range(5):
        proxy._check_ip_header_fallback({"client": ("10.0.0.1", 1)}, "10.0.0.1")
    assert ("fell back" in caplog.text) is warns


def test_server_passes_the_headers_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server_mod, "AUTH_REQUIRED", True)
    monkeypatch.setattr(server_mod, "JWT_SECRET", _SECRET)
    monkeypatch.setattr(server_mod, "OAUTH_ISSUER", "")
    monkeypatch.setattr(server_mod, "OAUTH_PROXY_IP_HEADERS", ["X-Real-IP"])
    assert server_mod._wrap_with_auth(_ok)._ip_headers == ["X-Real-IP"]


def test_memory_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(failed_keys, "_MAX_TRACKED", 3)
    failed = FailedKeys()
    for n in range(5):
        failed.failed(f"10.0.0.{n}", "h")
        failed.worked(f"h{n}")
    assert list(failed._failures) == ["10.0.0.2", "10.0.0.3", "10.0.0.4"]
    assert list(failed._working) == ["h2", "h3", "h4"]
    # What's still in use stays; the one idle longest goes.
    failed.failed("10.0.0.2", "h")
    failed.failed("10.0.0.5", "h")
    failed.worked("h2")
    failed.worked("h5")
    assert list(failed._failures) == ["10.0.0.4", "10.0.0.2", "10.0.0.5"]
    assert list(failed._working) == ["h4", "h2", "h5"]


@pytest.mark.anyio
async def test_outside_the_secret_path_nothing_is_checked(store: _Store) -> None:
    app = AuthMiddleware(_ok, _SECRET, mount_path="/m")
    working = store.add()
    assert (await _send(app, working, path="/mcp"))[0] == 404
    assert (await _send(app, new_key()[1], path="/other/mcp"))[0] == 404
    assert store.lookups == 0
    assert (await _send(app, working, path="/m/mcp"))[0] == 200
