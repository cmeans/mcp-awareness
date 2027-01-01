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

"""Tests for OAuth 2.1 resource server (JWKS validation, auto-provisioning, metadata)."""

from __future__ import annotations

import asyncio
import base64
import http.server
import json
import os
import select
import socket
import ssl
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from email.message import Message
from typing import Any
from unittest.mock import MagicMock
from urllib.error import HTTPError

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
)

from mcp_awareness.middleware import AuthMiddleware, WellKnownMiddleware
from mcp_awareness.oauth import OAuthTokenValidator

# ---------------------------------------------------------------------------
# RSA key pair for testing
# ---------------------------------------------------------------------------

_TEST_PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_TEST_PUBLIC_KEY = _TEST_PRIVATE_KEY.public_key()

TEST_ISSUER = "https://auth.example.com"
TEST_AUDIENCE = "awareness-test"
TEST_OWNER = "test-owner"


def _make_token(
    sub: str = TEST_OWNER,
    issuer: str = TEST_ISSUER,
    audience: str = TEST_AUDIENCE,
    email: str | None = None,
    name: str | None = None,
    expired: bool = False,
    future_iat: bool = False,
    claims: dict[str, Any] | None = None,
) -> str:
    """Create a signed RS256 JWT for testing."""
    now = datetime.now(UTC)
    iat = now + timedelta(hours=1) if future_iat else now
    payload: dict[str, Any] = {
        "sub": sub,
        "iss": issuer,
        "aud": audience,
        "iat": iat,
        "exp": now + timedelta(hours=-1 if expired else 2),
        **(claims or {}),
    }
    if email:
        payload["email"] = email
    if name:
        payload["name"] = name

    private_pem = _TEST_PRIVATE_KEY.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    return jwt.encode(payload, private_pem, algorithm="RS256", headers={"kid": "test-kid"})


# ---------------------------------------------------------------------------
# OAuthTokenValidator tests
# ---------------------------------------------------------------------------


class TestOAuthTokenValidator:
    def _make_validator(self, audience: str = TEST_AUDIENCE) -> OAuthTokenValidator:
        validator = OAuthTokenValidator(
            issuer=TEST_ISSUER,
            audience=audience,
            user_claim="sub",
        )
        return validator

    def _mock_jwk_client(self, validator: OAuthTokenValidator) -> None:
        """Replace the signing-key cache with a mock that returns our test key."""
        mock_client = MagicMock()
        mock_client.get.return_value = jwt.PyJWK(_jwks("test-kid")["keys"][0])
        validator._signing_keys = mock_client

    def test_valid_token(self) -> None:
        validator = self._make_validator()
        self._mock_jwk_client(validator)
        token = _make_token()
        result = validator.validate(token)
        assert result["owner_id"] == TEST_OWNER

    @pytest.mark.parametrize(
        ("claims", "expected"),
        [({"client_id": "app"}, "app"), ({"azp": "app2"}, "app2"), ({}, None)],
    )
    def test_token_that_names_the_app(self, claims: dict[str, str], expected: str | None) -> None:
        validator = self._make_validator()
        self._mock_jwk_client(validator)
        assert validator.validate(_make_token(claims=claims)).get("client_id") == expected

    @pytest.mark.parametrize("configured", [TEST_ISSUER, f"{TEST_ISSUER}/"])
    @pytest.mark.parametrize("in_token", [TEST_ISSUER, f"{TEST_ISSUER}/"])
    def test_issuer_with_or_without_a_slash(self, configured: str, in_token: str) -> None:
        """Auth0's ends in one. The user stays the same either way."""
        validator = OAuthTokenValidator(configured, jwks_uri=f"{TEST_ISSUER}/keys")
        self._mock_jwk_client(validator)
        assert validator.validate(_make_token(issuer=in_token))["oauth_issuer"] == TEST_ISSUER
        for other in (f"{TEST_ISSUER}//", f"{TEST_ISSUER}/other", f"{TEST_ISSUER}.evil.com/"):
            with pytest.raises(jwt.InvalidIssuerError):
                validator.validate(_make_token(issuer=other))

    def test_token_with_null_email_and_name(self) -> None:
        validator = self._make_validator()
        self._mock_jwk_client(validator)
        result = validator.validate(_make_token(claims={"email": None, "name": None}))
        assert "email" not in result and "name" not in result

    @pytest.mark.parametrize("verified", [True, False, None])
    def test_token_that_says_if_the_email_is_verified(self, verified: bool | None) -> None:
        validator = self._make_validator()
        self._mock_jwk_client(validator)
        extra = {} if verified is None else {"email_verified": verified}
        result = validator.validate(_make_token(email="alice@example.com", claims=extra))
        expected = {True: "true", False: "false", None: None}[verified]
        assert result.get("email_verified") == expected

    def test_token_with_email_and_name(self) -> None:
        validator = self._make_validator()
        self._mock_jwk_client(validator)
        token = _make_token(email="alice@example.com", name="Alice")
        result = validator.validate(token)
        assert result["owner_id"] == TEST_OWNER
        assert result["email"] == "alice@example.com"
        assert result["name"] == "Alice"

    @pytest.mark.parametrize(
        "token",
        [
            "not-a-jwt",  # no payload segment
            "a.!!!.c",  # payload isn't base64
            "a." + base64.urlsafe_b64encode(b"not json").decode().rstrip("=") + ".c",
            "a." + base64.urlsafe_b64encode(b"[1, 2]").decode().rstrip("=") + ".c",
            "a.\u00e9.c",  # not ASCII
        ],
    )
    def test_malformed_token_is_a_decode_error_without_a_fetch(self, token: str) -> None:
        validator = self._make_validator()
        self._mock_jwk_client(validator)
        with pytest.raises(jwt.DecodeError):
            validator.validate(token)
        validator._signing_keys.get.assert_not_called()  # type: ignore[attr-defined]

    def test_expired_token_raises(self) -> None:
        validator = self._make_validator()
        self._mock_jwk_client(validator)
        token = _make_token(expired=True)
        with pytest.raises(jwt.ExpiredSignatureError):
            validator.validate(token)

    def test_leeway_is_only_for_sign_ins(self) -> None:
        """The site allows a minute's difference in clocks; agents' tokens get none."""
        validator = self._make_validator()
        self._mock_jwk_client(validator)
        just_expired = datetime.now(UTC) - timedelta(seconds=30)
        token = _make_token(claims={"exp": just_expired, "nonce": "n"})
        assert validator.validate(token, nonce="n")["owner_id"] == TEST_OWNER
        with pytest.raises(jwt.ExpiredSignatureError):
            validator.validate(token)

    def test_future_iat_raises(self) -> None:
        validator = self._make_validator()
        self._mock_jwk_client(validator)
        token = _make_token(future_iat=True)
        with pytest.raises(jwt.ImmatureSignatureError):
            validator.validate(token)

    def test_wrong_issuer_raises(self) -> None:
        validator = self._make_validator()
        self._mock_jwk_client(validator)
        token = _make_token(issuer="https://wrong-issuer.com")
        with pytest.raises(jwt.InvalidIssuerError):
            validator.validate(token)

    def test_wrong_audience_raises(self) -> None:
        validator = self._make_validator(audience="wrong-audience")
        self._mock_jwk_client(validator)
        token = _make_token()
        with pytest.raises(jwt.InvalidAudienceError):
            validator.validate(token)

    def test_missing_sub_claim_raises(self) -> None:
        validator = self._make_validator()
        self._mock_jwk_client(validator)
        # Create a token without sub
        now = datetime.now(UTC)
        payload = {
            "iss": TEST_ISSUER,
            "aud": TEST_AUDIENCE,
            "iat": now,
            "exp": now + timedelta(hours=1),
        }
        private_pem = _TEST_PRIVATE_KEY.private_bytes(
            Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()
        )
        token = jwt.encode(payload, private_pem, algorithm="RS256", headers={"kid": "test-kid"})
        with pytest.raises(jwt.InvalidTokenError, match="missing 'sub' claim"):
            validator.validate(token)

    def test_custom_user_claim(self) -> None:
        validator = OAuthTokenValidator(
            issuer=TEST_ISSUER,
            audience=TEST_AUDIENCE,
            user_claim="email",
        )
        self._mock_jwk_client(validator)
        token = _make_token(email="alice@example.com")
        result = validator.validate(token)
        assert result["owner_id"] == "alice@example.com"

    def test_explicit_jwks_uri(self) -> None:
        """Explicit jwks_uri overrides the default derived from issuer."""
        validator = OAuthTokenValidator(
            issuer=TEST_ISSUER,
            audience=TEST_AUDIENCE,
            jwks_uri="https://custom.example.com/keys",
            user_claim="sub",
        )
        assert validator._jwks_uri == "https://custom.example.com/keys"

    def test_no_audience_skips_validation(self) -> None:
        validator = OAuthTokenValidator(
            issuer=TEST_ISSUER,
            audience="",
            user_claim="sub",
        )
        self._mock_jwk_client(validator)
        token = _make_token()
        result = validator.validate(token)
        assert result["owner_id"] == TEST_OWNER

    def test_explicit_jwks_uri_skips_discovery(self) -> None:
        """When jwks_uri is provided, OIDC discovery should not be attempted."""
        from unittest.mock import patch

        explicit_uri = "https://auth.example.com/custom/jwks"
        with patch("mcp_awareness.oauth.urllib.request.urlopen") as mock_urlopen:
            validator = OAuthTokenValidator(
                issuer=TEST_ISSUER,
                audience=TEST_AUDIENCE,
                jwks_uri=explicit_uri,
            )
            mock_urlopen.assert_not_called()
        assert validator._jwks_uri == explicit_uri

    def test_oidc_discovery_extracts_jwks_uri(self) -> None:
        """When jwks_uri is empty, auto-discover from OIDC configuration."""
        from unittest.mock import patch

        discovered_uri = "https://auth.example.com/oauth2/jwks"
        oidc_config = json.dumps({"jwks_uri": discovered_uri}).encode()

        mock_resp = MagicMock()
        mock_resp.read.return_value = oidc_config
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("mcp_awareness.oauth.urllib.request.urlopen", return_value=mock_resp):
            validator = OAuthTokenValidator(
                issuer=TEST_ISSUER,
                audience=TEST_AUDIENCE,
            )
        assert validator._jwks_uri == discovered_uri

    def test_oidc_discovery_extracts_userinfo_endpoint(self) -> None:
        """OIDC discovery extracts both jwks_uri and userinfo_endpoint."""
        from unittest.mock import patch

        discovered_uri = "https://auth.example.com/oauth2/jwks"
        userinfo_uri = "https://auth.example.com/oauth2/userinfo"
        oidc_config = json.dumps(
            {
                "jwks_uri": discovered_uri,
                "userinfo_endpoint": userinfo_uri,
            }
        ).encode()

        mock_resp = MagicMock()
        mock_resp.read.return_value = oidc_config
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("mcp_awareness.oauth.urllib.request.urlopen", return_value=mock_resp):
            validator = OAuthTokenValidator(
                issuer=TEST_ISSUER,
                audience=TEST_AUDIENCE,
            )
        assert validator._jwks_uri == discovered_uri
        assert validator._userinfo_endpoint == userinfo_uri

    def test_oidc_discovery_fallback_on_failure(self) -> None:
        """When OIDC discovery fails, fall back to .well-known/jwks.json."""
        from unittest.mock import patch

        with patch(
            "mcp_awareness.oauth.urllib.request.urlopen",
            side_effect=Exception("connection refused"),
        ):
            validator = OAuthTokenValidator(
                issuer=TEST_ISSUER,
                audience=TEST_AUDIENCE,
            )
        assert validator._jwks_uri == f"{TEST_ISSUER}/.well-known/jwks.json"
        assert validator._userinfo_endpoint is None

    def test_provider_down_at_startup(self) -> None:
        """Userinfo is unavailable, not missing, until discovery works."""
        from unittest.mock import patch

        from mcp_awareness.oauth import UserinfoUnavailable

        def reply(body: dict[str, str]) -> MagicMock:
            response = MagicMock()
            response.__enter__.return_value.read.return_value = json.dumps(body).encode()
            return response

        with patch("mcp_awareness.oauth.urllib.request.urlopen") as urlopen:
            urlopen.side_effect = OSError("down")
            validator = OAuthTokenValidator(issuer=TEST_ISSUER)
            with pytest.raises(UserinfoUnavailable):
                validator.fetch_userinfo("token")
            urlopen.side_effect = [
                reply({"jwks_uri": None, "userinfo_endpoint": f"{TEST_ISSUER}/me"}),
                reply({"email": "a@example.com"}),
            ]
            assert validator.fetch_userinfo("token")["email"] == "a@example.com"

    @pytest.mark.parametrize("has_document", [True, False])
    def test_provider_without_userinfo(self, has_document: bool) -> None:
        from unittest.mock import patch

        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{"userinfo_endpoint": null}'
        not_found = HTTPError("u", 404, "not found", Message(), None)
        with patch(
            "mcp_awareness.oauth.urllib.request.urlopen",
            side_effect=[response if has_document else not_found],
        ):
            assert OAuthTokenValidator(issuer=TEST_ISSUER).fetch_userinfo("token") == {}

    def test_explicit_jwks_uri_sets_empty_userinfo(self) -> None:
        """When explicit jwks_uri is set, userinfo_endpoint is empty."""
        validator = OAuthTokenValidator(
            issuer=TEST_ISSUER,
            audience=TEST_AUDIENCE,
            jwks_uri="https://custom.example.com/keys",
        )
        assert validator._userinfo_endpoint == ""


# ---------------------------------------------------------------------------
# JWKS fetch failures (#420)
# ---------------------------------------------------------------------------


