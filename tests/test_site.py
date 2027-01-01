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
"""Signing in on the site, against a stand-in for the sign-in provider."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import threading
import time
import urllib.parse
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httpx2
import jwt
import psycopg
import pytest
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.responses import PlainTextResponse

from mcp_awareness import server as server_mod
from mcp_awareness import site as site_mod
from mcp_awareness.postgres_store import PostgresStore
from mcp_awareness.schema import now_utc

from .conftest import TEST_OWNER

SITE = "https://my.example.com"
CLIENT = "site-client"
SECRET = "site-secret"
JWT_SECRET = "x" * 40
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class Provider:
    """What the stand-in answers; tests change it."""

    def __init__(self, port: int) -> None:
        self.issuer = f"http://127.0.0.1:{port}"
        self.config: dict[str, Any] = {
            "authorization_endpoint": f"{self.issuer}/authorize",
            "token_endpoint": f"{self.issuer}/token",
            "jwks_uri": f"{self.issuer}/jwks",
            "code_challenge_methods_supported": ["S256"],
            "authorization_response_iss_parameter_supported": True,
        }
        self.down = False
        self.token_status = 200
        self.token_reply: dict[str, Any] = {}
        self.redeemed: dict[str, str] = {}

    def id_token(self, nonce: str, **claims: Any) -> str:
        payload = {
            "iss": self.issuer,
            "aud": CLIENT,
            "sub": "user_1",
            "nonce": nonce,
            "email": "pat@example.com",
            "email_verified": True,
            "iat": now_utc(),
            "exp": now_utc() + timedelta(minutes=5),
            **claims,
        }
        payload = {name: value for name, value in payload.items() if value is not None}
        return jwt.encode(payload, KEY, algorithm="RS256", headers={"kid": "k"})


@pytest.fixture
def provider() -> Iterator[Provider]:
    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status: int, data: Any) -> None:
            body = json.dumps(data).encode()
            self.send_response(503 if fake.down else status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
            keys = {"keys": [{**jwk, "kid": "k", "use": "sig", "alg": "RS256"}]}
            self._reply(200, keys if self.path == "/jwks" else fake.config)

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            fake.redeemed = dict(urllib.parse.parse_qsl(body))
            self._reply(fake.token_status, fake.token_reply)

        def log_message(self, *_: Any) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    fake = Provider(httpd.server_port)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield fake
    httpd.shutdown()
    httpd.server_close()


def _app(provider: Provider, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The server's own wiring around an inner app that says it was reached."""
    _settings(provider, monkeypatch)
    auth = server_mod._wrap_with_auth(PlainTextResponse("reached"))
    return server_mod._wrap_with_site(auth, auth)


def _settings(provider: Provider, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "AUTH_REQUIRED": True,
        "MOUNT_PATH": "",  # test_integration.py can leave one set
        "JWT_SECRET": JWT_SECRET,
        "OAUTH_ISSUER": provider.issuer,
        "OAUTH_JWKS_URI": "",
        "SITE_URL": SITE,
        "SITE_CLIENT_ID": CLIENT,
        "SITE_CLIENT_SECRET": SECRET,
    }.items():
        monkeypatch.setattr(server_mod, name, value)


@pytest.fixture
async def browser(
    store: PostgresStore, pg_dsn: str, provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx2.AsyncClient]:
    monkeypatch.setattr(server_mod, "store", store)
    store.create_user_if_not_exists(TEST_OWNER, "pat@example.com", "Pat", "user_1", provider.issuer)
    transport = httpx2.ASGITransport(app=_app(provider, monkeypatch))
    async with httpx2.AsyncClient(transport=transport, base_url=SITE) as client:
        yield client
    with psycopg.connect(pg_dsn) as conn:
        conn.execute("DELETE FROM users WHERE id = %s", (TEST_OWNER,))


@pytest.fixture(autouse=True)
def _no_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests are about the server's own pages, even where the real one is installed."""
    monkeypatch.setattr(site_mod, "PAGE_FOLDER", Path("/nowhere"))


