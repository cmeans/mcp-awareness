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

"""ASGI middleware for health checks, favicon, and secret-path routing."""

from __future__ import annotations

import asyncio
import logging
import pathlib
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .health import HEALTH_TIMEOUT

logger = logging.getLogger(__name__)

# Cap on the number of owner_id keys tracked in AuthMiddleware._owner_inflight.
# Bounds memory in long-running deployments; LRU-evicts on overflow.
_MAX_OWNERS = 10_000

# The /health check is injected so middleware doesn't depend on server globals. It
# gets the request's scope and returns the HTTP status and the JSON reply.
HealthBuilder = Callable[[Scope], Awaitable[tuple[int, dict[str, Any]]]]

HEALTH_PATH = "/health"
# Liveness: answers as long as the process serves HTTP, without touching the database
# or the embedding provider, so a database outage can't get the process restarted.
LIVENESS_PATH = "/livez"
_NO_STORE = {"Cache-Control": "no-store"}
# Set in scope["state"] by AuthMiddleware when a request to a public /health path
# carries a token it accepts. The path answers either way.
_AUTHENTICATED = "awareness_authenticated"


def is_authenticated(scope: Scope) -> bool:
    """Whether AuthMiddleware accepted this request's token on a public /health path."""
    return bool(scope.get("state", {}).get(_AUTHENTICATED))


async def _serve_health(
    kind: str, health_builder: HealthBuilder, scope: Scope, receive: Receive, send: Send
) -> None:
    """Answer /health (readiness, checks dependencies) or /livez (liveness, checks nothing)."""
    if kind == LIVENESS_PATH:
        resp = JSONResponse({"status": "ok"}, headers=_NO_STORE)
    else:
        status_code, payload = await health_builder(scope)
        resp = JSONResponse(payload, status_code=status_code, headers=_NO_STORE)
    await resp(scope, receive, send)


# Favicon bytes loaded once at import time (~15 KB).
_FAVICON_PATH = pathlib.Path(__file__).parent / "favicon.ico"
_FAVICON_BYTES: bytes | None = _FAVICON_PATH.read_bytes() if _FAVICON_PATH.exists() else None

# SVG icons loaded once at import time from the bundled icons/ directory.
_ICONS_DIR = pathlib.Path(__file__).parent / "icons"
_ICON_CACHE: dict[str, bytes] = {}
if _ICONS_DIR.is_dir():
    for _svg_file in _ICONS_DIR.glob("*.svg"):
        _ICON_CACHE[_svg_file.name] = _svg_file.read_bytes()