def _jwks(*kids: str) -> dict[str, Any]:
    """A JWK Set holding the test public key under each of *kids*."""
    keys = []
    for kid in kids:
        jwk = jwt.algorithms.RSAAlgorithm.to_jwk(_TEST_PUBLIC_KEY, as_dict=True)
        jwk.update({"kid": kid, "use": "sig", "alg": "RS256"})
        keys.append(jwk)
    return {"keys": keys}


def _kid_token(kid: str, issuer: str = TEST_ISSUER, expired: bool = False) -> str:
    """An RS256 token whose header names *kid*."""
    now = datetime.now(UTC)
    payload = {
        "sub": TEST_OWNER,
        "iss": issuer,
        "aud": TEST_AUDIENCE,
        "iat": now,
        "exp": now + timedelta(hours=-1 if expired else 2),
    }
    private_pem = _TEST_PRIVATE_KEY.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    return jwt.encode(payload, private_pem, algorithm="RS256", headers={"kid": kid})


# What the fake endpoint does for one request: serve a JSON value, serve raw
# bytes, answer with an HTTP status, hang past the client's timeout, drop the
# connection without answering, "trickle" a byte at a time, "drip-headers", ("slow", value) to
# serve value after 0.2 s, or ("redirect", url) to answer 302.
_Reply = dict[str, Any] | list[Any] | bytes | int | str | tuple[str, Any]