async def _start(browser: httpx2.AsyncClient, path: str = "/site/signin") -> dict[str, str]:
    """Choose "Sign in"; returns what the provider is sent."""
    reply = await browser.get(path)
    assert reply.status_code == 303
    return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(reply.headers["location"]).query))


async def _finish(
    browser: httpx2.AsyncClient, provider: Provider, sent: dict[str, str], **changes: str | None
) -> httpx2.Response:
    """Come back from the provider."""
    if not provider.token_reply:
        provider.token_reply = {
            "id_token": provider.id_token(sent["nonce"]),
            "access_token": "opaque",
        }
    params = {"code": "abc", "state": sent["state"], "iss": provider.issuer, **changes}
    return await browser.get(
        "/site/callback", params={k: v for k, v in params.items() if v is not None}
    )


def _sessions(dsn: str) -> list[tuple[Any, ...]]:
    with psycopg.connect(dsn) as conn:
        return conn.execute("SELECT token_hash, owner_id FROM site_sessions").fetchall()


pytestmark = pytest.mark.anyio


async def test_sign_in_and_out(
    browser: httpx2.AsyncClient, provider: Provider, pg_dsn: str
) -> None:
    assert (await browser.get("/site/me")).status_code == 401
    sent = await _start(browser, "/site/signin?return=/requests%3Fid%3D4")
    assert sent["client_id"] == CLIENT
    assert sent["redirect_uri"] == f"{SITE}/site/callback"
    assert sent["scope"] == "openid profile email"
    assert sent["code_challenge_method"] == "S256"

    reply = await _finish(browser, provider, sent)
    assert (reply.status_code, reply.headers["location"]) == (303, "/requests?id=4")
    cookies = reply.headers.get_list("set-cookie")
    (session,) = [c for c in cookies if c.startswith("__Host-awareness=")]
    attributes = {part.strip().lower() for part in session.split(";")[1:]}
    assert attributes >= {"path=/", "secure", "httponly", "samesite=lax", "max-age=604800"}
    assert not any(a.startswith("domain") for a in attributes)
    assert site_mod.SIGN_IN_COOKIE not in browser.cookies

    # The code went to the provider with our secret and the proof that we started this.
    assert (provider.redeemed["code"], provider.redeemed["client_secret"]) == ("abc", SECRET)
    digest = hashlib.sha256(provider.redeemed["code_verifier"].encode()).digest()
    assert sent["code_challenge"] == base64.urlsafe_b64encode(digest).rstrip(b"=").decode()

    me = await browser.get("/site/me")
    assert me.json() == {"name": "Pat", "agents": True}
    assert me.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in me.headers["content-security-policy"]
    assert me.headers["referrer-policy"] == "same-origin"
    assert me.headers["strict-transport-security"] == "max-age=31536000"
    # The same user as in the chat apps, and the database can't give the cookie away.
    token = browser.cookies[site_mod.SESSION_COOKIE]
    assert _sessions(pg_dsn) == [(hashlib.sha256(token.encode()).hexdigest(), TEST_OWNER)]

    out = await browser.post("/site/signout", headers={"Origin": SITE})
    assert out.status_code == 303
    assert site_mod.SESSION_COOKIE not in browser.cookies
    assert _sessions(pg_dsn) == []
    browser.cookies.set(site_mod.SESSION_COOKIE, token)
    assert (await browser.get("/site/me")).status_code == 401