def _serve_icon(path: str) -> Response | None:
    """Return a Response for /icons/<name> requests, or None if not found."""
    if not path.startswith("/icons/"):
        return None
    filename = path[7:]  # Strip "/icons/"
    if "/" in filename or "\\" in filename or ".." in filename:
        return Response("Not Found", status_code=404)
    content = _ICON_CACHE.get(filename)
    if content is None:
        return Response("Not Found", status_code=404)
    return Response(
        content,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


class SecretPathMiddleware:
    """Rewrite /SECRET/mcp -> /mcp, serve /SECRET/health and /SECRET/livez, reject the rest."""

    def __init__(
        self,
        app: ASGIApp,
        prefix: str,
        health_builder: HealthBuilder,
    ) -> None:
        self.app = app
        self.prefix = prefix.rstrip("/")
        self.health_builder = health_builder

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            path: str = scope.get("path", "")
            # Favicon — served publicly (no secret path required) so external
            # services like Google's favicon crawler can fetch it.
            if path == "/favicon.ico" and _FAVICON_BYTES is not None:
                resp = Response(_FAVICON_BYTES, media_type="image/x-icon")
                await resp(scope, receive, send)
                return
            # Icons — served publicly (no secret path required)
            icon_resp = _serve_icon(path)
            if icon_resp is not None:
                await icon_resp(scope, receive, send)
                return
            # Health endpoints — served at /SECRET/health and /SECRET/livez only
            for kind in (HEALTH_PATH, LIVENESS_PATH):
                if path == f"{self.prefix}{kind}":
                    await _serve_health(kind, self.health_builder, scope, receive, send)
                    return
            if path.startswith(self.prefix):
                scope = dict(scope)
                scope["path"] = path[len(self.prefix) :] or "/"
                await self.app(scope, receive, send)
                return
            # Not the secret path — 404
            not_found = Response("Not Found", status_code=404)
            await not_found(scope, receive, send)
            return
        await self.app(scope, receive, send)


class HealthMiddleware:
    """Serve /health and /livez, pass everything else to the MCP app."""

    def __init__(self, app: ASGIApp, health_builder: HealthBuilder) -> None:
        self.app = app
        self.health_builder = health_builder

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            path = scope.get("path", "")
            if path in (HEALTH_PATH, LIVENESS_PATH):
                await _serve_health(path, self.health_builder, scope, receive, send)
                return
            if path == "/favicon.ico" and _FAVICON_BYTES is not None:
                resp = Response(_FAVICON_BYTES, media_type="image/x-icon")
                await resp(scope, receive, send)
                return
            icon_resp = _serve_icon(path)
            if icon_resp is not None:
                await icon_resp(scope, receive, send)
                return
        await self.app(scope, receive, send)


class WellKnownMiddleware:
    """Serve /.well-known/oauth-protected-resource (RFC 9728)."""

    def __init__(
        self,
        app: ASGIApp,
        oauth_issuer: str,
        public_url: str = "",
        mount_path: str = "",
        host: str = "localhost",
        port: int = 8420,
    ) -> None:
        self.app = app
        self.oauth_issuer = oauth_issuer.rstrip("/")
        self.mount_path = mount_path
        # Static resource URL if public_url is configured
        self._static_resource_url = (
            f"{public_url.rstrip('/')}{mount_path}/mcp" if public_url else ""
        )

    def _resource_url(self, scope: Scope) -> str:
        """Derive the resource URL from config or request headers."""
        if self._static_resource_url:
            return self._static_resource_url
        # Fallback: derive from Host header in the request
        headers = dict(scope.get("headers", []))
        host_header = headers.get(b"host", b"").decode()
        if host_header:
            return f"https://{host_header}{self.mount_path}/mcp"
        return f"https://localhost{self.mount_path}/mcp"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            path = scope.get("path", "")
            if path == "/.well-known/oauth-protected-resource":
                metadata = {
                    "resource": self._resource_url(scope),
                    "authorization_servers": [self.oauth_issuer],
                    "token_methods": ["Bearer"],
                }
                resp = JSONResponse(metadata)
                await resp(scope, receive, send)
                return
        await self.app(scope, receive, send)


# Seconds a client should wait before retrying when the OAuth provider's
# signing keys can't be fetched.
_KEYS_UNAVAILABLE_RETRY_AFTER = 10


# "Signing keys unavailable" warnings are logged at most this often.
_KEYS_UNAVAILABLE_LOG_INTERVAL = 60.0
_keys_unavailable_logged_at: float | None = None


class _SigningKeysUnavailable(Exception):
    """The OAuth provider's signing keys couldn't be fetched to check a token."""


def _log_keys_unavailable(exc: Exception) -> None:
    """Warn that the signing keys are unavailable, at most once a minute.

    The exception's message names the JWKS URL, already made safe to log.
    """
    global _keys_unavailable_logged_at
    now = time.monotonic()
    if (
        _keys_unavailable_logged_at is None
        or now - _keys_unavailable_logged_at >= _KEYS_UNAVAILABLE_LOG_INTERVAL
    ):
        _keys_unavailable_logged_at = now
        logger.warning("OAuth signing keys unavailable: %s", exc)


def _is_self_signed_token(token: str) -> bool:
    """True if the token's header names an HMAC (HS*) algorithm."""
    import jwt

    try:
        alg = jwt.get_unverified_header(token).get("alg")
    except jwt.InvalidTokenError:
        return False
    return isinstance(alg, str) and alg.upper().startswith("HS")


class AuthMiddleware:
    """Validate JWT Bearer token and set owner context.

    Supports dual auth: self-signed JWTs (via shared secret) and OAuth provider
    tokens (via JWKS). Self-signed is tried first; if it fails and an OAuth
    validator is configured, the token is validated against the provider's keys.

    Includes per-owner concurrency limiting to prevent a single aggressive
    client from saturating the connection pool and DOSing other tenants.
    """

    def __init__(
        self,
        app: ASGIApp,
        jwt_secret: str,
        algorithm: str = "HS256",
        oauth_validator: object | None = None,
        auto_provision: bool = False,
        resource_metadata_url: str = "",
        max_concurrent_per_owner: int = 3,
        mount_path: str = "",
    ) -> None:
        self.app = app
        # Health and liveness are public: at the root, and under the secret path when
        # one is set (SecretPathMiddleware runs inside this one and serves them there).
        prefix = mount_path.rstrip("/")
        self._public_paths = {"/favicon.ico", HEALTH_PATH, LIVENESS_PATH}
        # /<mount>/health answers without a token, but a token it accepts shows more
        # (the server's _public_health_check). Root /health shows the same either way.
        self._health_paths: set[str] = set()
        if prefix:
            self._public_paths |= {f"{prefix}{HEALTH_PATH}", f"{prefix}{LIVENESS_PATH}"}
            self._health_paths.add(f"{prefix}{HEALTH_PATH}")
        self.jwt_secret = jwt_secret
        self.algorithm = algorithm
        self.oauth_validator = oauth_validator
        self.auto_provision = auto_provision
        self.resource_metadata_url = resource_metadata_url
        self._max_concurrent = max_concurrent_per_owner
        self._owner_inflight: OrderedDict[str, int] = OrderedDict()
        self._owner_lock = asyncio.Lock()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        headers = dict(scope.get("headers", []))
        # latin-1 decodes any bytes: a malformed header is refused below, not a 500.
        auth_header = headers.get(b"authorization", b"").decode("latin-1")
        # RFC 7235: auth scheme is case-insensitive
        has_bearer = auth_header.lower().startswith("bearer ")
        token = auth_header[7:]  # Strip "Bearer " (or "bearer ", etc.)

        # /health is public, but a token it accepts marks the request, so the reply
        # can include what only signed-in callers see. Never refused for the token.
        if path in self._health_paths:
            if has_bearer and await self._token_valid(token):
                scope = dict(scope)
                scope["state"] = {**scope.get("state", {}), _AUTHENTICATED: True}
            await self.app(scope, receive, send)
            return

        # Skip auth for health, favicon, well-known, icons, and non-MCP paths
        if (
            path in self._public_paths
            or path.startswith("/.well-known/")
            or path.startswith("/icons/")
        ):
            await self.app(scope, receive, send)
            return

        if not has_bearer:
            resp = self._unauthorized("Missing or invalid Authorization header")
            await resp(scope, receive, send)
            return

        try:
            owner_id, error = await self._authenticate(token)
        except _SigningKeysUnavailable:
            # Our side can't check the token right now. A 401 would make the
            # client throw away a token that may well be valid (#420).
            resp = JSONResponse(
                {"error": "Can't verify the token right now; try again shortly"},
                status_code=503,
                headers={"Retry-After": str(_KEYS_UNAVAILABLE_RETRY_AFTER)},
            )
            await resp(scope, receive, send)
            return

        if owner_id is None:
            resp = self._unauthorized(error or "Invalid token")
            await resp(scope, receive, send)
            return

        # Per-owner concurrency limit — prevents one client from DOSing others.
        # Counter-based; intrinsically bounded by _MAX_OWNERS via LRU eviction.
        async with self._owner_lock:
            inflight = self._owner_inflight.get(owner_id, 0)
            over_limit = inflight >= self._max_concurrent
            if not over_limit:
                self._owner_inflight[owner_id] = inflight + 1
                self._owner_inflight.move_to_end(owner_id)
                if len(self._owner_inflight) > _MAX_OWNERS:
                    self._owner_inflight.popitem(last=False)

        if over_limit:
            resp = JSONResponse({"error": "Too many concurrent requests"}, status_code=429)
            await resp(scope, receive, send)
            return

        # Set owner context for downstream handlers
        from .server import _owner_ctx

        token_reset = _owner_ctx.set(owner_id)
        try:
            await self.app(scope, receive, send)
        finally:
            _owner_ctx.reset(token_reset)
            async with self._owner_lock:
                new_count = self._owner_inflight.get(owner_id, 1) - 1
                if new_count <= 0:
                    self._owner_inflight.pop(owner_id, None)
                else:
                    self._owner_inflight[owner_id] = new_count

    async def _token_valid(self, token: str) -> bool:
        """Whether a token is valid, for /<mount>/health: no user lookup, no writes.

        Unlike _authenticate it never touches the store or the provider's userinfo
        (accepting a token never depended on them), and an OAuth check is given up
        after HEALTH_TIMEOUT, so a hung database or provider can't hold up /health.
        """
        if self._try_self_signed(token)[0] is not None:
            return True
        if self.oauth_validator is None or _is_self_signed_token(token):
            return False
        validate = self.oauth_validator.validate  # type: ignore[attr-defined]
        try:
            await asyncio.wait_for(asyncio.to_thread(validate, token), HEALTH_TIMEOUT)
        except Exception:
            logger.debug("Token sent to /health not accepted", exc_info=True)
            return False
        return True

    async def _authenticate(self, token: str) -> tuple[str | None, str | None]:
        """Validate a token: (owner_id, None) if accepted, else (None, error or None).

        Raises _SigningKeysUnavailable when the OAuth provider's keys can't be had.
        """
        # Try self-signed JWT first
        owner_id, error = self._try_self_signed(token)

        # Fall back to OAuth provider validation. A self-signed (HS*) token
        # that failed above is never an OAuth token: don't send it there, or
        # an expired one would get a retryable 503 during a provider outage.
        if (
            owner_id is None
            and self.oauth_validator is not None
            and not _is_self_signed_token(token)
        ):
            owner_id = await self._try_oauth(token)
            if owner_id is not None:
                error = None
        return owner_id, error

    def _try_self_signed(self, token: str) -> tuple[str | None, str | None]:
        """Validate a self-signed JWT (from mcp-awareness-token CLI).

        Returns (owner_id, error_message). On success error is None.
        On failure owner_id is None and error carries the reason.
        """
        if not self.jwt_secret:
            return None, None
        try:
            import jwt

            payload = jwt.decode(
                token,
                self.jwt_secret,
                algorithms=[self.algorithm],
                options={"verify_iat": True},
            )
            owner_id: str | None = payload.get("sub")
            if owner_id:
                return owner_id, None
            return None, "JWT missing 'sub' claim"
        except Exception as exc:
            import jwt as jwt_mod

            if isinstance(exc, jwt_mod.ExpiredSignatureError):
                return None, "Token expired"
            if isinstance(exc, jwt_mod.InvalidTokenError):
                return None, "Invalid token"
            return None, None

    async def _try_oauth(self, token: str) -> str | None:
        """Validate an OAuth token against the external provider's JWKS.

        Returns the owner id, or None if the token is invalid. Raises
        ``_SigningKeysUnavailable`` if the provider's signing keys couldn't be
        fetched, so the token can't be checked either way.
        """
        import asyncio

        from jwt import PyJWKClientConnectionError

        from .oauth import OAuthTokenValidator

        validator: OAuthTokenValidator = self.oauth_validator  # type: ignore[assignment]
        try:
            claims = await asyncio.to_thread(validator.validate, token)
        except PyJWKClientConnectionError as exc:
            _log_keys_unavailable(exc)
            raise _SigningKeysUnavailable from exc
        except Exception:
            logger.warning("OAuth token validation failed", exc_info=True)
            return None

        # Enrich claims from userinfo endpoint when token lacks identity fields
        # (e.g. WorkOS AuthKit access tokens omit email and name)
        if "email" not in claims and hasattr(validator, "fetch_userinfo"):
            userinfo = await asyncio.to_thread(validator.fetch_userinfo, token)
            if "email" in userinfo:
                claims["email"] = userinfo["email"]
            if "name" in userinfo or "preferred_username" in userinfo:
                claims["name"] = userinfo.get("name") or userinfo.get("preferred_username", "")

        owner_id = claims["owner_id"]
        oauth_subject = claims.get("oauth_subject")
        oauth_issuer = claims.get("oauth_issuer")
        email = claims.get("email")

        # Resolve user identity: OAuth lookup → email link → auto-provision
        # Run in thread to avoid blocking event loop with sync DB calls
        resolved_id = await asyncio.to_thread(
            self._resolve_user,
            owner_id,
            email,
            claims.get("name"),
            oauth_subject,
            oauth_issuer,
        )

        return resolved_id or owner_id

    def _resolve_user(
        self,
        owner_id: str,
        email: str | None,
        display_name: str | None,
        oauth_subject: str | None,
        oauth_issuer: str | None,
    ) -> str | None:
        """Resolve OAuth token to a local user, linking or creating as needed.

        Resolution order:
        1. Look up by OAuth identity (issuer + subject) — already linked user
        2. If email present, try to link to a pre-provisioned user by email
        3. If auto_provision enabled, create a new user
        4. Otherwise return None (use owner_id from token as-is)
        """
        try:
            from .server import store

            # 1. Already linked?
            if oauth_issuer and oauth_subject:
                existing = store.get_user_by_oauth(oauth_issuer, oauth_subject)
                if existing:
                    # Enrich user profile on login if fields are missing
                    if email or display_name:
                        store.update_user_profile(str(existing["id"]), email, display_name)
                    return str(existing["id"])

            # 2. Pre-provisioned user with matching email? Link on first login.
            if email and oauth_subject and oauth_issuer:
                linked_id = store.link_oauth_identity(oauth_subject, oauth_issuer, email)
                if linked_id:
                    return str(linked_id)

            # 3. Auto-provision new user
            if self.auto_provision:
                store.create_user_if_not_exists(
                    owner_id, email, display_name, oauth_subject, oauth_issuer
                )
                return owner_id

        except Exception:
            # Don't fail the request if user resolution fails
            logger.warning("User resolution failed for owner_id=%s", owner_id, exc_info=True)

        return None

    def _unauthorized(self, message: str) -> JSONResponse:
        """Build a 401 response with proper WWW-Authenticate header."""
        headers: dict[str, str] = {}
        if self.resource_metadata_url:
            headers["WWW-Authenticate"] = f'Bearer resource_metadata="{self.resource_metadata_url}"'
        else:
            headers["WWW-Authenticate"] = "Bearer"
        return JSONResponse({"error": message}, status_code=401, headers=headers)


# ---------------------------------------------------------------------------
# MCP request logger — logs method, session ID, and response status for /mcp
# ---------------------------------------------------------------------------


class McpRequestLogger:
    """ASGI middleware that logs MCP request headers for session debugging.

    Logs method, Mcp-Session-Id (if present), and response status code
    for every request to the MCP endpoint. Placed outside the session
    registry so it captures both intercepted and pass-through requests.
    """

    def __init__(self, app: ASGIApp, mcp_path: str = "/mcp") -> None:
        self.app = app
        self.mcp_path = mcp_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path != self.mcp_path:
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "")
        headers = dict(scope.get("headers", []))
        session_id = headers.get(b"mcp-session-id", b"").decode() or None
        client = scope.get("client")
        client_ip = client[0] if client else "unknown"

        captured_status = 0

        async def logging_send(message: Message) -> None:
            nonlocal captured_status
            if message["type"] == "http.response.start":
                captured_status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, logging_send)
        finally:
            session_label = (
                session_id[:12] + "…" if session_id and len(session_id) > 12 else session_id
            )
            logger.info(
                "MCP %s %s session=%s client=%s status=%d",
                method,
                path,
                session_label or "none",
                client_ip,
                captured_status,
            )