class _JwksServer:
    """A local JWKS endpoint that answers each request with the next queued reply."""

    def __init__(self, tls: ssl.SSLContext | None = None) -> None:
        self.replies: list[_Reply] = []
        self.calls = 0
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                server.calls += 1
                reply = server.replies.pop(0)
                if isinstance(reply, tuple) and reply[0] == "redirect":
                    self.send_response(302)
                    self.send_header("Location", reply[1])
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if isinstance(reply, tuple):
                    time.sleep(0.2)
                    reply = reply[1]
                if reply == "drip-headers":
                    # The status line, then header bytes too slowly to finish.
                    try:
                        self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Slow: ")
                        for _ in range(200):  # 10 s
                            self.wfile.write(b"a")
                            self.wfile.flush()
                            time.sleep(0.05)
                    except OSError:
                        pass
                    self.close_connection = True
                    return
                if reply == "trickle":
                    # Headers, then one byte at a time, too slowly to finish.
                    self.send_response(200)
                    self.send_header("Content-Length", "1000")
                    self.end_headers()
                    try:
                        for _ in range(200):  # 10 s
                            self.wfile.write(b" ")
                            self.wfile.flush()
                            time.sleep(0.05)
                    except OSError:
                        pass
                    return
                if reply == "hang":
                    time.sleep(10)
                    return
                if reply == "drop":
                    self.close_connection = True
                    return
                if isinstance(reply, int):
                    self.send_error(reply)
                    return
                body = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self.uri = f"http://127.0.0.1:{self._httpd.server_port}/jwks.json"
        if tls is not None:
            self._httpd.socket = tls.wrap_socket(self._httpd.socket, server_side=True)
            self.uri = f"https://localhost:{self._httpd.server_port}/jwks.json"
        self._thread = threading.Thread(target=self._httpd.serve_forever, args=(0.05,), daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture
def jwks_server(monkeypatch: pytest.MonkeyPatch) -> Any:
    import mcp_awareness.oauth as oauth_mod

    # Short timings, so the tests don't wait on the production values.
    # A deadline healthy local fetches meet even on a busy machine; tests that
    # need it to pass lower it with _deadline() around that step.
    monkeypatch.setattr(oauth_mod, "JWKS_FETCH_TIMEOUT", 3)
    monkeypatch.setattr(oauth_mod, "JWKS_FAILURE_BACKOFF", 0)
    monkeypatch.setattr(oauth_mod, "JWKS_REFRESH_COOLDOWN", 0)
    # No proxy unless a test sets one.
    for name in _PROXY_VARS:
        monkeypatch.delenv(name, raising=False)
    server = _JwksServer()
    yield server
    server.close()


def test_provider_is_down_when_the_server_starts(jwks_server: _JwksServer) -> None:
    """Once it's back, its keys are found where it says they are, without a restart."""
    issuer = jwks_server.uri.removesuffix("/jwks.json")
    jwks_server.replies = [503]
    validator = OAuthTokenValidator(issuer)
    assert validator.declared_issuer == issuer

    jwks_server.replies = [503, 404]  # still down
    with pytest.raises(jwt.PyJWKClientConnectionError):
        validator.validate(_kid_token("k", issuer))
    assert jwks_server.replies == []

    config = {"issuer": f"{issuer}/", "jwks_uri": f"{issuer}/oauth2/jwks"}
    jwks_server.replies = [config, _jwks("k")]
    assert validator.validate(_kid_token("k", f"{issuer}/"))["owner_id"] == TEST_OWNER
    assert validator._signing_keys.uri == f"{issuer}/oauth2/jwks"
    assert validator.declared_issuer == f"{issuer}/"

    jwks_server.replies = [_jwks("k", "k2")]  # it isn't asked again
    assert validator.validate(_kid_token("k2", issuer))["owner_id"] == TEST_OWNER


def test_provider_that_never_says_where_its_keys_are(jwks_server: _JwksServer) -> None:
    """Keys at the usual address work, and then it isn't asked again."""
    issuer = jwks_server.uri.removesuffix("/jwks.json")
    jwks_server.replies = [404, 404, _jwks("k"), _jwks("k", "k2")]
    validator = OAuthTokenValidator(issuer)
    for kid in ("k", "k2"):
        assert validator.validate(_kid_token(kid, issuer))["owner_id"] == TEST_OWNER
    assert validator._signing_keys.uri == f"{issuer}/.well-known/jwks.json"
    assert jwks_server.replies == []


def test_wrong_keys_address_found_later(jwks_server: _JwksServer) -> None:
    """It's refused if it isn't http, and asked for again until one works."""
    issuer = jwks_server.uri.removesuffix("/jwks.json")
    jwks_server.replies = [503]
    validator = OAuthTokenValidator(issuer)
    jwks_server.replies = [{"jwks_uri": "file:///etc/passwd"}]
    with pytest.raises(jwt.PyJWKClientConnectionError, match="http or https"):
        validator.validate(_kid_token("k", issuer))
    jwks_server.replies = [{"jwks_uri": f"{issuer}/old"}, 404]
    with pytest.raises(jwt.PyJWKClientConnectionError, match="404"):
        validator.validate(_kid_token("k", issuer))
    jwks_server.replies = [{"jwks_uri": f"{issuer}/new"}, _jwks("k")]
    assert validator.validate(_kid_token("k", issuer))["owner_id"] == TEST_OWNER


def test_stalled_discovery_doesnt_hold_up_the_keys(jwks_server: _JwksServer) -> None:
    """The usual address is tried meanwhile."""
    issuer = jwks_server.uri.removesuffix("/jwks.json")
    jwks_server.replies = [503]
    validator = OAuthTokenValidator(issuer)
    jwks_server.replies = ["trickle", 404, _jwks("k")]
    with pytest.raises(jwt.PyJWKClientConnectionError, match="404"):
        validator.validate(_kid_token("k", issuer))
    # It's still stalled, and isn't asked a second time.
    assert validator.validate(_kid_token("k", issuer))["owner_id"] == TEST_OWNER


def test_very_long_discovery_reply_is_refused(jwks_server: _JwksServer) -> None:
    jwks_server.replies = [b" " * (1024 * 1024 + 1)]
    validator = OAuthTokenValidator(jwks_server.uri.removesuffix("/jwks.json"))
    assert not validator.issuer_known


@pytest.mark.parametrize("own_keys_address", [True, False])
def test_metadata_has_the_issuer_as_the_provider_writes_it(
    jwks_server: _JwksServer, own_keys_address: bool
) -> None:
    """Clients may compare it letter by letter. It's asked for when it isn't known."""
    import anyio

    issuer = jwks_server.uri.removesuffix("/jwks.json")
    jwks_server.replies = [] if own_keys_address else [503]
    validator = OAuthTokenValidator(issuer, jwks_uri=jwks_server.uri if own_keys_address else "")
    app = WellKnownMiddleware(MagicMock(), issuer, find_validator=lambda: validator)

    async def advertised() -> str:
        sent: list[Any] = []

        async def send(message: Any) -> None:
            sent.append(message)

        path = "/.well-known/oauth-protected-resource"
        scope = {"type": "http", "method": "GET", "path": path, "headers": []}
        await app(scope, MagicMock(), send)
        return str(json.loads(sent[1]["body"])["authorization_servers"][0])

    jwks_server.replies = [503]
    assert anyio.run(advertised) == issuer
    jwks_server.replies = [{"issuer": f"{issuer}/", "jwks_uri": "https://a.example.com/x"}]
    assert anyio.run(advertised) == issuer  # not asked again so soon
    app._ask_provider._next = 0
    assert anyio.run(advertised) == f"{issuer}/"
    assert anyio.run(advertised) == f"{issuer}/"
    if own_keys_address:  # the configured address stays
        assert validator._jwks_uri == jwks_server.uri


def test_provider_with_another_issuer(
    jwks_server: _JwksServer, caplog: pytest.LogCaptureFixture
) -> None:
    jwks_server.replies = [{"issuer": "https://other.example.com"}]
    validator = OAuthTokenValidator(jwks_server.uri.removesuffix("/jwks.json"))
    assert validator.declared_issuer == validator.issuer
    assert "calls itself https://other.example.com" in caplog.text


_PROXY_VARS = ["http_proxy", "https_proxy", "no_proxy", "all_proxy"]
_PROXY_VARS += [name.upper() for name in _PROXY_VARS]


class _Proxy:
    """A local proxy: serves absolute-URL GETs itself, and relays CONNECT tunnels.

    ``mode`` is "serve" (answer GETs with ``jwks``, relay CONNECT) or "drip"
    (drip header bytes for 10 s, to GETs and CONNECTs alike).
    """

    def __init__(self) -> None:
        self.mode = "serve"
        self.jwks: dict[str, Any] = {}
        self.hits: list[tuple[str, str, str | None]] = []  # method, path, auth
        proxy = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _drip(self) -> None:
                try:
                    self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Slow: ")
                    for _ in range(200):
                        self.wfile.write(b"a")
                        self.wfile.flush()
                        time.sleep(0.05)
                except OSError:
                    pass
                self.close_connection = True

            def do_GET(self) -> None:
                proxy.hits.append(("GET", self.path, self.headers.get("Proxy-Authorization")))
                if proxy.mode == "drip":
                    self._drip()
                    return
                body = json.dumps(proxy.jwks).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_CONNECT(self) -> None:
                proxy.hits.append(("CONNECT", self.path, self.headers.get("Proxy-Authorization")))
                if proxy.mode == "drip":
                    self._drip()
                    return
                host, port = self.path.rsplit(":", 1)
                upstream = socket.create_connection((host, int(port)))
                self.send_response(200, "Connection established")
                self.end_headers()
                ends = [self.connection, upstream]
                try:
                    while True:
                        ready, _, _ = select.select(ends, [], [], 5)
                        if not ready:
                            return
                        for end in ready:
                            data = end.recv(65536)
                            if not data:
                                return
                            other = upstream if end is self.connection else self.connection
                            other.sendall(data)
                finally:
                    upstream.close()
                    self.close_connection = True

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self.address = f"127.0.0.1:{self._httpd.server_port}"
        threading.Thread(target=self._httpd.serve_forever, args=(0.05,), daemon=True).start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture
def proxy() -> Any:
    server = _Proxy()
    yield server
    server.close()


def _test_tls(tmp_path: Any) -> tuple[ssl.SSLContext, bytes]:
    """A server TLS context for localhost, and the PEM of the CA that signed it."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.x509.oid import NameOID

    now = datetime.now(UTC)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "awareness test CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    cert_file = tmp_path / "server.pem"
    key_file = tmp_path / "server.key"
    cert_file.write_bytes(cert.public_bytes(Encoding.PEM))
    key_file.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    server_ctx.load_cert_chain(cert_file, key_file)
    return server_ctx, ca_cert.public_bytes(Encoding.PEM)


def _trust(monkeypatch: pytest.MonkeyPatch, ca_pem: bytes) -> None:
    """Make the client's default TLS context also trust *ca_pem*."""
    import mcp_awareness.oauth as oauth_mod

    real = ssl.create_default_context

    def with_test_ca(*args: Any, **kwargs: Any) -> ssl.SSLContext:
        ctx = real(*args, **kwargs)
        ctx.load_verify_locations(cadata=ca_pem.decode())
        return ctx

    monkeypatch.setattr(oauth_mod.ssl, "create_default_context", with_test_ca)


def _wait_idle(validator: OAuthTokenValidator) -> None:
    """Wait for a background key fetch to finish."""
    deadline = time.monotonic() + 3
    while validator._signing_keys._fetching and time.monotonic() < deadline:
        time.sleep(0.01)


def _expire(validator: OAuthTokenValidator) -> None:
    """Make the cached key set stale now, without waiting for its TTL.

    Tests that wait out a short TTL count an extra fetch when a slow runner
    lets the set go stale again (#493); a refreshed set here stays fresh.
    """
    keys = validator._signing_keys
    assert keys._fetched_at is not None
    keys._fetched_at -= keys._ttl + 1


def _deadline(seconds: float) -> None:
    """Set the fetch deadline (the jwks_server fixture restores it afterward)."""
    import mcp_awareness.oauth as oauth_mod

    oauth_mod.JWKS_FETCH_TIMEOUT = seconds  # type: ignore[assignment]


def _join_worker(validator: OAuthTokenValidator) -> None:
    """Wait for an abandoned fetch worker to finish (the drip ends after 2 s)."""
    worker = validator._signing_keys._worker
    if worker is not None:
        worker.join(5)


def _wait_fetching(validator: OAuthTokenValidator) -> None:
    """Wait until a key fetch has started."""
    deadline = time.monotonic() + 3
    while not validator._signing_keys._fetching and time.monotonic() < deadline:
        time.sleep(0.01)


class TestJwksFetchFailure:
    def _make_validator(self, server: _JwksServer, ttl: float = 3600) -> OAuthTokenValidator:
        return OAuthTokenValidator(
            issuer=TEST_ISSUER,
            audience=TEST_AUDIENCE,
            jwks_uri=server.uri,
            jwks_cache_ttl=ttl,
        )

    def test_fetch_timeout_is_short(self) -> None:
        from mcp_awareness import oauth as oauth_mod

        assert oauth_mod.JWKS_FETCH_TIMEOUT == 5

    def test_hanging_endpoint_times_out(self, jwks_server: _JwksServer) -> None:
        validator = self._make_validator(jwks_server)
        jwks_server.replies = ["hang"]
        _deadline(0.3)
        start = time.monotonic()
        with pytest.raises(jwt.PyJWKClientConnectionError):
            validator.validate(_kid_token("k1"))
        assert time.monotonic() - start < 5  # the 0.3 s deadline, not the 10 s hang

    def test_silent_endpoint_doesnt_block_the_next_fetch(self, jwks_server: _JwksServer) -> None:
        """An endpoint that accepts and never answers is cut off at the deadline."""
        validator = self._make_validator(jwks_server)
        jwks_server.replies = ["hang", _jwks("k1")]
        _deadline(0.3)
        start = time.monotonic()
        with pytest.raises(jwt.PyJWKClientConnectionError):
            validator.validate(_kid_token("k1"))
        _deadline(3)
        assert validator.validate(_kid_token("k1"))["owner_id"] == TEST_OWNER
        assert time.monotonic() - start < 5  # didn't wait for the 10 s hang to end

    def test_failed_refresh_keeps_cached_keys(
        self, jwks_server: _JwksServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        """After the cache TTL, a failed refresh still validates with the old keys."""
        import logging

        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1"), "hang"]
        token = _kid_token("k1")
        assert validator.validate(token)["owner_id"] == TEST_OWNER
        _expire(validator)
        _deadline(0.3)
        with caplog.at_level(logging.WARNING, logger="mcp_awareness.oauth"):
            assert validator.validate(token)["owner_id"] == TEST_OWNER
            _wait_idle(validator)  # the refresh runs in the background
        assert jwks_server.calls == 2
        assert any("using the cached keys" in r.message for r in caplog.records)

    @pytest.mark.parametrize(
        "reply",
        [
            "drop",
            500,
            b"<html>oops</html>",
            {"keys": []},
            {"error": "server_error"},
            ["not", "an", "object"],
            {"keys": [{"kty": "bogus", "kid": "x"}]},
            {"keys": [{**_jwks("k9")["keys"][0], "use": "enc"}]},
        ],
    )
    def test_unusable_reply_keeps_cached_keys(
        self, jwks_server: _JwksServer, reply: _Reply, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A failed fetch, or a 200 with no usable signing keys, keeps the old set."""
        import mcp_awareness.oauth as oauth_mod

        monkeypatch.setattr(oauth_mod, "JWKS_FAILURE_BACKOFF", 60)
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1"), reply]
        token = _kid_token("k1")
        validator.validate(token)
        _expire(validator)
        assert validator.validate(token)["owner_id"] == TEST_OWNER
        _wait_idle(validator)
        assert validator.validate(token)["owner_id"] == TEST_OWNER
        assert jwks_server.calls == 2

    @pytest.mark.parametrize("reply", ["drop", 503, {"keys": []}, b"not json"])
    def test_unusable_reply_without_cached_keys_is_connection_error(
        self, jwks_server: _JwksServer, reply: _Reply
    ) -> None:
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [reply]
        with pytest.raises(jwt.PyJWKClientConnectionError):
            validator.validate(_kid_token("k1"))

    def test_refresh_after_ttl_picks_up_new_keys(self, jwks_server: _JwksServer) -> None:
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1"), _jwks("k2")]
        validator.validate(_kid_token("k1"))
        _expire(validator)
        assert validator.validate(_kid_token("k2"))["owner_id"] == TEST_OWNER
        assert jwks_server.calls == 2

    def test_cached_keys_are_reused(self, jwks_server: _JwksServer) -> None:
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1")]
        for _ in range(3):
            validator.validate(_kid_token("k1"))
        assert jwks_server.calls == 1

    def test_unknown_kid_triggers_fetch(self, jwks_server: _JwksServer) -> None:
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1"), _jwks("k1", "k2")]
        validator.validate(_kid_token("k1"))
        assert validator.validate(_kid_token("k2"))["owner_id"] == TEST_OWNER
        assert jwks_server.calls == 2

    def test_unknown_kid_after_successful_refresh_is_invalid(
        self, jwks_server: _JwksServer
    ) -> None:
        """A kid the provider doesn't publish is a bad token (401), not an outage."""
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1"), _jwks("k1")]
        validator.validate(_kid_token("k1"))
        with pytest.raises(jwt.PyJWKClientError) as excinfo:
            validator.validate(_kid_token("other"))
        assert not isinstance(excinfo.value, jwt.PyJWKClientConnectionError)

    def test_unknown_kid_when_refresh_fails_keeps_cached_keys(
        self, jwks_server: _JwksServer
    ) -> None:
        """Can't fetch the new key: a connection error, and the old keys still work."""
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1"), 503]
        validator.validate(_kid_token("k1"))
        with pytest.raises(jwt.PyJWKClientConnectionError):
            validator.validate(_kid_token("k2"))
        assert validator.validate(_kid_token("k1"))["owner_id"] == TEST_OWNER
        assert jwks_server.calls == 2

    def test_unknown_kid_during_cooldown_doesnt_fetch(
        self, jwks_server: _JwksServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import mcp_awareness.oauth as oauth_mod

        monkeypatch.setattr(oauth_mod, "JWKS_REFRESH_COOLDOWN", 60)
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1")]
        validator.validate(_kid_token("k1"))
        # The key may have been rotated in moments ago: "try again", not "invalid".
        with pytest.raises(jwt.PyJWKClientConnectionError):
            validator.validate(_kid_token("k2"))
        assert jwks_server.calls == 1

    def test_missing_kid_stays_invalid_during_cooldown(
        self, jwks_server: _JwksServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A retry of a token whose key a fetch just didn't find is 401 again, not 503."""
        import mcp_awareness.oauth as oauth_mod

        monkeypatch.setattr(oauth_mod, "JWKS_REFRESH_COOLDOWN", 60)
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1")]
        for _ in range(3):
            with pytest.raises(jwt.PyJWKClientError) as excinfo:
                validator.validate(_kid_token("gone"))
            assert not isinstance(excinfo.value, jwt.PyJWKClientConnectionError)
        # A kid nobody has asked about yet may be new: still "try again".
        with pytest.raises(jwt.PyJWKClientConnectionError):
            validator.validate(_kid_token("k2"))
        assert jwks_server.calls == 1

    def test_missing_kid_is_forgotten_by_the_next_fetch(
        self, jwks_server: _JwksServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import mcp_awareness.oauth as oauth_mod

        monkeypatch.setattr(oauth_mod, "JWKS_REFRESH_COOLDOWN", 0)
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1"), _jwks("k1", "k2")]
        with pytest.raises(jwt.PyJWKClientError):
            validator.validate(_kid_token("k2"))
        assert validator.validate(_kid_token("k2"))["owner_id"] == TEST_OWNER
        assert jwks_server.calls == 2

    def test_missing_kids_are_capped(
        self, jwks_server: _JwksServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import mcp_awareness.oauth as oauth_mod

        monkeypatch.setattr(oauth_mod, "JWKS_MISSING_KIDS_MAX", 2)
        keys = self._make_validator(jwks_server)._signing_keys
        for kid in ("a", "b", "c"):
            keys._note_missing(kid)
        assert keys._missing == {"a", "b"}

    def test_successful_fetch_clears_a_full_missing_set(
        self, jwks_server: _JwksServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Once made-up kids fill the set, a fetch makes room, so a new missing kid stays 401."""
        import mcp_awareness.oauth as oauth_mod

        monkeypatch.setattr(oauth_mod, "JWKS_MISSING_KIDS_MAX", 2)
        monkeypatch.setattr(oauth_mod, "JWKS_REFRESH_COOLDOWN", 60)
        validator = self._make_validator(jwks_server)
        keys = validator._signing_keys
        for kid in ("x", "y"):
            keys._note_missing(kid)
        jwks_server.replies = [_jwks("k1")]
        for _ in range(2):
            with pytest.raises(jwt.PyJWKClientError) as excinfo:
                validator.validate(_kid_token("gone"))
            assert not isinstance(excinfo.value, jwt.PyJWKClientConnectionError)
        assert keys._missing == {"gone"}
        assert jwks_server.calls == 1

    def test_kid_missing_after_waiting_on_a_fetch_stays_invalid(
        self, jwks_server: _JwksServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A request that waited on another's fetch and didn't find its kid is 401 on retry too."""
        import mcp_awareness.oauth as oauth_mod

        monkeypatch.setattr(oauth_mod, "JWKS_REFRESH_COOLDOWN", 60)
        validator = self._make_validator(jwks_server)
        keys = validator._signing_keys
        jwks_server.replies = [("slow", _jwks("k1"))]  # answered after 0.2 s
        errors: dict[str, BaseException] = {}

        def check(kid: str) -> None:
            try:
                validator.validate(_kid_token(kid))
            except BaseException as exc:  # recorded for the asserts below
                errors[kid] = exc

        first = threading.Thread(target=check, args=("a",))
        first.start()
        deadline = time.monotonic() + 3
        while not keys._fetching and time.monotonic() < deadline:
            time.sleep(0.005)
        assert keys._fetching
        check("b")  # waits on the fetch "a" started
        first.join(5)
        for kid in ("a", "b"):
            assert isinstance(errors[kid], jwt.PyJWKClientError)
            assert not isinstance(errors[kid], jwt.PyJWKClientConnectionError)
        with pytest.raises(jwt.PyJWKClientError) as excinfo:
            validator.validate(_kid_token("b"))  # within the cooldown
        assert not isinstance(excinfo.value, jwt.PyJWKClientConnectionError)
        assert jwks_server.calls == 1

    def test_failed_fetch_is_not_retried_during_backoff(
        self, jwks_server: _JwksServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """In an outage only one request waits for the timeout; the rest fail fast."""
        import mcp_awareness.oauth as oauth_mod

        monkeypatch.setattr(oauth_mod, "JWKS_FAILURE_BACKOFF", 60)
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [503]
        for _ in range(3):
            with pytest.raises(jwt.PyJWKClientConnectionError):
                validator.validate(_kid_token("k1"))
        assert jwks_server.calls == 1

    def test_stale_keys_used_during_backoff(
        self, jwks_server: _JwksServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import mcp_awareness.oauth as oauth_mod

        monkeypatch.setattr(oauth_mod, "JWKS_FAILURE_BACKOFF", 60)
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1"), 503]
        validator.validate(_kid_token("k1"))
        _expire(validator)
        for _ in range(3):
            assert validator.validate(_kid_token("k1"))["owner_id"] == TEST_OWNER
            _wait_idle(validator)
        assert jwks_server.calls == 2

    def test_cached_keys_warning_is_rate_limited(
        self, jwks_server: _JwksServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging

        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1"), 503, 503]
        validator.validate(_kid_token("k1"))
        _expire(validator)
        with caplog.at_level(logging.WARNING, logger="mcp_awareness.oauth"):
            validator.validate(_kid_token("k1"))
            _wait_idle(validator)
            validator.validate(_kid_token("k1"))
            _wait_idle(validator)
        assert jwks_server.calls == 3
        assert sum("using the cached keys" in r.message for r in caplog.records) == 1

    def test_valid_token_not_delayed_by_a_hanging_fetch(
        self, jwks_server: _JwksServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A made-up kid's fetch doesn't hold up tokens whose key is cached."""
        import mcp_awareness.oauth as oauth_mod

        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1")]
        validator.validate(_kid_token("k1"))
        keys = validator._signing_keys
        release = threading.Event()

        def blocked_fetch() -> dict[str, Any]:
            release.wait(10)
            raise OSError("released")

        monkeypatch.setattr(oauth_mod, "JWKS_FETCH_TIMEOUT", 10)
        keys._fetch = blocked_fetch  # type: ignore[method-assign]
        errors: list[Exception] = []

        def unknown_kid() -> None:
            try:
                validator.validate(_kid_token("made-up"))
            except Exception as exc:
                errors.append(exc)

        fetcher = threading.Thread(target=unknown_kid)
        fetcher.start()
        _wait_fetching(validator)
        # The cached key is served while the other fetch is still blocked.
        assert validator.validate(_kid_token("k1"))["owner_id"] == TEST_OWNER
        assert keys._fetching
        assert not release.is_set()
        release.set()
        fetcher.join()
        assert isinstance(errors[0], jwt.PyJWKClientConnectionError)

    def test_concurrent_unknown_kids_share_one_fetch(self, jwks_server: _JwksServer) -> None:
        """While a fetch runs, other unknown kids wait for it instead of fetching again."""
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1"), ("slow", _jwks("k1", "k2"))]
        validator.validate(_kid_token("k1"))
        results: list[Any] = []
        fetcher = threading.Thread(
            target=lambda: results.append(validator.validate(_kid_token("k2")))
        )
        fetcher.start()
        _wait_fetching(validator)
        assert validator.validate(_kid_token("k2"))["owner_id"] == TEST_OWNER
        fetcher.join()
        assert results[0]["owner_id"] == TEST_OWNER
        assert jwks_server.calls == 2

    def test_waiter_for_unpublished_kid_gets_invalid(self, jwks_server: _JwksServer) -> None:
        """A kid missing from the fetch it waited for is invalid (401), not an outage."""
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [("slow", _jwks("k1"))]
        fetcher = threading.Thread(target=lambda: validator.validate(_kid_token("k1")))
        fetcher.start()
        _wait_fetching(validator)
        with pytest.raises(jwt.PyJWKClientError) as excinfo:
            validator.validate(_kid_token("k3"))
        assert not isinstance(excinfo.value, jwt.PyJWKClientConnectionError)
        fetcher.join()
        assert jwks_server.calls == 1

    def test_non_http_jwks_uri_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="http or https"):
            OAuthTokenValidator(issuer=TEST_ISSUER, jwks_uri="file:///etc/passwd")

    def test_http_fetch_goes_through_the_proxy(
        self, jwks_server: _JwksServer, proxy: _Proxy, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """HTTP_PROXY is honored, with credentials from the proxy URL."""
        proxy.jwks = _jwks("k1")
        monkeypatch.setenv("HTTP_PROXY", f"http://qa%20user:p%40ss@{proxy.address}")
        validator = OAuthTokenValidator(
            issuer=TEST_ISSUER,
            audience=TEST_AUDIENCE,
            jwks_uri="http://jwks.invalid/keys.json?v=1",  # resolvable only by the proxy
        )
        assert validator.validate(_kid_token("k1"))["owner_id"] == TEST_OWNER
        token = base64.b64encode(b"qa user:p@ss").decode()
        assert proxy.hits == [("GET", "http://jwks.invalid/keys.json?v=1", f"Basic {token}")]

    def test_https_fetch_tunnels_through_the_proxy(
        self, proxy: _Proxy, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        """HTTPS_PROXY gets a CONNECT; TLS is verified against the JWKS host itself."""
        import mcp_awareness.oauth as oauth_mod

        monkeypatch.setattr(oauth_mod, "JWKS_FETCH_TIMEOUT", 3)
        for name in _PROXY_VARS:
            monkeypatch.delenv(name, raising=False)
        server_ctx, ca_pem = _test_tls(tmp_path)
        _trust(monkeypatch, ca_pem)
        tls_server = _JwksServer(tls=server_ctx)
        try:
            tls_server.replies = [_jwks("k1")]
            monkeypatch.setenv("HTTPS_PROXY", proxy.address)  # no scheme, as urllib allows
            validator = OAuthTokenValidator(
                issuer=TEST_ISSUER, audience=TEST_AUDIENCE, jwks_uri=tls_server.uri
            )
            assert validator.validate(_kid_token("k1"))["owner_id"] == TEST_OWNER
            port = tls_server.uri.split(":")[2].split("/")[0]
            assert proxy.hits == [("CONNECT", f"localhost:{port}", None)]
            assert tls_server.calls == 1
        finally:
            tls_server.close()

    def test_no_proxy_bypasses_the_proxy(
        self, jwks_server: _JwksServer, proxy: _Proxy, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HTTP_PROXY", f"http://{proxy.address}")
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1")]
        assert validator.validate(_kid_token("k1"))["owner_id"] == TEST_OWNER
        assert proxy.hits == []
        assert jwks_server.calls == 1

    def test_no_proxy_entry_with_a_port(
        self, jwks_server: _JwksServer, proxy: _Proxy, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A NO_PROXY entry of host:port matches, as it does in urllib."""
        port = jwks_server.uri.split(":")[2].split("/")[0]
        monkeypatch.setenv("http_proxy", f"http://{proxy.address}")
        monkeypatch.setenv("no_proxy", f"localhost:{port}")
        validator = OAuthTokenValidator(
            issuer=TEST_ISSUER,
            audience=TEST_AUDIENCE,
            jwks_uri=f"http://localhost:{port}/jwks.json",
        )
        jwks_server.replies = [_jwks("k1")]
        assert validator.validate(_kid_token("k1"))["owner_id"] == TEST_OWNER
        assert proxy.hits == []
        assert jwks_server.calls == 1

    def test_dripping_proxy_is_cut_at_the_deadline(
        self, jwks_server: _JwksServer, proxy: _Proxy, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The deadline cut works through a proxy; the next fetch goes through at once."""
        monkeypatch.setenv("HTTP_PROXY", f"http://{proxy.address}")
        proxy.mode = "drip"
        proxy.jwks = _jwks("k1")
        validator = self._make_validator(jwks_server)
        _deadline(0.3)
        start = time.monotonic()
        with pytest.raises(jwt.PyJWKClientConnectionError, match="took over"):
            validator.validate(_kid_token("k1"))
        _deadline(3)
        proxy.mode = "serve"
        assert validator.validate(_kid_token("k1"))["owner_id"] == TEST_OWNER
        assert time.monotonic() - start < 5  # the drip lasts 10 s
        assert len(proxy.hits) == 2

    def test_proxy_dripping_its_connect_reply_is_cut(
        self, jwks_server: _JwksServer, proxy: _Proxy, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A cut while still connecting (waiting on CONNECT) frees the worker too."""
        monkeypatch.setenv("HTTPS_PROXY", f"http://{proxy.address}")
        proxy.mode = "drip"
        validator = OAuthTokenValidator(
            issuer=TEST_ISSUER, audience=TEST_AUDIENCE, jwks_uri="https://jwks.invalid/keys"
        )
        _deadline(0.3)
        with pytest.raises(jwt.PyJWKClientConnectionError, match="took over"):
            validator.validate(_kid_token("k1"))
        worker = validator._signing_keys._worker
        assert worker is not None
        worker.join(3)
        assert not worker.is_alive()  # the drip lasts 10 s
        assert proxy.hits[0][0] == "CONNECT"

    def test_https_uri_uses_tls(self, jwks_server: _JwksServer) -> None:
        """An https URI is fetched over TLS: a plain-HTTP server fails the handshake."""
        validator = OAuthTokenValidator(
            issuer=TEST_ISSUER,
            audience=TEST_AUDIENCE,
            jwks_uri=jwks_server.uri.replace("http://", "https://"),
        )
        jwks_server.replies = [_jwks("k1")]
        with pytest.raises(jwt.PyJWKClientConnectionError):
            validator.validate(_kid_token("k1"))

    def test_redirect_is_not_followed(self, jwks_server: _JwksServer) -> None:
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [("redirect", jwks_server.uri), _jwks("k1")]
        with pytest.raises(jwt.PyJWKClientConnectionError):
            validator.validate(_kid_token("k1"))
        assert jwks_server.calls == 1

    def test_key_algorithm_is_enforced(self, jwks_server: _JwksServer) -> None:
        """A JWK published for RS512 must not verify an RS256 token."""
        validator = self._make_validator(jwks_server)
        jwk = {**_jwks("k1")["keys"][0], "alg": "RS512"}
        jwks_server.replies = [{"keys": [jwk]}]
        with pytest.raises(jwt.InvalidAlgorithmError):
            validator.validate(_kid_token("k1"))

    def test_trickling_endpoint_hits_the_overall_deadline(self, jwks_server: _JwksServer) -> None:
        """Each byte arrives within the read timeout, but the whole fetch can't take longer."""
        validator = self._make_validator(jwks_server)
        jwks_server.replies = ["trickle"]
        _deadline(0.3)
        start = time.monotonic()
        with pytest.raises(jwt.PyJWKClientConnectionError):
            validator.validate(_kid_token("k1"))
        assert time.monotonic() - start < 5  # deadline 0.3 s; the trickle lasts 10 s
        assert not validator._signing_keys._fetching

    def test_dripping_headers_cold_hit_the_deadline(self, jwks_server: _JwksServer) -> None:
        """Header bytes trickling in can't hold a fetch open; the next fetch works."""
        validator = self._make_validator(jwks_server)
        jwks_server.replies = ["drip-headers", _jwks("k1")]
        _deadline(0.3)
        start = time.monotonic()
        with pytest.raises(jwt.PyJWKClientConnectionError, match="took over"):
            validator.validate(_kid_token("k1"))
        _deadline(3)
        assert not validator._signing_keys._fetching
        # The blocked connection was cut, so the next attempt fetches at once.
        assert validator.validate(_kid_token("k1"))["owner_id"] == TEST_OWNER
        assert time.monotonic() - start < 5  # deadline 0.3 s; the drip lasts 10 s

    def test_dripping_headers_warm_keep_cached_keys(self, jwks_server: _JwksServer) -> None:
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1"), "drip-headers", _jwks("k1", "k2")]
        validator.validate(_kid_token("k1"))
        _expire(validator)
        _deadline(0.3)
        start = time.monotonic()
        assert validator.validate(_kid_token("k1"))["owner_id"] == TEST_OWNER
        _wait_idle(validator)  # the background refresh gives up at the deadline
        assert not validator._signing_keys._fetching
        _deadline(3)
        assert validator.validate(_kid_token("k1"))["owner_id"] == TEST_OWNER  # refreshes
        _wait_idle(validator)
        assert validator.validate(_kid_token("k2"))["owner_id"] == TEST_OWNER
        _wait_idle(validator)
        assert jwks_server.calls == 3
        assert time.monotonic() - start < 5  # didn't wait for the 10 s drip to end

    def test_abandoned_fetch_finishing_late_changes_nothing(self, jwks_server: _JwksServer) -> None:
        """A fetch given up at the deadline can't overwrite a newer key set later."""
        validator = self._make_validator(jwks_server)
        keys = validator._signing_keys
        real_fetch = keys._fetch
        old_keys = {"old": jwt.PyJWK(_jwks("old")["keys"][0])}

        def slow_fetch() -> dict[str, Any]:
            time.sleep(0.6)  # finishes after the 0.3 s deadline set below
            return old_keys

        keys._fetch = slow_fetch  # type: ignore[method-assign]
        _deadline(0.3)
        with pytest.raises(jwt.PyJWKClientConnectionError, match="took over"):
            validator.validate(_kid_token("k1"))
        _deadline(3)
        keys._fetch = real_fetch  # type: ignore[method-assign]
        _join_worker(validator)  # the abandoned fetch returns its (old) keys late
        jwks_server.replies = [_jwks("k1")]
        assert validator.validate(_kid_token("k1"))["owner_id"] == TEST_OWNER
        assert "old" not in keys._keys
        assert validator.validate(_kid_token("k1"))["owner_id"] == TEST_OWNER
        assert not keys._fetching

    def test_blocked_worker_means_no_second_worker(
        self, jwks_server: _JwksServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        """While an abandoned fetch is blocked, a new attempt starts no thread."""
        import logging

        validator = self._make_validator(jwks_server)
        keys = validator._signing_keys
        real_fetch = keys._fetch
        release = threading.Event()
        fetches: list[int] = []

        def blocked_fetch() -> dict[str, Any]:
            fetches.append(1)
            release.wait(5)
            raise OSError("released")

        keys._fetch = blocked_fetch  # type: ignore[method-assign]
        _deadline(0.3)
        with pytest.raises(jwt.PyJWKClientConnectionError, match="took over"):
            validator.validate(_kid_token("k1"))
        first_worker = keys._worker
        with (
            caplog.at_level(logging.WARNING, logger="mcp_awareness.oauth"),
            pytest.raises(jwt.PyJWKClientConnectionError, match="still blocked"),
        ):
            validator.validate(_kid_token("k1"))
        assert fetches == [1]
        assert keys._worker is first_worker
        assert not keys._fetching
        assert any("still blocked" in r.message for r in caplog.records)

        release.set()
        assert first_worker is not None
        first_worker.join(2)
        keys._fetch = real_fetch  # type: ignore[method-assign]
        _deadline(3)
        jwks_server.replies = [_jwks("k1")]
        assert validator.validate(_kid_token("k1"))["owner_id"] == TEST_OWNER
        assert keys._worker is not first_worker

    def test_background_refresh_that_cant_start_clears_the_flag(
        self, jwks_server: _JwksServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import mcp_awareness.oauth as oauth_mod

        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1")]
        validator.validate(_kid_token("k1"))
        _expire(validator)

        class NoThreads(threading.Thread):
            def start(self) -> None:
                raise RuntimeError("can't start new thread")

        monkeypatch.setattr(oauth_mod.threading, "Thread", NoThreads)
        assert validator.validate(_kid_token("k1"))["owner_id"] == TEST_OWNER
        assert not validator._signing_keys._fetching

    def test_fetch_worker_that_cant_start_is_a_failed_fetch(
        self, jwks_server: _JwksServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import mcp_awareness.oauth as oauth_mod

        class NoThreads(threading.Thread):
            def start(self) -> None:
                raise RuntimeError("can't start new thread")

        validator = self._make_validator(jwks_server)
        monkeypatch.setattr(oauth_mod.threading, "Thread", NoThreads)
        with pytest.raises(jwt.PyJWKClientConnectionError):
            validator.validate(_kid_token("k1"))
        assert not validator._signing_keys._fetching
        assert jwks_server.calls == 0

    def test_oversized_response_is_a_failed_fetch(
        self, jwks_server: _JwksServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import mcp_awareness.oauth as oauth_mod

        monkeypatch.setattr(oauth_mod, "JWKS_MAX_BYTES", 1000)
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [b" " * 70000]
        with pytest.raises(jwt.PyJWKClientConnectionError, match="over 1000 bytes"):
            validator.validate(_kid_token("k1"))

    def test_waiter_gives_up_on_a_stuck_fetch(
        self, jwks_server: _JwksServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A request waiting on someone else's fetch gets 503 after about the timeout."""
        import mcp_awareness.oauth as oauth_mod

        monkeypatch.setattr(oauth_mod, "JWKS_FETCH_TIMEOUT", 0.1)
        validator = self._make_validator(jwks_server)
        validator._signing_keys._fetching = True  # as if a fetch never returned
        start = time.monotonic()
        with pytest.raises(jwt.PyJWKClientConnectionError, match="taking too long"):
            validator.validate(_kid_token("k1"))
        assert 1.0 <= time.monotonic() - start < 5  # waited about the timeout + 1 s
        assert jwks_server.calls == 0

    def test_unexpected_error_cold_is_a_failed_fetch(self, jwks_server: _JwksServer) -> None:
        """Deeply nested JSON raises RecursionError: 503, and the next request can fetch."""
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [b"[" * 200000, _jwks("k1")]
        with pytest.raises(jwt.PyJWKClientConnectionError):
            validator.validate(_kid_token("k1"))
        assert not validator._signing_keys._fetching
        assert validator.validate(_kid_token("k1"))["owner_id"] == TEST_OWNER

    def test_unexpected_error_warm_keeps_cached_keys(
        self, jwks_server: _JwksServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging

        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1"), b"[" * 200000, _jwks("k1")]
        validator.validate(_kid_token("k1"))
        _expire(validator)
        with caplog.at_level(logging.WARNING, logger="mcp_awareness.oauth"):
            assert validator.validate(_kid_token("k1"))["owner_id"] == TEST_OWNER
            _wait_idle(validator)  # the background refresh fails
        assert not validator._signing_keys._fetching
        assert any("using the cached keys" in r.message for r in caplog.records)
        validator.validate(_kid_token("k1"))  # still stale: a new refresh starts
        _wait_idle(validator)
        assert jwks_server.calls == 3

    def test_other_issuer_is_rejected_without_fetch(self, jwks_server: _JwksServer) -> None:
        validator = self._make_validator(jwks_server)
        with pytest.raises(jwt.InvalidIssuerError):
            validator.validate(_kid_token("k1", issuer="https://elsewhere.example.com"))
        assert jwks_server.calls == 0

    def test_token_without_kid_is_rejected_without_fetch(self, jwks_server: _JwksServer) -> None:
        validator = self._make_validator(jwks_server)
        token = jwt.encode(
            {"sub": TEST_OWNER, "iss": TEST_ISSUER},
            _TEST_PRIVATE_KEY.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()),
            algorithm="RS256",
        )
        with pytest.raises(jwt.InvalidTokenError, match="kid"):
            validator.validate(token)
        assert jwks_server.calls == 0

    def test_expired_token_is_invalid(self, jwks_server: _JwksServer) -> None:
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1")]
        with pytest.raises(jwt.ExpiredSignatureError):
            validator.validate(_kid_token("k1", expired=True))


def _age_past_max(validator: OAuthTokenValidator) -> None:
    """Make the cached key set older than JWKS_MAX_STALENESS now, without waiting."""
    import mcp_awareness.oauth as oauth_mod

    keys = validator._signing_keys
    assert keys._fetched_at is not None
    keys._fetched_at -= oauth_mod.JWKS_MAX_STALENESS + 1


class TestJwksKeyLifetime:
    """How long cached signing keys are trusted (#501)."""

    def _make_validator(self, server: _JwksServer) -> OAuthTokenValidator:
        return OAuthTokenValidator(issuer=TEST_ISSUER, audience=TEST_AUDIENCE, jwks_uri=server.uri)

    def test_default_cache_ttl_is_five_minutes(self, jwks_server: _JwksServer) -> None:
        assert self._make_validator(jwks_server)._signing_keys._ttl == 300

    def test_max_staleness_is_a_day(self) -> None:
        import mcp_awareness.oauth as oauth_mod

        assert oauth_mod.JWKS_MAX_STALENESS == 24 * 3600

    def test_keys_past_max_age_are_refused_when_refresh_fails(
        self, jwks_server: _JwksServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging

        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1"), 503, "drop"]
        token = _kid_token("k1")
        assert validator.validate(token)["owner_id"] == TEST_OWNER
        _age_past_max(validator)
        with caplog.at_level(logging.WARNING, logger="mcp_awareness.oauth"):
            for _ in range(2):
                with pytest.raises(jwt.PyJWKClientConnectionError):
                    validator.validate(token)
        keys = validator._signing_keys
        assert keys._keys == {}
        assert keys._fetched_at is None
        assert jwks_server.calls == 3
        assert any("too old" in r.getMessage() for r in caplog.records)
        assert not any("using the cached keys" in r.message for r in caplog.records)

    def test_keys_past_max_age_are_refused_during_backoff(
        self, jwks_server: _JwksServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A recent failed refresh doesn't keep keys past their maximum age in use."""
        import mcp_awareness.oauth as oauth_mod

        monkeypatch.setattr(oauth_mod, "JWKS_FAILURE_BACKOFF", 60)
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1"), 503]
        token = _kid_token("k1")
        validator.validate(token)
        _expire(validator)
        assert validator.validate(token)["owner_id"] == TEST_OWNER  # stale, still in use
        _wait_idle(validator)  # the background refresh fails: backing off now
        _age_past_max(validator)
        with pytest.raises(jwt.PyJWKClientConnectionError, match="failed recently"):
            validator.validate(token)
        assert jwks_server.calls == 2

    @pytest.mark.anyio
    async def test_keys_past_max_age_get_503(self, jwks_server: _JwksServer) -> None:
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1"), 503]
        token = _kid_token("k1")
        validator.validate(token)
        _age_past_max(validator)
        sent: list[dict[str, Any]] = []

        async def inner_app(scope: Any, receive: Any, send: Any) -> None:
            raise AssertionError("the request shouldn't get through")

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        async def send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        app = AuthMiddleware(
            inner_app,
            jwt_secret="",
            oauth_validator=validator,
            resource_metadata_url="/.well-known/oauth-protected-resource",
        )
        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }
        await app(scope, receive, send)
        start = next(m for m in sent if m["type"] == "http.response.start")
        assert start["status"] == 503
        assert b"retry-after" in dict(start.get("headers", []))

    def test_fetch_after_max_age_restores_service(self, jwks_server: _JwksServer) -> None:
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1"), 503, _jwks("k1")]
        token = _kid_token("k1")
        validator.validate(token)
        _age_past_max(validator)
        with pytest.raises(jwt.PyJWKClientConnectionError):
            validator.validate(token)
        assert validator.validate(token)["owner_id"] == TEST_OWNER
        assert jwks_server.calls == 3
        # Fresh again: the next request uses the cache without a fetch.
        assert validator.validate(token)["owner_id"] == TEST_OWNER
        assert jwks_server.calls == 3

    def test_keys_under_max_age_are_still_used_when_refresh_fails(
        self, jwks_server: _JwksServer
    ) -> None:
        import mcp_awareness.oauth as oauth_mod

        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1"), 503]
        token = _kid_token("k1")
        validator.validate(token)
        keys = validator._signing_keys
        assert keys._fetched_at is not None
        keys._fetched_at -= oauth_mod.JWKS_MAX_STALENESS - 60
        assert validator.validate(token)["owner_id"] == TEST_OWNER
        _wait_idle(validator)
        assert validator.validate(token)["owner_id"] == TEST_OWNER

    @pytest.mark.parametrize("step", ["moments-ago", "not-found", "missing-in-cooldown"])
    def test_kid_is_escaped_in_error_messages(
        self, jwks_server: _JwksServer, monkeypatch: pytest.MonkeyPatch, step: str
    ) -> None:
        """A newline in the token's kid can't start a new line in the logged message."""
        import mcp_awareness.oauth as oauth_mod

        kid = "evil\nERROR forged log line"
        validator = self._make_validator(jwks_server)
        jwks_server.replies = [_jwks("k1"), _jwks("k1")]
        if step == "moments-ago":
            monkeypatch.setattr(oauth_mod, "JWKS_REFRESH_COOLDOWN", 60)
            validator.validate(_kid_token("k1"))
        elif step == "missing-in-cooldown":
            monkeypatch.setattr(oauth_mod, "JWKS_REFRESH_COOLDOWN", 60)
            with pytest.raises(jwt.PyJWKClientError):
                validator.validate(_kid_token(kid))  # fetches, doesn't find it
        with pytest.raises(jwt.PyJWKClientError) as excinfo:
            validator.validate(_kid_token(kid))
        message = str(excinfo.value)
        assert "\n" not in message
        assert repr(kid) in message
        if step == "moments-ago":
            assert isinstance(excinfo.value, jwt.PyJWKClientConnectionError)
        else:
            assert not isinstance(excinfo.value, jwt.PyJWKClientConnectionError)

    def test_kid_is_escaped_after_waiting_on_a_fetch(
        self, jwks_server: _JwksServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The message for a kid a fetch someone else started didn't find is escaped too."""
        import mcp_awareness.oauth as oauth_mod

        monkeypatch.setattr(oauth_mod, "JWKS_REFRESH_COOLDOWN", 60)
        kid = "b\nERROR forged"
        validator = self._make_validator(jwks_server)
        keys = validator._signing_keys
        jwks_server.replies = [("slow", _jwks("k1"))]  # answered after 0.2 s
        errors: list[BaseException] = []

        def check_a() -> None:
            try:
                validator.validate(_kid_token("a"))
            except BaseException as exc:  # recorded for the assert below
                errors.append(exc)

        first = threading.Thread(target=check_a)
        first.start()
        _wait_fetching(validator)
        assert keys._fetching
        with pytest.raises(jwt.PyJWKClientError) as excinfo:
            validator.validate(_kid_token(kid))  # waits on the fetch "a" started
        first.join(5)
        assert len(errors) == 1
        assert "\n" not in str(excinfo.value)
        assert repr(kid) in str(excinfo.value)
        assert jwks_server.calls == 1


class TestJwksOutageResponse:
    async def _status_and_headers(
        self, error: Exception | None, token: str = "some-token", jwt_secret: str = ""
    ) -> tuple[int, dict[bytes, bytes], MagicMock]:
        sent: list[dict[str, Any]] = []

        async def inner_app(scope: Any, receive: Any, send: Any) -> None:
            pass

        mock_oauth = MagicMock()
        mock_oauth.validate.side_effect = error
        app = AuthMiddleware(
            inner_app,
            jwt_secret=jwt_secret,
            oauth_validator=mock_oauth,
            resource_metadata_url="/.well-known/oauth-protected-resource",
        )
        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }

        async def noop_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        async def capture_send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        await app(scope, noop_receive, capture_send)
        start = next(m for m in sent if m["type"] == "http.response.start")
        return start["status"], dict(start.get("headers", [])), mock_oauth

    @pytest.mark.anyio
    async def test_jwks_fetch_failure_returns_503(self) -> None:
        status, headers, _ = await self._status_and_headers(
            jwt.PyJWKClientConnectionError("JWKS fetch failed")
        )
        assert status == 503
        assert b"retry-after" in headers
        assert b"www-authenticate" not in headers

    @pytest.mark.anyio
    async def test_unknown_signing_key_returns_401(self) -> None:
        status, headers, _ = await self._status_and_headers(
            jwt.PyJWKClientError('Unable to find a signing key that matches: "x"')
        )
        assert status == 401
        assert b"www-authenticate" in headers

    @pytest.mark.anyio
    async def test_bad_signature_returns_401(self) -> None:
        status, _, _ = await self._status_and_headers(jwt.InvalidSignatureError("bad"))
        assert status == 401

    @pytest.mark.anyio
    @pytest.mark.parametrize("secret", ["", "the-server-secret-at-least-32-chars!"])
    async def test_failed_self_signed_token_skips_oauth(self, secret: str) -> None:
        """An expired or wrongly signed HS256 token gets 401, even in an outage."""
        past = datetime.now(UTC) - timedelta(hours=1)
        token = jwt.encode({"sub": "alice", "exp": past}, secret or "x" * 32, algorithm="HS256")
        status, _, mock_oauth = await self._status_and_headers(
            jwt.PyJWKClientConnectionError("JWKS fetch failed"), token=token, jwt_secret=secret
        )
        assert status == 401
        mock_oauth.validate.assert_not_called()

    @pytest.mark.anyio
    async def test_keys_unavailable_warning_is_rate_limited(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import logging

        import mcp_awareness.middleware as middleware_mod

        monkeypatch.setattr(middleware_mod, "_keys_unavailable_logged_at", None)
        error = jwt.PyJWKClientConnectionError("JWKS fetch from https://idp.example/jwks failed")
        with caplog.at_level(logging.WARNING, logger="mcp_awareness.middleware"):
            await self._status_and_headers(error)
            await self._status_and_headers(error)
        warnings = [r.getMessage() for r in caplog.records if "keys unavailable" in r.message]
        assert len(warnings) == 1
        assert "https://idp.example/jwks" in warnings[0]


# ---------------------------------------------------------------------------
# WellKnownMiddleware tests
# ---------------------------------------------------------------------------


class TestWellKnownMiddleware:
    @pytest.mark.anyio
    async def test_serves_protected_resource_metadata(self) -> None:
        async def inner_app(scope: Any, receive: Any, send: Any) -> None:
            pass

        app = WellKnownMiddleware(inner_app, TEST_ISSUER, host="localhost", port=8420)
        scope = {
            "type": "http",
            "path": "/.well-known/oauth-protected-resource",
            "method": "GET",
            "headers": [],
        }

        sent: list[dict[str, Any]] = []

        async def noop_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        async def capture_send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        await app(scope, noop_receive, capture_send)

        body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        data = json.loads(body)
        assert data["authorization_servers"] == [TEST_ISSUER]
        assert data["token_methods"] == ["Bearer"]
        assert "/mcp" in data["resource"]

    @pytest.mark.anyio
    async def test_mount_path_included_in_resource_url(self) -> None:
        """When mount_path is set, resource URL includes it."""

        async def inner_app(scope: Any, receive: Any, send: Any) -> None:
            pass

        app = WellKnownMiddleware(
            inner_app,
            TEST_ISSUER,
            public_url="https://mcpawareness.com",
            mount_path="/secret",
        )
        scope = {
            "type": "http",
            "path": "/.well-known/oauth-protected-resource",
            "method": "GET",
            "headers": [],
        }

        sent: list[dict[str, Any]] = []

        async def noop_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        async def capture_send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        await app(scope, noop_receive, capture_send)

        body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        data = json.loads(body)
        assert data["resource"] == "https://mcpawareness.com/secret/mcp"

    @pytest.mark.anyio
    async def test_mount_path_in_host_fallback(self) -> None:
        """Mount path is included in resource URL derived from Host header."""

        async def inner_app(scope: Any, receive: Any, send: Any) -> None:
            pass

        app = WellKnownMiddleware(inner_app, TEST_ISSUER, mount_path="/my-secret")
        scope = {
            "type": "http",
            "path": "/.well-known/oauth-protected-resource",
            "method": "GET",
            "headers": [(b"host", b"example.com")],
        }

        sent: list[dict[str, Any]] = []

        async def noop_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        async def capture_send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        await app(scope, noop_receive, capture_send)

        body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        data = json.loads(body)
        assert data["resource"] == "https://example.com/my-secret/mcp"

    @pytest.mark.anyio
    async def test_non_http_passthrough(self) -> None:
        """Non-HTTP scopes (websocket, lifespan) pass through to inner app."""
        called = False

        async def inner_app(scope: Any, receive: Any, send: Any) -> None:
            nonlocal called
            called = True

        app = WellKnownMiddleware(inner_app, TEST_ISSUER, host="localhost", port=8420)
        scope = {"type": "lifespan"}

        async def noop_receive() -> dict[str, Any]:
            return {"type": "lifespan.startup"}

        async def noop_send(msg: dict[str, Any]) -> None:
            pass

        await app(scope, noop_receive, noop_send)
        assert called

    @pytest.mark.anyio
    async def test_passes_through_other_paths(self) -> None:
        called = False

        async def inner_app(scope: Any, receive: Any, send: Any) -> None:
            nonlocal called
            called = True

        app = WellKnownMiddleware(inner_app, TEST_ISSUER, host="localhost", port=8420)
        scope = {"type": "http", "path": "/mcp", "method": "POST", "headers": []}

        async def noop_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        async def noop_send(msg: dict[str, Any]) -> None:
            pass

        await app(scope, noop_receive, noop_send)
        assert called

    @pytest.mark.anyio
    async def test_host_header_fallback(self) -> None:
        """Without public_url, resource URL is derived from Host header."""

        async def inner_app(scope: Any, receive: Any, send: Any) -> None:
            pass

        app = WellKnownMiddleware(inner_app, TEST_ISSUER)
        scope = {
            "type": "http",
            "path": "/.well-known/oauth-protected-resource",
            "method": "GET",
            "headers": [(b"host", b"mcpawareness.com")],
        }

        sent: list[dict[str, Any]] = []

        async def noop_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        async def capture_send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        await app(scope, noop_receive, capture_send)

        body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        data = json.loads(body)
        assert data["resource"] == "https://mcpawareness.com/mcp"

    @pytest.mark.anyio
    async def test_public_url_used_in_metadata(self) -> None:
        """When public_url is set, resource URL uses it instead of host:port."""

        async def inner_app(scope: Any, receive: Any, send: Any) -> None:
            pass

        app = WellKnownMiddleware(inner_app, TEST_ISSUER, public_url="https://mcpawareness.com")
        scope = {
            "type": "http",
            "path": "/.well-known/oauth-protected-resource",
            "method": "GET",
            "headers": [],
        }

        sent: list[dict[str, Any]] = []

        async def noop_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        async def capture_send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        await app(scope, noop_receive, capture_send)

        body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        data = json.loads(body)
        assert data["resource"] == "https://mcpawareness.com/mcp"


# ---------------------------------------------------------------------------
# Per-owner concurrency limit tests
# ---------------------------------------------------------------------------


class TestConcurrencyLimit:
    @pytest.mark.anyio
    async def test_429_when_slots_exhausted(self) -> None:
        """Returns 429 when all per-owner concurrency slots are taken."""
        import asyncio as _asyncio

        secret = "test-secret-at-least-32-chars-long!"
        token = jwt.encode({"sub": "busy-user"}, secret, algorithm="HS256")

        barrier = _asyncio.Event()

        async def slow_app(scope: Any, receive: Any, send: Any) -> None:
            await barrier.wait()  # Block until released

        app = AuthMiddleware(slow_app, jwt_secret=secret, max_concurrent_per_owner=1)

        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }

        async def noop_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        # First request — takes the only slot
        first_done = _asyncio.Event()

        async def first_request() -> None:
            async def noop_send(msg: dict[str, Any]) -> None:
                pass

            await app(scope, noop_receive, noop_send)
            first_done.set()

        task = _asyncio.create_task(first_request())
        await _asyncio.sleep(0.05)  # Let first request acquire semaphore

        # Second request — should get 429
        sent: list[dict[str, Any]] = []

        async def capture_send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        await app(scope, noop_receive, capture_send)

        response_start = next(m for m in sent if m["type"] == "http.response.start")
        assert response_start["status"] == 429

        body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        assert b"Too many concurrent requests" in body

        # Release the first request
        barrier.set()
        await task


# ---------------------------------------------------------------------------
# AuthMiddleware dual auth tests
# ---------------------------------------------------------------------------


class TestDualAuth:
    @pytest.mark.anyio
    async def test_self_signed_jwt_still_works(self) -> None:
        """Existing self-signed JWT auth continues to work with OAuth configured."""
        secret = "test-secret-at-least-32-chars-long!"
        token = jwt.encode({"sub": "alice"}, secret, algorithm="HS256")

        called_with_owner: list[str] = []

        async def inner_app(scope: Any, receive: Any, send: Any) -> None:
            from mcp_awareness.server import _owner_ctx

            called_with_owner.append(_owner_ctx.get())

        mock_oauth = MagicMock()
        app = AuthMiddleware(inner_app, jwt_secret=secret, oauth_validator=mock_oauth)

        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }

        async def noop_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        async def noop_send(msg: dict[str, Any]) -> None:
            pass

        await app(scope, noop_receive, noop_send)
        assert called_with_owner == ["alice"]
        # OAuth validator should NOT be called when self-signed JWT succeeds
        mock_oauth.validate.assert_not_called()

    @pytest.mark.anyio
    async def test_oauth_fallback_when_self_signed_fails(self) -> None:
        """When self-signed JWT fails, falls back to OAuth validation."""
        oauth_token = "oauth-token-not-valid-as-self-signed"

        mock_oauth = MagicMock()
        mock_oauth.validate.return_value = {
            "owner_id": "oauth-user",
            "email": "oauth@example.com",
        }

        called_with_owner: list[str] = []

        async def inner_app(scope: Any, receive: Any, send: Any) -> None:
            from mcp_awareness.server import _owner_ctx

            called_with_owner.append(_owner_ctx.get())

        app = AuthMiddleware(
            inner_app,
            jwt_secret="some-secret-at-least-32-chars!!!",
            oauth_validator=mock_oauth,
            auto_provision=False,
        )
        app.resolve_user = lambda claims, token: claims["owner_id"]  # type: ignore[method-assign]

        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", f"Bearer {oauth_token}".encode())],
        }

        async def noop_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        async def noop_send(msg: dict[str, Any]) -> None:
            pass

        await app(scope, noop_receive, noop_send)
        assert called_with_owner == ["oauth-user"]
        mock_oauth.validate.assert_called_once_with(oauth_token)

    @pytest.mark.anyio
    async def test_well_known_bypasses_auth(self) -> None:
        """/.well-known/ paths should not require authentication."""
        sent: list[dict[str, Any]] = []

        async def inner_app(scope: Any, receive: Any, send: Any) -> None:
            pass

        app = AuthMiddleware(inner_app, jwt_secret="secret-at-least-32-chars!!!!!!")

        scope = {
            "type": "http",
            "path": "/.well-known/oauth-protected-resource",
            "method": "GET",
            "headers": [],  # No auth header
        }

        async def noop_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        async def capture_send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        await app(scope, noop_receive, capture_send)
        # Should NOT return 401 — well-known paths are public
        status_codes = [m.get("status") for m in sent if m["type"] == "http.response.start"]
        assert 401 not in status_codes

    @pytest.mark.anyio
    async def test_bearer_case_insensitive(self) -> None:
        """RFC 7235: 'bearer' scheme is case-insensitive."""
        secret = "test-secret-at-least-32-chars-long!"
        token = jwt.encode({"sub": "alice"}, secret, algorithm="HS256")

        called_with_owner: list[str] = []

        async def inner_app(scope: Any, receive: Any, send: Any) -> None:
            from mcp_awareness.server import _owner_ctx

            called_with_owner.append(_owner_ctx.get())

        app = AuthMiddleware(inner_app, jwt_secret=secret)

        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", f"bearer {token}".encode())],
        }

        async def noop_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        async def noop_send(msg: dict[str, Any]) -> None:
            pass

        await app(scope, noop_receive, noop_send)
        assert called_with_owner == ["alice"]

    @pytest.mark.anyio
    async def test_try_oauth_logs_validation_failure(self, caplog: Any) -> None:
        """OAuth validation exceptions are logged at WARNING level."""
        import logging

        mock_oauth = MagicMock()
        mock_oauth.validate.side_effect = RuntimeError("JWKS fetch failed")

        sent: list[dict[str, Any]] = []

        async def inner_app(scope: Any, receive: Any, send: Any) -> None:
            pass

        app = AuthMiddleware(inner_app, jwt_secret="", oauth_validator=mock_oauth)

        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", b"Bearer bad-token")],
        }

        async def noop_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        async def capture_send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        with caplog.at_level(logging.WARNING, logger="mcp_awareness.middleware"):
            await app(scope, noop_receive, capture_send)

        assert any("OAuth token validation failed" in r.message for r in caplog.records)
        # Should still return 401
        response_start = next(m for m in sent if m["type"] == "http.response.start")
        assert response_start["status"] == 401

    @pytest.mark.anyio
    async def test_401_includes_www_authenticate(self) -> None:
        """401 responses include WWW-Authenticate with resource_metadata URL."""
        sent: list[dict[str, Any]] = []

        async def inner_app(scope: Any, receive: Any, send: Any) -> None:
            pass

        mock_oauth = MagicMock()
        mock_oauth.validate.side_effect = Exception("fail")
        app = AuthMiddleware(
            inner_app,
            jwt_secret="",
            oauth_validator=mock_oauth,
            resource_metadata_url="/.well-known/oauth-protected-resource",
        )

        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", b"Bearer bad-token")],
        }

        async def noop_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        async def capture_send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        await app(scope, noop_receive, capture_send)

        response_start = next(m for m in sent if m["type"] == "http.response.start")
        assert response_start["status"] == 401
        headers = dict(response_start.get("headers", []))
        www_auth = headers.get(b"www-authenticate", b"").decode()
        assert "resource_metadata" in www_auth


# ---------------------------------------------------------------------------
# Auto-provisioning tests
# ---------------------------------------------------------------------------


class TestAutoProvisionIntegration:
    """Integration test: middleware auto-provision with a real store."""

    @pytest.fixture(autouse=True)
    def _cleanup_integration_users(self, store: Any) -> Any:
        yield
        with store._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute(
                "DELETE FROM users WHERE id IN "
                "('integration-user', 'linked-alice', 'cli-bob', 'failing-user')"
            )

    @pytest.mark.anyio
    async def test_ensure_user_creates_record(self, store: Any, monkeypatch: Any) -> None:
        """_ensure_user calls store.create_user_if_not_exists through the server module."""
        import mcp_awareness.server as server_mod

        # Point the middleware at our test store
        monkeypatch.setattr(server_mod, "store", store)

        async def inner_app(scope: Any, receive: Any, send: Any) -> None:
            pass

        mock_oauth = MagicMock()
        mock_oauth.validate.return_value = {
            "owner_id": "integration-user",
            "email": "int@example.com",
            "email_verified": "true",
            "name": "Integration",
            "oauth_subject": "int-sub",
            "oauth_issuer": TEST_ISSUER,
        }

        app = AuthMiddleware(
            inner_app,
            jwt_secret="",
            oauth_validator=mock_oauth,
            auto_provision=True,
        )

        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", b"Bearer oauth-token")],
        }

        async def noop_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        async def noop_send(msg: dict[str, Any]) -> None:
            pass

        await app(scope, noop_receive, noop_send)

        # Verify user was created in the real store
        user = store.get_user("integration-user")
        assert user is not None
        assert user["email"] == "int@example.com"

    @pytest.mark.anyio
    async def test_resolve_finds_already_linked_user(self, store: Any, monkeypatch: Any) -> None:
        """OAuth login resolves to existing user via oauth_subject lookup."""
        import mcp_awareness.server as server_mod

        monkeypatch.setattr(server_mod, "store", store)

        # Pre-create a linked user
        store.create_user_if_not_exists(
            "linked-alice", "alice@example.com", "Alice", "alice-sub", TEST_ISSUER
        )

        called_with_owner: list[str] = []

        async def inner_app(scope: Any, receive: Any, send: Any) -> None:
            from mcp_awareness.server import _owner_ctx

            called_with_owner.append(_owner_ctx.get())

        mock_oauth = MagicMock()
        mock_oauth.validate.return_value = {
            "owner_id": "alice-sub",
            "email": "alice@example.com",
            "oauth_subject": "alice-sub",
            "oauth_issuer": TEST_ISSUER,
        }

        app = AuthMiddleware(
            inner_app, jwt_secret="", oauth_validator=mock_oauth, auto_provision=False
        )
        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", b"Bearer oauth-token")],
        }

        async def noop_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        async def noop_send(msg: dict[str, Any]) -> None:
            pass

        await app(scope, noop_receive, noop_send)
        # Should resolve to the existing user's ID, not the raw sub claim
        assert called_with_owner == ["linked-alice"]

    @pytest.mark.anyio
    async def test_resolve_links_pre_provisioned_user_by_email(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """First OAuth login links to a pre-provisioned user matched by email."""
        import mcp_awareness.server as server_mod

        monkeypatch.setattr(server_mod, "store", store)

        # Pre-provision via CLI (no OAuth identity)
        store.create_user_if_not_exists("cli-bob", "bob@example.com", "Bob")

        called_with_owner: list[str] = []

        async def inner_app(scope: Any, receive: Any, send: Any) -> None:
            from mcp_awareness.server import _owner_ctx

            called_with_owner.append(_owner_ctx.get())

        mock_oauth = MagicMock()
        mock_oauth.validate.return_value = {
            "owner_id": "bob-sub-xyz",
            "email": "bob@example.com",
            "email_verified": "true",
            "oauth_subject": "bob-sub-xyz",
            "oauth_issuer": TEST_ISSUER,
        }

        app = AuthMiddleware(
            inner_app, jwt_secret="", oauth_validator=mock_oauth, auto_provision=False
        )
        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", b"Bearer oauth-token")],
        }

        async def noop_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        async def noop_send(msg: dict[str, Any]) -> None:
            pass

        await app(scope, noop_receive, noop_send)
        # Should resolve to the pre-provisioned user's ID via email linking
        assert called_with_owner == ["cli-bob"]
        # Verify OAuth identity was linked
        user = store.get_user_by_oauth(TEST_ISSUER, "bob-sub-xyz")
        assert user is not None
        assert user["id"] == "cli-bob"

    @pytest.mark.anyio
    async def test_resolve_enriches_missing_profile_fields(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """Returning user with missing email/name gets enriched from token claims."""
        import mcp_awareness.server as server_mod

        monkeypatch.setattr(server_mod, "store", store)

        # Create user without email or display_name (simulates auto-provision
        # from a token that lacked those claims)
        store.create_user_if_not_exists("linked-alice", None, None, "alice-sub", TEST_ISSUER)
        user = store.get_user("linked-alice")
        assert user is not None
        assert user["email"] is None
        assert user["display_name"] is None

        called_with_owner: list[str] = []

        async def inner_app(scope: Any, receive: Any, send: Any) -> None:
            from mcp_awareness.server import _owner_ctx

            called_with_owner.append(_owner_ctx.get())

        # Second login — this time the token has email and name
        mock_oauth = MagicMock()
        mock_oauth.validate.return_value = {
            "owner_id": "alice-sub",
            "email": "alice@example.com",
            "email_verified": "true",
            "name": "Alice",
            "oauth_subject": "alice-sub",
            "oauth_issuer": TEST_ISSUER,
        }

        app = AuthMiddleware(
            inner_app, jwt_secret="", oauth_validator=mock_oauth, auto_provision=False
        )
        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", b"Bearer oauth-token")],
        }

        async def noop_receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        async def noop_send(msg: dict[str, Any]) -> None:
            pass

        await app(scope, noop_receive, noop_send)
        assert called_with_owner == ["linked-alice"]

        # Verify profile was enriched
        user = store.get_user("linked-alice")
        assert user is not None
        assert user["email"] == "alice@example.com"
        assert user["display_name"] == "Alice"


_ME = {"owner_id": "sub-me", "oauth_subject": "sub-me", "oauth_issuer": TEST_ISSUER}
_MY_EMAIL = {"email": "me@example.com", "email_verified": "true"}
_UNVERIFIED = {"email": "me@example.com", "email_verified": "false"}


class TestWhichUserATokenBelongsTo:
    """What a valid OAuth token gives, by which users the server has."""

    @pytest.fixture(autouse=True)
    def _store(self, store: Any, monkeypatch: Any) -> Any:
        import mcp_awareness.server as server_mod

        monkeypatch.setattr(server_mod, "store", store)
        self._clear(store)
        yield
        self._clear(store)

    @staticmethod
    def _clear(store: Any) -> None:
        with store._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute(
                "DELETE FROM users WHERE id IN ('sub-me', 'me', 'me@example.com', '_system')"
            )

    @staticmethod
    async def _sign_in(
        claims: dict[str, str], userinfo: Any = None, **options: Any
    ) -> tuple[int, str, dict[str, str]]:
        """Send one request. Returns (status, the owner it ran as or the error, headers)."""
        from starlette.requests import Request
        from starlette.responses import PlainTextResponse

        from mcp_awareness.server import _owner_ctx

        async def inner_app(scope: Any, receive: Any, send: Any) -> None:
            await PlainTextResponse(_owner_ctx.get())(scope, receive, send)

        validator = MagicMock()
        validator.validate.return_value = dict(claims)
        validator.fetch_userinfo.side_effect = [userinfo or {}]
        app = AuthMiddleware(inner_app, jwt_secret="", oauth_validator=validator, **options)
        sent: list[dict[str, Any]] = []

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        scope = {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": [(b"authorization", b"Bearer token")],
        }
        await app(scope, Request(scope).receive, send)
        headers = {k.decode(): v.decode() for k, v in sent[0]["headers"]}
        return sent[0]["status"], sent[1]["body"].decode(), headers

    @pytest.mark.anyio
    @pytest.mark.parametrize("claims", [_ME, _ME | _MY_EMAIL, _ME | _UNVERIFIED])
    async def test_no_user(self, store: Any, claims: dict[str, str]) -> None:
        status, error, headers = await self._sign_in(claims)
        assert status == 403
        assert "no user for you" in error
        assert "www-authenticate" not in headers
        assert store.get_user("sub-me") is None

    @pytest.mark.anyio
    @pytest.mark.parametrize("claims", [_ME, _ME | _MY_EMAIL, _ME | _UNVERIFIED])
    async def test_auto_provision(self, store: Any, claims: dict[str, str]) -> None:
        for _ in range(2):  # the second time, the user exists
            assert (await self._sign_in(claims, auto_provision=True))[:2] == (200, "sub-me")
        user = store.get_user("sub-me")
        assert user["email"] == ("me@example.com" if claims == _ME | _MY_EMAIL else None)

    @pytest.mark.anyio
    async def test_auto_provision_with_an_email_another_user_has(self, store: Any) -> None:
        store.create_user_if_not_exists("me", "me@example.com", "Me", "other-sub", TEST_ISSUER)
        for _ in range(2):  # the second time, the user exists
            result = await self._sign_in(_ME | _MY_EMAIL | {"name": "Me"}, auto_provision=True)
            assert result[:2] == (200, "sub-me")
        assert store.get_user("sub-me")["email"] is None

    @pytest.mark.anyio
    async def test_email_links_only_if_verified(self, store: Any) -> None:
        store.create_user_if_not_exists("me", "me@example.com", "Me")
        assert (await self._sign_in(_ME | _UNVERIFIED))[0] == 403
        assert store.get_user("me")["oauth_subject"] is None
        assert (await self._sign_in(_ME | _MY_EMAIL))[:2] == (200, "me")
        # Linked now: the email no longer matters.
        assert (await self._sign_in(_ME | _UNVERIFIED))[:2] == (200, "me")

    @pytest.mark.anyio
    async def test_unverified_email_links_if_the_operator_allows_it(self, store: Any) -> None:
        store.create_user_if_not_exists("me", "me@example.com", "Me")
        result = await self._sign_in(_ME | _UNVERIFIED, require_verified_email=False)
        assert result[:2] == (200, "me")

    @pytest.mark.anyio
    async def test_unverified_email_is_not_stored(self, store: Any) -> None:
        store.create_user_if_not_exists("me", None, None, "sub-me", TEST_ISSUER)
        claims = _ME | _UNVERIFIED | {"name": "Me"}
        assert (await self._sign_in(claims))[:2] == (200, "me")
        user = store.get_user("me")
        assert (user["email"], user["display_name"]) == (None, "Me")

    @pytest.mark.anyio
    @pytest.mark.parametrize(("verified", "status"), [("true", 200), ("false", 403)])
    @pytest.mark.parametrize("auto_provision", [True, False])
    async def test_email_as_the_user_claim(
        self, store: Any, verified: str, status: int, auto_provision: bool
    ) -> None:
        store.create_user_if_not_exists("me@example.com")
        claims = {**_ME, "owner_id": "me@example.com", **_MY_EMAIL, "email_verified": verified}
        assert (await self._sign_in(claims, auto_provision=auto_provision))[0] == status

    @pytest.mark.anyio
    @pytest.mark.parametrize("auto_provision", [True, False])
    async def test_user_with_the_tokens_id(self, store: Any, auto_provision: bool) -> None:
        store.create_user_if_not_exists("me")
        claims = _ME | {"owner_id": "me"}
        for _ in range(2):  # the second time, it's linked
            result = await self._sign_in(claims, auto_provision=auto_provision)
            assert result[:2] == (200, "me")
        assert store.get_user("me")["oauth_subject"] == "sub-me"
        other = claims | {"oauth_subject": "someone-else"}
        assert (await self._sign_in(other, auto_provision=auto_provision))[0] == 403

    @pytest.mark.anyio
    @pytest.mark.parametrize("auto_provision", [True, False])
    @pytest.mark.parametrize(
        "state", ["another subject", "another issuer", "deleted", "deleted, never linked"]
    )
    async def test_user_with_the_tokens_id_that_is_not_theirs(
        self, store: Any, auto_provision: bool, state: str
    ) -> None:
        subject = "other-sub" if state == "another subject" else "sub-me"
        issuer = "https://old.example.com" if state == "another issuer" else TEST_ISSUER
        link = (None, None) if state == "deleted, never linked" else (subject, issuer)
        store.create_user_if_not_exists("sub-me", None, None, *link)
        if state.startswith("deleted"):
            with store._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
                cur.execute("UPDATE users SET deleted = now() WHERE id = 'sub-me'")
        assert (await self._sign_in(_ME, auto_provision=auto_provision))[0] == 403

    @pytest.mark.anyio
    @pytest.mark.parametrize("auto_provision", [True, False])
    @pytest.mark.parametrize(
        "failing",
        [
            "get_user_by_oauth",
            "link_oauth_identity",
            "link_oauth_identity_by_id",
            "create_user_if_not_exists",
        ],
    )
    async def test_a_database_error_is_a_503(
        self, store: Any, monkeypatch: Any, caplog: Any, failing: str, auto_provision: bool
    ) -> None:
        if failing == "create_user_if_not_exists" and not auto_provision:
            pytest.skip("not called")
        monkeypatch.setattr(store, failing, MagicMock(side_effect=RuntimeError("db down")))
        with caplog.at_level("WARNING", logger="mcp_awareness.middleware"):
            status, _, headers = await self._sign_in(_ME | _MY_EMAIL, auto_provision=auto_provision)
        assert (status, headers["retry-after"]) == (503, "5")
        assert any("User resolution failed" in r.message for r in caplog.records)

    @pytest.mark.anyio
    @pytest.mark.parametrize("auto_provision", [True, False])
    async def test_first_requests_at_once_all_get_the_user(
        self, store: Any, auto_provision: bool
    ) -> None:
        for _ in range(5):
            self._clear(store)
            store.create_user_if_not_exists("me", "me@example.com", "Me")
            results = await asyncio.gather(
                *(self._sign_in(_ME | _MY_EMAIL, auto_provision=auto_provision) for _ in range(6))
            )
            assert [r[:2] for r in results] == [(200, "me")] * 6

    @pytest.mark.anyio
    @pytest.mark.parametrize("auto_provision", [True, False])
    async def test_a_userinfo_outage(self, store: Any, auto_provision: bool) -> None:
        """Only someone who isn't linked yet has to wait for the provider."""
        from mcp_awareness.oauth import UserinfoUnavailable

        store.create_user_if_not_exists("me", "me@example.com", "Me")
        down = UserinfoUnavailable("down")
        assert (await self._sign_in(_ME, down, auto_provision=auto_provision))[0] == 503
        assert store.get_user("sub-me") is None
        result = await self._sign_in(_ME, _MY_EMAIL, auto_provision=auto_provision)
        assert result[:2] == (200, "me")

        with store._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute("UPDATE users SET display_name = NULL WHERE id = 'me'")
        result = await self._sign_in(_ME, down, auto_provision=auto_provision)
        assert result[:2] == (200, "me")

    def test_a_profile_update_leaves_out_an_email_another_user_has(self, store: Any) -> None:
        store.create_user_if_not_exists("me", "me@example.com", "Me")
        store.create_user_if_not_exists("sub-me")
        store.update_user_profile("sub-me", "me+2@example.com", "Also me")
        user = store.get_user("sub-me")
        assert (user["email"], user["display_name"]) == (None, "Also me")
        store.update_user_profile("sub-me", "other@example.com", "Ignored")
        user = store.get_user("sub-me")
        assert (user["email"], user["display_name"]) == ("other@example.com", "Also me")

    @pytest.mark.anyio
    @pytest.mark.parametrize(("required", "status"), [(True, 403), (False, 200)])
    async def test_id_that_is_an_email(self, store: Any, required: bool, status: int) -> None:
        store.create_user_if_not_exists("me@example.com")
        claims = _ME | {"owner_id": "me@example.com"}
        result = await self._sign_in(claims, require_verified_email=required)
        assert result[0] == status

    @pytest.mark.anyio
    @pytest.mark.parametrize("bad", ["a\ud800", "a\0"])
    async def test_text_postgres_cannot_store(self, store: Any, bad: str) -> None:
        result = await self._sign_in(_ME | {"name": bad}, auto_provision=True)
        assert result[:2] == (200, "sub-me")
        claims = _ME | {"owner_id": bad, "oauth_subject": bad}
        assert (await self._sign_in(claims, auto_provision=True))[0] == 403

    @pytest.mark.anyio
    @pytest.mark.parametrize("exists", [True, False])
    async def test_nobody_is_the_system_owner(self, store: Any, exists: bool) -> None:
        if exists:
            store.create_user_if_not_exists("_system")
        claims = _ME | {"owner_id": "_system"}
        assert (await self._sign_in(claims, auto_provision=True))[0] == 403

    @pytest.mark.anyio
    @pytest.mark.parametrize(("auto_provision", "status"), [(True, 200), (False, 403)])
    async def test_token_without_a_subject(
        self, store: Any, auto_provision: bool, status: int
    ) -> None:
        claims = {"owner_id": "me", "oauth_issuer": TEST_ISSUER}
        assert (await self._sign_in(claims, auto_provision=auto_provision))[0] == status
        store.create_user_if_not_exists("me")
        assert (await self._sign_in(claims, auto_provision=auto_provision))[:2] == (200, "me")


@pytest.mark.parametrize(("value", "expected"), [(None, True), ("true", True), ("false", False)])
def test_require_verified_email_setting(
    monkeypatch: Any, value: str | None, expected: bool
) -> None:
    import mcp_awareness.server as server_mod

    code = "import mcp_awareness.server as s; print(s.OAUTH_REQUIRE_VERIFIED_EMAIL)"
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWARENESS_")}
    if value is not None:
        env["AWARENESS_OAUTH_REQUIRE_VERIFIED_EMAIL"] = value
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert out.stdout.strip() == str(expected), out.stderr

    monkeypatch.setattr(server_mod, "AUTH_REQUIRED", True)
    monkeypatch.setattr(server_mod, "JWT_SECRET", "x" * 32)
    monkeypatch.setattr(server_mod, "OAUTH_REQUIRE_VERIFIED_EMAIL", expected)
    assert server_mod._wrap_with_auth(MagicMock()).require_verified_email is expected


@pytest.mark.parametrize(
    ("claims", "expected"),
    [
        ({"email_verified": True}, "true"),
        ({"email_verified": "true"}, "true"),
        ({"email_verified": False}, "false"),
        ({"email_verified": "false"}, "false"),
        ({"email_verified": None}, "false"),
        ({"email_verified": 1}, "false"),
        ({}, "false"),
    ],
)
def test_email_verified(claims: dict[str, object], expected: str) -> None:
    from mcp_awareness.oauth import _email_verified

    assert _email_verified(claims) == expected


class TestServerWiring:
    def test_build_oauth_validator_returns_none_without_issuer(self) -> None:
        """No OAuth validator when OAUTH_ISSUER is empty."""
        from mcp_awareness import server as server_mod

        original = server_mod.OAUTH_ISSUER
        try:
            server_mod.OAUTH_ISSUER = ""
            assert server_mod._build_oauth_validator() is None
        finally:
            server_mod.OAUTH_ISSUER = original

    def test_wrap_with_auth_uses_oauth_when_issuer_set(self) -> None:
        """_wrap_with_auth creates AuthMiddleware with OAuth validator when issuer is set."""
        from mcp_awareness import server as server_mod

        orig_issuer = server_mod.OAUTH_ISSUER
        orig_required = server_mod.AUTH_REQUIRED
        orig_secret = server_mod.JWT_SECRET
        try:
            server_mod.OAUTH_ISSUER = TEST_ISSUER
            server_mod.AUTH_REQUIRED = True
            server_mod.JWT_SECRET = ""  # No self-signed — OAuth only

            async def dummy(scope: Any, receive: Any, send: Any) -> None:
                pass

            wrapped = server_mod._wrap_with_auth(dummy)
            assert isinstance(wrapped, AuthMiddleware)
            assert wrapped.oauth_validator is not None
        finally:
            server_mod.OAUTH_ISSUER = orig_issuer
            server_mod.AUTH_REQUIRED = orig_required
            server_mod.JWT_SECRET = orig_secret

    def test_build_oauth_validator_returns_validator_with_issuer(self) -> None:
        """OAuth validator created when OAUTH_ISSUER is set."""
        from mcp_awareness import server as server_mod

        original = server_mod.OAUTH_ISSUER
        try:
            server_mod.OAUTH_ISSUER = TEST_ISSUER
            validator = server_mod._build_oauth_validator()
            assert validator is not None
            from mcp_awareness.oauth import OAuthTokenValidator

            assert isinstance(validator, OAuthTokenValidator)
        finally:
            server_mod.OAUTH_ISSUER = original


class TestAutoProvisioning:
    @pytest.fixture(autouse=True)
    def _cleanup_oauth_users(self, store: Any) -> Any:
        yield
        # Clean up OAuth test users that aren't covered by conftest clear(TEST_OWNER)
        with store._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute(
                "DELETE FROM users WHERE id LIKE 'oauth-%' OR id LIKE 'pre-%' OR id LIKE 'linked-%'"
            )

    def test_create_user_with_oauth_identity(self, store: Any) -> None:
        """Auto-provisioning stores OAuth identity fields."""
        store.create_user_if_not_exists(
            "oauth-carol", "carol@example.com", "Carol", "carol-sub-123", TEST_ISSUER
        )
        user = store.get_user("oauth-carol")
        assert user is not None
        assert user["id"] == "oauth-carol"

    def test_get_user_by_oauth(self, store: Any) -> None:
        """Look up user by OAuth issuer + subject pair."""
        store.create_user_if_not_exists(
            "oauth-dan", "dan@example.com", "Dan", "dan-sub-456", TEST_ISSUER
        )
        user = store.get_user_by_oauth(TEST_ISSUER, "dan-sub-456")
        assert user is not None
        assert user["id"] == "oauth-dan"

    def test_get_user_by_oauth_not_found(self, store: Any) -> None:
        user = store.get_user_by_oauth(TEST_ISSUER, "nonexistent-sub")
        assert user is None

    def test_create_user_if_not_exists(self, store: Any) -> None:
        """Auto-provisioning creates a user that didn't exist."""
        store.create_user_if_not_exists("oauth-alice", "alice@example.com", "Alice")
        user = store.get_user("oauth-alice")
        assert user is not None
        assert user["id"] == "oauth-alice"
        assert user["email"] == "alice@example.com"
        assert user["display_name"] == "Alice"

    def test_create_user_if_not_exists_no_op_when_exists(self, store: Any) -> None:
        """Auto-provisioning is a no-op for existing users."""
        store.create_user_if_not_exists("oauth-bob", "bob@example.com", "Bob")
        # Create again with different email — should NOT update
        store.create_user_if_not_exists("oauth-bob", "new@example.com", "New Bob")
        user = store.get_user("oauth-bob")
        assert user is not None
        assert user["email"] == "bob@example.com"  # Original preserved

    def test_get_user_returns_none_for_unknown(self, store: Any) -> None:
        user = store.get_user("nonexistent-user")
        assert user is None

    def test_link_oauth_identity_by_email(self, store: Any) -> None:
        """Pre-provisioned user (CLI) gets linked on first OAuth login by email match."""
        # Pre-provision via CLI (no OAuth identity yet)
        store.create_user_if_not_exists("pre-user", "pre@example.com", "Pre User")
        # First OAuth login — link by email
        linked_id = store.link_oauth_identity("pre-sub-789", TEST_ISSUER, "pre@example.com")
        assert linked_id == "pre-user"
        # Verify OAuth columns populated
        user = store.get_user_by_oauth(TEST_ISSUER, "pre-sub-789")
        assert user is not None
        assert user["id"] == "pre-user"

    def test_link_oauth_identity_no_match(self, store: Any) -> None:
        """Linking returns None when no user has the given email."""
        linked_id = store.link_oauth_identity("orphan-sub", TEST_ISSUER, "nobody@example.com")
        assert linked_id is None

    def test_link_oauth_identity_already_linked(self, store: Any) -> None:
        """Linking is a no-op if user already has an OAuth identity."""
        store.create_user_if_not_exists(
            "linked-user", "linked@example.com", "Linked", "existing-sub", TEST_ISSUER
        )
        # Try to link again with different sub — should not overwrite
        linked_id = store.link_oauth_identity("new-sub", TEST_ISSUER, "linked@example.com")
        assert linked_id is None  # Already linked, no update

    def test_update_user_profile_fills_missing_email(self, store: Any) -> None:
        """User created without email gets email populated on enrichment."""
        store.create_user_if_not_exists("oauth-noemail", None, None, "noemail-sub", TEST_ISSUER)
        user = store.get_user("oauth-noemail")
        assert user is not None
        assert user["email"] is None

        store.update_user_profile("oauth-noemail", email="enriched@example.com")
        user = store.get_user("oauth-noemail")
        assert user is not None
        assert user["email"] == "enriched@example.com"

    def test_update_user_profile_does_not_overwrite_existing_email(self, store: Any) -> None:
        """Existing email is NOT overwritten by a different email."""
        store.create_user_if_not_exists(
            "oauth-hasemail", "original@example.com", None, "hasemail-sub", TEST_ISSUER
        )
        store.update_user_profile("oauth-hasemail", email="different@example.com")
        user = store.get_user("oauth-hasemail")
        assert user is not None
        assert user["email"] == "original@example.com"  # Original preserved

    def test_update_user_profile_fills_missing_display_name(self, store: Any) -> None:
        """User created without display_name gets it populated on enrichment."""
        store.create_user_if_not_exists(
            "oauth-noname", "noname@example.com", None, "noname-sub", TEST_ISSUER
        )
        store.update_user_profile("oauth-noname", display_name="Enriched Name")
        user = store.get_user("oauth-noname")
        assert user is not None
        assert user["display_name"] == "Enriched Name"

    def test_update_user_profile_does_not_overwrite_existing_display_name(self, store: Any) -> None:
        """Existing display_name is NOT overwritten."""
        store.create_user_if_not_exists(
            "oauth-hasname", "hasname@example.com", "Original Name", "hasname-sub", TEST_ISSUER
        )
        store.update_user_profile("oauth-hasname", display_name="New Name")
        user = store.get_user("oauth-hasname")
        assert user is not None
        assert user["display_name"] == "Original Name"  # Original preserved


# ---------------------------------------------------------------------------
# Userinfo endpoint tests
# ---------------------------------------------------------------------------


class TestFetchUserinfo:
    def _make_validator_with_userinfo(self, userinfo_endpoint: str = "") -> OAuthTokenValidator:
        """Create a validator with a pre-set userinfo endpoint (skip real discovery)."""
        from unittest.mock import patch

        with patch(
            "mcp_awareness.oauth.urllib.request.urlopen",
            side_effect=Exception("no network"),
        ):
            validator = OAuthTokenValidator(
                issuer=TEST_ISSUER,
                audience=TEST_AUDIENCE,
            )
        validator._userinfo_endpoint = userinfo_endpoint
        return validator

    def test_returns_profile_data(self) -> None:
        """fetch_userinfo returns parsed profile when endpoint is configured."""
        from unittest.mock import patch

        validator = self._make_validator_with_userinfo("https://auth.example.com/oauth2/userinfo")
        userinfo_response = json.dumps(
            {
                "sub": "user_123",
                "email": "alice@example.com",
                "name": "Alice Smith",
            }
        ).encode()

        mock_resp = MagicMock()
        mock_resp.read.return_value = userinfo_response
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("mcp_awareness.oauth.urllib.request.urlopen", return_value=mock_resp):
            result = validator.fetch_userinfo("fake-token")

        assert result["email"] == "alice@example.com"
        assert result["name"] == "Alice Smith"
        assert result["sub"] == "user_123"

    def test_returns_empty_dict_when_no_endpoint(self) -> None:
        """fetch_userinfo returns {} when no userinfo endpoint is configured."""
        validator = self._make_validator_with_userinfo("")
        result = validator.fetch_userinfo("fake-token")
        assert result == {}

    @pytest.mark.parametrize(
        ("failure", "try_later"),
        [
            (OSError("connection refused"), True),
            (HTTPError("u", 503, "down", Message(), None), True),
            (HTTPError("u", 408, "too slow", Message(), None), True),
            (HTTPError("u", 429, "slow down", Message(), None), True),
            (HTTPError("u", 401, "not for this token", Message(), None), False),
        ],
    )
    def test_failed_request(self, failure: Exception, try_later: bool) -> None:
        """An outage is told apart from a provider that refuses the token."""
        from unittest.mock import patch

        from mcp_awareness.oauth import UserinfoUnavailable

        validator = self._make_validator_with_userinfo("https://auth.example.com/oauth2/userinfo")
        with patch("mcp_awareness.oauth.urllib.request.urlopen", side_effect=failure):
            if try_later:
                with pytest.raises(UserinfoUnavailable):
                    validator.fetch_userinfo("fake-token")
            else:
                assert validator.fetch_userinfo("fake-token") == {}

    def test_sends_bearer_token(self) -> None:
        """fetch_userinfo sends the access token in the Authorization header."""
        from unittest.mock import patch

        validator = self._make_validator_with_userinfo("https://auth.example.com/oauth2/userinfo")
        userinfo_response = json.dumps({"sub": "user_123"}).encode()

        mock_resp = MagicMock()
        mock_resp.read.return_value = userinfo_response
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch(
            "mcp_awareness.oauth.urllib.request.urlopen", return_value=mock_resp
        ) as mock_urlopen:
            validator.fetch_userinfo("my-secret-token")
            req = mock_urlopen.call_args[0][0]
            assert req.get_header("Authorization") == "Bearer my-secret-token"

    def test_filters_non_string_values(self) -> None:
        """fetch_userinfo returns string values, and email_verified as text."""
        from unittest.mock import patch

        validator = self._make_validator_with_userinfo("https://auth.example.com/oauth2/userinfo")
        # Response includes non-string fields (e.g. boolean, int)
        userinfo_response = json.dumps(
            {
                "sub": "user_123",
                "email": "alice@example.com",
                "email_verified": True,
                "updated_at": 1234567890,
            }
        ).encode()

        mock_resp = MagicMock()
        mock_resp.read.return_value = userinfo_response
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("mcp_awareness.oauth.urllib.request.urlopen", return_value=mock_resp):
            result = validator.fetch_userinfo("fake-token")

        assert result == {
            "sub": "user_123",
            "email": "alice@example.com",
            "email_verified": "true",
        }
        assert "updated_at" not in result