async def test_the_front_page(
    browser: httpx2.AsyncClient,
    provider: Provider,
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = await browser.get("/")
    assert (out.status_code, "You&#x27;re not signed in" in out.text) == (200, True)
    assert 'href="/site/signin"' in out.text
    with psycopg.connect(pg_dsn) as conn:
        conn.execute("UPDATE users SET display_name = '<b>Pat</b>' WHERE id = %s", (TEST_OWNER,))
    await _finish(browser, provider, await _start(browser))
    page = await browser.get("/")
    assert page.status_code == 200
    assert "signed in as &lt;b&gt;Pat&lt;/b&gt;." in page.text
    button = '<form method="post" action="/site/signout"><button>Sign out</button></form>'
    assert button in page.text
    assert "/site/signin" not in page.text
    assert page.headers["cache-control"] == "no-store"
    with psycopg.connect(pg_dsn) as conn:
        conn.execute("UPDATE users SET display_name = NULL WHERE id = %s", (TEST_OWNER,))
    assert "signed in as pat@example.com." in (await browser.get("/")).text
    assert (await browser.head("/")).status_code == 200
    assert (await browser.head("/site/callback")).status_code == 405

    def fail(*_: Any) -> None:
        raise psycopg.OperationalError("down")

    monkeypatch.setattr(server_mod.store, "get_site_session", fail)
    down = await browser.get("/")
    assert (down.status_code, "reload this page" in down.text) == (503, True)
    assert "/site/signin" not in down.text
    monkeypatch.setattr(server_mod.store, "delete_site_session", fail)
    still = await browser.post("/site/signout", headers={"Origin": SITE})
    assert (still.status_code, button in still.text) == (503, True)


async def test_only_a_browser_sign_in_counts(
    browser: httpx2.AsyncClient, provider: Provider
) -> None:
    """What agents hold opens nothing here, sent as a token or as the cookie."""
    exp = now_utc() + timedelta(minutes=5)
    signed = jwt.encode({"sub": TEST_OWNER, "exp": exp}, JWT_SECRET, algorithm="HS256")
    for token in (signed, provider.id_token("n")):
        headers = {"Authorization": f"Bearer {token}"}
        assert (await browser.get("/site/me", headers=headers)).status_code == 401
        headers["Cookie"] = f"{site_mod.SESSION_COOKIE}={token}"
        assert (await browser.get("/site/me", headers=headers)).status_code == 401
    # The two are kept apart: no MCP on the site's address, no site on the other one.
    bearer = {"Authorization": f"Bearer {signed}"}
    assert (await browser.get("/mcp", headers=bearer)).status_code == 404
    other = await browser.get("https://mcp.example.com/site/me", headers=bearer)
    assert other.text == "reached"
    # However the address is written, it's the site's.
    for host in ("MY.example.com:443", "my.example.com.", "my.example.com:8420"):
        same = await browser.get("/mcp", headers={**bearer, "Host": host})
        assert same.status_code == 404


@pytest.mark.parametrize("configured", ["", "/"])
async def test_a_provider_whose_issuer_ends_in_a_slash(
    browser: httpx2.AsyncClient,
    provider: Provider,
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
    configured: str,
) -> None:
    """Auth0's does. The user linked without it is found."""
    issuer = provider.issuer
    provider.issuer = issuer + configured
    app = _app(provider, monkeypatch)
    provider.issuer = issuer + "/"
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=SITE) as client:
        assert (await _finish(client, provider, await _start(client))).status_code == 303
    assert [owner for _, owner in _sessions(pg_dsn)] == [TEST_OWNER]


@pytest.mark.parametrize(
    "changes",
    [
        {"code": None, "error": "access_denied"},
        {"iss": "https://other.example.com"},
        {"iss": None},
    ],
)
async def test_a_wrong_answer_signs_nobody_in(
    browser: httpx2.AsyncClient, provider: Provider, pg_dsn: str, changes: dict[str, str | None]
) -> None:
    sent = await _start(browser)
    reply = await _finish(browser, provider, sent, **changes)
    assert reply.status_code == 400
    assert provider.redeemed == {}
    assert _sessions(pg_dsn) == []
    # That try is over, even with the right answer.
    assert (await _finish(browser, provider, sent)).status_code == 400


@pytest.mark.parametrize("state", ["wrong", None, "é"])
async def test_a_stray_answer_changes_nothing(
    browser: httpx2.AsyncClient,
    provider: Provider,
    caplog: pytest.LogCaptureFixture,
    state: str | None,
) -> None:
    """Any link can lead to the callback, so it can't end a sign-in that's under way."""
    caplog.set_level("INFO")
    sent = await _start(browser)
    stray = await _finish(browser, provider, sent, state=state, error="server_error")
    assert stray.status_code == 400
    assert "for another sign-in (error: 'server_error')" in caplog.text
    assert provider.redeemed == {}
    assert (await _finish(browser, provider, sent)).status_code == 303


async def test_a_sign_in_that_took_too_long(
    browser: httpx2.AsyncClient, provider: Provider, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    reply = await browser.get("/site/signin")
    (cookie,) = reply.headers.get_list("set-cookie")
    assert "max-age=1800;" in cookie.lower()
    browser.cookies.clear()  # as the browser does after that
    late = await browser.get("/site/callback?code=abc&state=x")
    assert late.status_code == 400
    assert "taken too long" in late.text
    assert 'href="/site/signin"' in late.text
    assert "too late" in caplog.text


@pytest.mark.parametrize("cookie", ["x", "a.b.c.d.0", ".".join(["A" * 43] * 4)])
async def test_a_sign_in_cookie_that_isnt_ours(
    browser: httpx2.AsyncClient, caplog: pytest.LogCaptureFixture, cookie: str
) -> None:
    caplog.set_level("INFO")
    browser.cookies.set(site_mod.SIGN_IN_COOKIE, cookie)
    assert (await browser.get("/site/callback?code=abc&state=a")).status_code == 400
    assert "isn't one of ours" in caplog.text


async def test_reloading_after_signing_in(
    browser: httpx2.AsyncClient, provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = await _start(browser)
    await _finish(browser, provider, sent)
    again = await _finish(browser, provider, sent)
    assert (again.status_code, again.headers["location"]) == (303, "/")
    assert (await browser.get("/site/me")).status_code == 200

    def fail(*_: Any) -> None:
        raise psycopg.OperationalError("down")

    monkeypatch.setattr(server_mod.store, "get_site_session", fail)
    assert (await _finish(browser, provider, sent)).status_code == 503


async def test_the_code_stays_out_of_the_access_log(
    browser: httpx2.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    uvicorn.Config(PlainTextResponse("x"))  # sets logging up again, as at startup
    log = logging.getLogger("uvicorn.access")
    log.addHandler(caplog.handler)
    for path in ("/site/callback?code=abc&state=x", "/site/signin?return=/a"):
        log.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:1", "GET", path, "1.1", 303)
    log.removeHandler(caplog.handler)
    assert '"GET /site/callback HTTP/1.1" 303' in caplog.text
    assert "abc" not in caplog.text
    assert "/site/signin?return=/a" in caplog.text


async def test_a_made_up_cookie_is_nobody(
    browser: httpx2.AsyncClient, provider: Provider, pg_dsn: str
) -> None:
    """Even where row-level security doesn't apply, as for these tests' superuser."""
    await _finish(browser, provider, await _start(browser))
    assert len(_sessions(pg_dsn)) == 1
    browser.cookies.clear()
    browser.cookies.set(site_mod.SESSION_COOKIE, "A" * 43)
    assert (await browser.get("/site/me")).status_code == 401


@pytest.mark.parametrize(("ahead", "status"), [(5, 303), (50, 303), (300, 400)])
async def test_the_providers_clock_is_ahead(
    browser: httpx2.AsyncClient, provider: Provider, ahead: int, status: int
) -> None:
    sent = await _start(browser)
    issued = now_utc() + timedelta(seconds=ahead)
    provider.token_reply = {
        "id_token": provider.id_token(sent["nonce"], iat=issued),
        "access_token": "opaque",
    }
    assert (await _finish(browser, provider, sent)).status_code == status


async def test_another_browser_cant_finish_it(
    browser: httpx2.AsyncClient, provider: Provider, pg_dsn: str
) -> None:
    sent = await _start(browser)
    browser.cookies.clear()
    assert (await _finish(browser, provider, sent)).status_code == 400
    assert _sessions(pg_dsn) == []


@pytest.mark.parametrize(
    "claims",
    [
        {"nonce": "another sign-in's"},
        {"nonce": None},
        {"aud": "another-app"},
        {"aud": [CLIENT, "another-app"], "azp": "another-app"},
        {"iss": "https://other.example.com"},
        {"exp": 1},
        None,
    ],
)
async def test_a_bad_id_token_signs_nobody_in(
    browser: httpx2.AsyncClient, provider: Provider, pg_dsn: str, claims: dict[str, Any] | None
) -> None:
    sent = await _start(browser)
    provider.token_reply = {"access_token": "opaque"}
    if claims is not None:
        provider.token_reply["id_token"] = provider.id_token(**{"nonce": sent["nonce"], **claims})
    assert (await _finish(browser, provider, sent)).status_code == 400
    assert _sessions(pg_dsn) == []


async def test_the_provider_refuses_the_code(
    browser: httpx2.AsyncClient, provider: Provider, caplog: pytest.LogCaptureFixture
) -> None:
    provider.token_status, provider.token_reply = 401, {"error": "invalid_client"}
    assert (await _finish(browser, provider, await _start(browser))).status_code == 400
    assert "invalid_client" in caplog.text
    assert SECRET not in caplog.text


@pytest.mark.parametrize(("verified", "logged"), [(True, "yes"), (False, "no")])
async def test_someone_without_a_user_is_refused(
    browser: httpx2.AsyncClient,
    provider: Provider,
    pg_dsn: str,
    caplog: pytest.LogCaptureFixture,
    verified: bool,
    logged: str,
) -> None:
    sent = await _start(browser)
    stranger = provider.id_token(
        sent["nonce"], sub="user_2", email="sam@example.com", email_verified=verified
    )
    provider.token_reply = {"id_token": stranger, "access_token": "opaque"}
    assert (await _finish(browser, provider, sent)).status_code == 403
    assert _sessions(pg_dsn) == []
    # The log says why, without the email itself.
    assert f"'user_2' from {provider.issuer}" in caplog.text
    assert f"(verified email in the ID token: {logged})" in caplog.text
    assert "sam@example.com" not in caplog.text


async def test_the_provider_is_down(browser: httpx2.AsyncClient, provider: Provider) -> None:
    provider.down = True
    down = await browser.get("/site/signin")
    assert (down.status_code, down.headers["retry-after"]) == (503, "60")
    # It's asked again at the next try, and an outage halfway isn't the user's mistake.
    provider.down = False
    sent = await _start(browser)
    provider.down = True
    assert (await _finish(browser, provider, sent)).status_code == 503


async def test_signing_keys_cant_be_fetched(
    browser: httpx2.AsyncClient, provider: Provider
) -> None:
    provider.config["jwks_uri"] = "http://127.0.0.1:9/jwks"
    assert (await _finish(browser, provider, await _start(browser))).status_code == 503


@pytest.mark.parametrize("plain", ["authorization_endpoint", "token_endpoint"])
async def test_the_secret_never_goes_over_plain_http(
    browser: httpx2.AsyncClient, provider: Provider, monkeypatch: pytest.MonkeyPatch, plain: str
) -> None:
    for endpoint in ("authorization_endpoint", "token_endpoint"):
        provider.config[endpoint] = "https://auth.example.com/x"
    provider.config[plain] = "http://auth.example.com/x"
    app = browser._transport.app  # type: ignore[attr-defined]
    app._issuer = "https://auth.example.com"
    monkeypatch.setattr(site_mod, "_fetch_json", lambda _: provider.config)
    assert (await browser.get("/site/signin")).status_code == 503


async def test_a_stalled_provider_holds_up_nobody_else(
    browser: httpx2.AsyncClient, provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _finish(browser, provider, await _start(browser))
    app = browser._transport.app  # type: ignore[attr-defined]
    monkeypatch.setattr(site_mod, "_PROVIDER_TIMEOUT", 0.5)
    release = threading.Event()
    try:
        for _ in range(4):
            app._provider_threads.submit(release.wait, 30)
        # People who are signed in don't notice; signing in gives up in time.
        assert (await browser.get("/site/me")).status_code == 200
        assert (await browser.get("/site/signin")).status_code == 503
    finally:
        release.set()
    assert (await browser.get("/site/signin")).status_code == 303


async def test_one_stalled_reply_doesnt_block_the_next_sign_in(
    browser: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = browser._transport.app  # type: ignore[attr-defined]
    fetch = site_mod._fetch_json
    stalled, release = threading.Event(), threading.Event()

    def stall_once(request: Any) -> dict[str, Any]:
        if not stalled.is_set():
            stalled.set()
            release.wait(30)
        return fetch(request)

    monkeypatch.setattr(site_mod, "_fetch_json", stall_once)
    first = app._provider_threads.submit(app._find_provider)
    try:
        assert stalled.wait(5)
        monkeypatch.setattr(site_mod, "_PROVIDER_TIMEOUT", 2)
        assert (await browser.get("/site/signin")).status_code == 303
    finally:
        release.set()
    first.result(10)


@pytest.mark.parametrize(
    ("limit", "value"), [("_PROVIDER_MAX_BYTES", 10), ("_PROVIDER_TIMEOUT", 0.2)]
)
async def test_a_reply_too_long_or_too_slow(
    monkeypatch: pytest.MonkeyPatch, limit: str, value: float
) -> None:
    """A reply that trickles in never hits the timeout, which is for each read."""

    class Trickle:
        def __enter__(self) -> Trickle:
            return self

        def __exit__(self, *_: Any) -> None:
            pass

        def read1(self, _: int) -> bytes:
            time.sleep(0.02)
            return b" "

    monkeypatch.setattr(site_mod, limit, value)
    monkeypatch.setattr(site_mod.urllib.request, "urlopen", lambda *_, **__: Trickle())
    with pytest.raises(ValueError, match="too long or too slow"):
        site_mod._fetch_json(MagicMock())


@pytest.mark.parametrize("config", [[], {"jwks_uri": "x"}])
async def test_the_provider_answers_nonsense(
    browser: httpx2.AsyncClient, provider: Provider, config: Any
) -> None:
    provider.config = config
    assert (await browser.get("/site/signin")).status_code == 503


async def test_the_database_is_down(
    browser: httpx2.AsyncClient,
    provider: Provider,
    store: PostgresStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*_: Any) -> None:
        raise psycopg.OperationalError("down")

    sent = await _start(browser)
    with monkeypatch.context() as broken:
        broken.setattr(store, "create_site_session", fail)
        assert (await _finish(browser, provider, sent)).status_code == 503
    provider.token_reply = {}
    await _finish(browser, provider, await _start(browser))
    with monkeypatch.context() as broken:
        broken.setattr(store, "get_site_session", fail)
        broken.setattr(store, "delete_site_session", fail)
        me = await browser.get("/site/me")
        assert (me.status_code, me.json()["error"]["code"]) == (503, "unavailable")
        assert me.headers["retry-after"] == "5"
        out = await browser.post("/site/signout", headers={"Origin": SITE})
        assert out.status_code == 503
    assert (await browser.get("/site/me")).status_code == 200


@pytest.mark.parametrize(
    "path",
    [
        "//evil.example.com",
        "/\\evil.example.com",
        "/\t/evil.example.com",
        "https://evil.example.com",
        "/site/signin",
        "/a\r\nSet-Cookie: x=y",
        "/" + "a" * 501,
        "",
    ],
)
async def test_it_returns_only_to_the_site(
    browser: httpx2.AsyncClient, provider: Provider, path: str
) -> None:
    sent = await _start(browser, "/site/signin?" + urllib.parse.urlencode({"return": path}))
    assert (await _finish(browser, provider, sent)).headers["location"] == "/"
    # Nor when the cookie says so.
    evil = base64.urlsafe_b64encode(path.encode()).rstrip(b"=").decode()
    for forged in (evil, "_w"):
        sent = await _start(browser)
        kept = browser.cookies[site_mod.SIGN_IN_COOKIE].rsplit(".", 1)[0]
        browser.cookies.clear()
        browser.cookies.set(site_mod.SIGN_IN_COOKIE, f"{kept}.{forged}", "my.example.com")
        provider.token_reply = {}
        assert (await _finish(browser, provider, sent)).headers["location"] == "/"


async def test_another_site_cant_sign_you_out(
    browser: httpx2.AsyncClient, provider: Provider
) -> None:
    await _finish(browser, provider, await _start(browser))
    for headers in ({}, {"Origin": "https://ntfy.example.com"}, {"Origin": "null"}):
        assert (await browser.post("/site/signout", headers=headers)).status_code == 403
    assert (await browser.get("/site/signout")).status_code == 405
    assert (await browser.get("/site/me")).status_code == 200
    # Without a cookie there's nothing to end.
    browser.cookies.clear()
    out = await browser.post("/site/signout", headers={"Origin": SITE})
    assert out.status_code == 303


async def test_too_many_tries(browser: httpx2.AsyncClient) -> None:
    for _ in range(site_mod._SIGN_IN_RATE):
        assert (await browser.get("/site/signin")).status_code == 303
    refused = await browser.get("/site/signin")
    assert (refused.status_code, refused.headers["retry-after"]) == (429, "60")
    assert (await browser.get("/site/callback")).status_code == 429
    other = await browser.get("/site/signin", headers={"CF-Connecting-IP": "192.0.2.1"})
    assert other.status_code == 303


async def test_one_ipv6_network_is_one_address(browser: httpx2.AsyncClient) -> None:
    for n in range(site_mod._SIGN_IN_RATE):
        await browser.get("/site/signin", headers={"CF-Connecting-IP": f"2001:db8::{n:x}"})
    reply = await browser.get("/site/signin", headers={"CF-Connecting-IP": "2001:db8::ffff"})
    assert reply.status_code == 429


async def test_the_name_shown(browser: httpx2.AsyncClient, provider: Provider, pg_dsn: str) -> None:
    await _finish(browser, provider, await _start(browser))
    for column, expected in (("display_name", "pat@example.com"), ("email", TEST_OWNER)):
        with psycopg.connect(pg_dsn) as conn:
            conn.execute(f"UPDATE users SET {column} = NULL WHERE id = %s", (TEST_OWNER,))
        assert (await browser.get("/site/me")).json() == {"name": expected, "agents": True}


async def test_a_session_ends(browser: httpx2.AsyncClient, provider: Provider, pg_dsn: str) -> None:
    await _finish(browser, provider, await _start(browser))
    first = _sessions(pg_dsn)
    # Signing in again in the same browser replaces it.
    provider.token_reply = {}
    await _finish(browser, provider, await _start(browser))
    second = _sessions(pg_dsn)
    assert len(second) == 1
    assert second != first

    with psycopg.connect(pg_dsn) as conn:
        conn.execute("UPDATE users SET deleted = now() WHERE id = %s", (TEST_OWNER,))
    assert (await browser.get("/site/me")).status_code == 401
    with psycopg.connect(pg_dsn) as conn:
        conn.execute("UPDATE users SET deleted = NULL WHERE id = %s", (TEST_OWNER,))
    assert (await browser.get("/site/me")).status_code == 200
    with psycopg.connect(pg_dsn) as conn:
        conn.execute("UPDATE site_sessions SET expires = now()")
    assert (await browser.get("/site/me")).status_code == 401
    # The next sign-in, in any browser, clears it away.
    browser.cookies.clear()
    provider.token_reply = {}
    await _finish(browser, provider, await _start(browser))
    assert len(_sessions(pg_dsn)) == 1


async def test_a_provider_without_the_extras(
    browser: httpx2.AsyncClient, provider: Provider
) -> None:
    """PKCE and the issuer in the answer are used only if the provider has them."""
    del provider.config["code_challenge_methods_supported"]
    del provider.config["authorization_response_iss_parameter_supported"]
    provider.config["authorization_endpoint"] += "?tenant=1"
    sent = await _start(browser)
    assert "code_challenge" not in sent
    assert sent["tenant"] == "1"
    assert (await _finish(browser, provider, sent, iss=None)).status_code == 303
    assert "code_verifier" not in provider.redeemed


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://My.example.com/", "https://my.example.com"),
        ("https://my.example.com:443", "https://my.example.com"),
        ("http://localhost:8421", "http://localhost:8421"),
        ("http://my.example.com", None),
        ("my.example.com", None),
        ("https://my.example.com/site", None),
        ("https://pat@my.example.com", None),
        ("https://", None),
        ("https://my.example.com:0443", "https://my.example.com"),
        ("https://xn--mnchen-3ya.example.com", "https://xn--mnchen-3ya.example.com"),
        ("https://münchen.example.com", None),
        ("https://my.example.com:abc", None),
        ("https://my.example.com:99999", None),
        ("https://my.example.com:", None),
        ("https://my.example.com ", None),
    ],
)
async def test_the_address(url: str, expected: str | None) -> None:
    if expected is None:
        with pytest.raises(ValueError, match="AWARENESS_SITE_URL"):
            site_mod.check_url(url)
    else:
        assert site_mod.check_url(url) == expected


async def test_settings(provider: Provider, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server_mod, "OAUTH_USER_CLAIM", "username")
    monkeypatch.setattr(server_mod, "OAUTH_PROXY_IP_HEADERS", ["X-Real-IP"])
    app = _app(provider, monkeypatch)
    assert isinstance(app, site_mod.SiteMiddleware)
    assert (app._user_claim, app._ip_headers) == ("username", ["X-Real-IP"])
    monkeypatch.setattr(server_mod, "OAUTH_JWKS_URI", "https://auth.example.com/keys")
    app = server_mod._wrap_with_site(app, app.app)
    assert app._find_provider().validator._jwks_uri == "https://auth.example.com/keys"

    monkeypatch.setattr(server_mod, "PUBLIC_URL", "https://my.example.com:8443/x")
    with pytest.raises(ValueError, match="an address of its own"):
        server_mod._wrap_with_site(app, app)
    # Off unless it has an address.
    monkeypatch.setattr(server_mod, "SITE_URL", "")
    assert server_mod._wrap_with_site(app, app) is app


@pytest.mark.parametrize(
    "missing", ["AUTH_REQUIRED", "OAUTH_ISSUER", "SITE_CLIENT_ID", "SITE_CLIENT_SECRET"]
)
async def test_a_setting_is_missing(
    provider: Provider, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    app = _app(provider, monkeypatch)
    monkeypatch.setattr(server_mod, missing, "")
    with pytest.raises(ValueError, match=f"AWARENESS_{missing}"):
        server_mod._wrap_with_site(app, app)


@pytest.mark.parametrize("mount_path", ["", "/secret"])
async def test_the_server_runs_with_the_site_in_front(
    provider: Provider, monkeypatch: pytest.MonkeyPatch, mount_path: str
) -> None:
    _settings(provider, monkeypatch)
    monkeypatch.setattr(server_mod, "TRANSPORT", "streamable-http")
    monkeypatch.setattr(server_mod, "MOUNT_PATH", mount_path)
    monkeypatch.setattr(server_mod.mcp, "streamable_http_app", lambda **_: MagicMock())
    with patch("uvicorn.Config") as config, patch("anyio.run"):
        server_mod._run()
    assert isinstance(config.call_args.args[0].app.app, site_mod.SiteMiddleware)
