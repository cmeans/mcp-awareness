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
from functools import partial
from typing import Any

from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import caller
from .agent_keys import KEY_PREFIX, is_well_formed, key_hash
from .failed_keys import FailedKeys, address_group
from .health import HEALTH_TIMEOUT
from .oauth import NowAndThen, OAuthTokenValidator
from .oauth_proxy import resolve_client_ip

logger = logging.getLogger(__name__)

# Cap on the number of owner_id keys tracked in AuthMiddleware._owner_inflight and
# _owner_streams.
# Bounds memory in long-running deployments; LRU-evicts on overflow.
_MAX_OWNERS = 10_000

# The /health check is injected so middleware doesn't depend on server globals. It
# gets the request's scope and returns the HTTP status and the JSON reply.
HealthBuilder = Callable[[Scope], Awaitable[tuple[int, dict[str, Any]]]]


def is_listening(scope: Scope, mcp_path: str) -> bool:
    """Whether this request opens a stream of changes instead of making a call.

    That's a GET in the protocol versions with sessions, and subscriptions/listen in
    the later ones. There the SDK refuses a request whose Mcp-Method header differs
    from its body, so the header is enough. The older ones ignore that header, so a
    call that has it is still a call.
    """
    if scope["path"] != mcp_path:
        return False
    if scope["method"] == "GET":
        return True
    methods = {v for k, v in scope["headers"] if k == b"mcp-method"}
    versions = {v.decode("latin-1") for k, v in scope["headers"] if k == b"mcp-protocol-version"}
    return (
        scope["method"] == "POST"
        and methods == {b"subscriptions/listen"}
        and bool(versions)
        and versions.isdisjoint(HANDSHAKE_PROTOCOL_VERSIONS)
    )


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


RESOURCE_METADATA_PATH = "/.well-known/oauth-protected-resource"


class WellKnownMiddleware:
    """Serve /.well-known/oauth-protected-resource (RFC 9728).

    With a secret path it's there too, because that's the address a 401 gives, and a
    firewall may let nothing else through.
    """

    def __init__(
        self,
        app: ASGIApp,
        oauth_issuer: str,
        public_url: str = "",
        mount_path: str = "",
        host: str = "localhost",
        port: int = 8420,
        find_validator: Callable[[], OAuthTokenValidator | None] = lambda: None,
    ) -> None:
        """*find_validator* gives what checks the tokens: it knows how the provider writes
        its issuer, which clients may compare letter by letter."""
        self.app = app
        self.oauth_issuer = oauth_issuer
        self._find_validator = find_validator
        self._ask_provider = NowAndThen(self._discover)
        mount_path = self.mount_path = mount_path.rstrip("/")
        self._paths = (RESOURCE_METADATA_PATH, mount_path + RESOURCE_METADATA_PATH)
        # Static resource URL if public_url is configured
        self._static_resource_url = (
            f"{public_url.rstrip('/')}{mount_path}/mcp" if public_url else ""
        )

    def _discover(self) -> None:
        if validator := self._find_validator():
            validator.discover()

    async def _issuer(self) -> str:
        validator = self._find_validator()
        if validator is None:
            return self.oauth_issuer
        if not validator.issuer_known:
            await self._ask_provider()
        return validator.declared_issuer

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
            if path in self._paths:
                metadata = {
                    "resource": self._resource_url(scope),
                    "authorization_servers": [await self._issuer()],
                    "token_methods": ["Bearer"],
                }
                resp = JSONResponse(metadata)
                await resp(scope, receive, send)
                return
        await self.app(scope, receive, send)


# Seconds a client should wait before retrying when the OAuth provider's
# signing keys can't be fetched.
_KEYS_UNAVAILABLE_RETRY_AFTER = 10
# The same, when the user a token belongs to can't be looked up.
_USER_LOOKUP_RETRY_AFTER = 5
# Key lookups that may be in the database at once, for all callers together: whose a key
# is isn't known until it's found, and anyone can send a made-up one. Well below the
# store's 10 connections, so a flood of them leaves some for everything else.
_MAX_KEY_LOOKUPS = 3
# Longest OAuth client name to record with each change.
_MAX_CLIENT_ID = 200
# Seconds a request waits for its key to be looked up, its turn included, before a 503.
_KEY_LOOKUP_TIMEOUT = 5.0
# Owns the shared schemas. Nobody can sign in as it with an OAuth token.
_SYSTEM_OWNER = "_system"


# "Signing keys unavailable" warnings are logged at most this often.
_KEYS_UNAVAILABLE_LOG_INTERVAL = 60.0
_keys_unavailable_logged_at: float | None = None


class _UserLookupFailed(Exception):
    """The database couldn't say which user a valid token belongs to."""


class _KeyLookupFailed(Exception):
    """The database couldn't say whether a named key is still active."""


class _TooManyFailedKeys(Exception):
    """The caller's address sent too many keys that don't work."""

    def __init__(self, wait: int) -> None:
        super().__init__()
        self.wait = wait


class _UnknownUser(Exception):
    """The token is valid, but belongs to no user of this server."""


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


def _can_be_stored(text: str) -> bool:
    """Whether Postgres can store a text: no NUL, no half of a surrogate pair."""
    try:
        return b"\0" not in text.encode()
    except UnicodeEncodeError:
        return False


class AuthMiddleware:
    """Validate the Bearer token and set owner context.

    Accepts named keys (``awareness_...``, looked up in the database), self-signed
    JWTs (via shared secret) and OAuth provider tokens (via JWKS). A named key is
    recognized by its prefix. For a JWT, self-signed is tried first; if it fails and
    an OAuth validator is configured, it's validated against the provider's keys.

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
        max_streams_per_owner: int = 50,
        mount_path: str = "",
        require_verified_email: bool = True,
        ip_headers: list[str] | None = None,
    ) -> None:
        self.app = app
        self._ip_headers = ip_headers
        self.require_verified_email = require_verified_email
        # Health and liveness are public: at the root, and under the secret path when
        # one is set (SecretPathMiddleware runs inside this one and serves them there).
        prefix = mount_path.rstrip("/")
        self._prefix = prefix
        self._public_paths = {"/favicon.ico", HEALTH_PATH, LIVENESS_PATH}
        # /<mount>/health answers without a token, but a token it accepts shows more
        # (the server's _public_health_check). Root /health shows the same either way.
        self._health_paths: set[str] = set()
        if prefix:
            self._public_paths |= {
                f"{prefix}{path}" for path in (HEALTH_PATH, LIVENESS_PATH, RESOURCE_METADATA_PATH)
            }
            self._health_paths.add(f"{prefix}{HEALTH_PATH}")
        self.jwt_secret = jwt_secret
        self.algorithm = algorithm
        self.oauth_validator = oauth_validator
        self.auto_provision = auto_provision
        self.resource_metadata_url = resource_metadata_url
        self._max_concurrent = max_concurrent_per_owner
        self._owner_inflight: OrderedDict[str, int] = OrderedDict()
        # Each connected agent keeps a listening stream open, which does nothing until
        # there's a change, so streams have a limit of their own.
        self._mcp_path = f"{prefix}/mcp"
        self._max_streams = max_streams_per_owner
        self._owner_streams: OrderedDict[str, int] = OrderedDict()
        self._over_limit_logged_at: float | None = None
        self._owner_lock = asyncio.Lock()
        # Key lookups come before the limit above, so they have a limit of their own.
        self._key_lookups = asyncio.Semaphore(_MAX_KEY_LOOKUPS)
        self._key_lookup_failure_logged_at: float | None = None
        self._failed_keys = FailedKeys()
        self._failed_keys_logged_at: float | None = None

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
            if has_bearer and await self._token_valid(token, scope):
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

        # Outside the secret path there is nothing to sign in to: don't check the token.
        if self._prefix and not path.startswith(f"{self._prefix}/"):
            await Response("Not Found", status_code=404)(scope, receive, send)
            return

        if not has_bearer:
            resp = self._unauthorized("Missing or invalid Authorization header")
            await resp(scope, receive, send)
            return

        caller.current.set(None)
        try:
            owner_id, error = await self._authenticate(token, scope)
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

        except _TooManyFailedKeys as exc:
            resp = JSONResponse(
                {"error": "Too many keys that don't work from this address; try again later"},
                status_code=429,
                headers={"Retry-After": str(exc.wait)},
            )
            await resp(scope, receive, send)
            return
        except _KeyLookupFailed:
            resp = JSONResponse(
                {"error": "Can't check the key right now; try again shortly"},
                status_code=503,
                headers={"Retry-After": str(_USER_LOOKUP_RETRY_AFTER)},
            )
            await resp(scope, receive, send)
            return
        except _UserLookupFailed:
            resp = JSONResponse(
                {"error": "Can't look up the user right now; try again shortly"},
                status_code=503,
                headers={"Retry-After": str(_USER_LOOKUP_RETRY_AFTER)},
            )
            await resp(scope, receive, send)
            return
        except _UnknownUser:
            # Not a 401: signing in again wouldn't change it.
            resp = JSONResponse(
                {
                    "error": "You signed in, but this server has no user for you."
                    " Ask its operator to add you."
                },
                status_code=403,
            )
            await resp(scope, receive, send)
            return

        if owner_id is None:
            resp = self._unauthorized(error or "Invalid token")
            await resp(scope, receive, send)
            return

        # Per-owner limits — prevent one client from DOSing others.
        # Counter-based; intrinsically bounded by _MAX_OWNERS via LRU eviction.
        listening = is_listening(scope, self._mcp_path)
        counts = self._owner_streams if listening else self._owner_inflight
        limit = self._max_streams if listening else self._max_concurrent
        async with self._owner_lock:
            count = counts.get(owner_id, 0)
            over_limit = count >= limit
            if not over_limit:
                counts[owner_id] = count + 1
                counts.move_to_end(owner_id)
                if len(counts) > _MAX_OWNERS:
                    counts.popitem(last=False)

        if over_limit:
            self._log_over_limit(owner_id, "listening streams" if listening else "requests", limit)
            problem = "Too many agents connected" if listening else "Too many concurrent requests"
            resp = JSONResponse({"error": problem}, status_code=429, headers={"Retry-After": "1"})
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
                new_count = counts.get(owner_id, 1) - 1
                if new_count <= 0:
                    counts.pop(owner_id, None)
                else:
                    counts[owner_id] = new_count

    def _log_over_limit(self, owner_id: str, what: str, limit: int) -> None:
        now = time.monotonic()
        last = self._over_limit_logged_at
        if last is None or now - last >= _KEYS_UNAVAILABLE_LOG_INTERVAL:
            self._over_limit_logged_at = now
            logger.warning(
                "%r has %d %s open, the most allowed: refusing more. "
                "Others may be refused too; this is logged once a minute.",
                owner_id,
                limit,
                what,
            )

    async def _token_valid(self, token: str, scope: Scope) -> bool:
        """Whether a token is valid, for /<mount>/health, without looking up the user.

        Unlike _authenticate it never looks up the user or the provider's userinfo, so
        it also accepts a token of someone who has no user here (they'd see only
        counts). A named key is looked up, which counts as using it, so a revoked one
        isn't accepted. Those checks are given up after HEALTH_TIMEOUT, so a hung
        database or provider can't hold up /health.
        """
        if token.startswith(KEY_PREFIX):
            try:
                owner_id = await asyncio.wait_for(self._key_owner(token, scope), HEALTH_TIMEOUT)
            except Exception:
                logger.debug("Key sent to /health not checked", exc_info=True)
                return False
            return owner_id is not None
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

    async def _authenticate(self, token: str, scope: Scope) -> tuple[str | None, str | None]:
        """Validate a token: (owner_id, None) if accepted, else (None, error or None).

        Raises _SigningKeysUnavailable when the OAuth provider's keys can't be had,
        _UserLookupFailed when the user can't be looked up, _KeyLookupFailed when a
        named key can't be, _TooManyFailedKeys when the caller's address sent too many
        that don't work, and _UnknownUser when the token is valid but belongs to no
        user here. Sets caller.current when the token says who is calling.
        """
        if token.startswith(KEY_PREFIX):
            owner_id = await self._key_owner(token, scope)
            return (
                owner_id,
                None if owner_id else "Key revoked, expired or unknown, or its agent is disabled",
            )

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

    def _log_key_lookup_failed(self, exc: Exception) -> None:
        """Warn that keys can't be checked, at most once a minute: anyone can cause it."""
        now = time.monotonic()
        last = self._key_lookup_failure_logged_at
        if last is not None and now - last < _KEYS_UNAVAILABLE_LOG_INTERVAL:
            return
        self._key_lookup_failure_logged_at = now
        if isinstance(exc, TimeoutError):
            logger.warning(
                "Named keys can't be checked: no answer within %g s. "
                "The database may be slow or stuck.",
                _KEY_LOOKUP_TIMEOUT,
            )
        else:
            logger.warning("Named keys can't be checked: the lookup failed", exc_info=exc)

    def _check_failed_keys(self, group: str, hashed: str) -> None:
        """Raise _TooManyFailedKeys if this address has to wait before trying this key."""
        wait = self._failed_keys.wait(group, hashed)
        if not wait:
            return
        now = time.monotonic()
        last = self._failed_keys_logged_at
        if last is None or now - last >= _KEYS_UNAVAILABLE_LOG_INTERVAL:
            self._failed_keys_logged_at = now
            logger.warning(
                "Too many named keys that don't work from %s: refusing more for a while. "
                "Others may be refused too; this is logged once a minute.",
                group,
            )
        raise _TooManyFailedKeys(wait)

    async def _key_owner(self, key: str, scope: Scope) -> str | None:
        """The user a named key belongs to, or None if the key isn't active.

        Raises _KeyLookupFailed when the database can't say, and _TooManyFailedKeys
        when the caller's address has to wait.
        """
        group = address_group(resolve_client_ip(scope, ip_headers=self._ip_headers))
        hashed = key_hash(key)
        self._check_failed_keys(group, hashed)
        if not is_well_formed(key):
            self._failed_keys.failed(group, hashed)
            return None
        return await self._look_up_key(group, hashed)

    async def _look_up_key(self, group: str, hashed: str) -> str | None:
        from .server import store

        try:
            async with asyncio.timeout(_KEY_LOOKUP_TIMEOUT):
                await self._key_lookups.acquire()
                try:
                    # Again: others from this address may have failed while this waited.
                    self._check_failed_keys(group, hashed)
                except _TooManyFailedKeys:
                    self._key_lookups.release()
                    raise
                # In a thread, so the database can't block the event loop. The slot is
                # freed when the lookup ends, not when its request gives up: the thread
                # runs on regardless.
                lookup = asyncio.ensure_future(asyncio.to_thread(store.get_key_owner, hashed))
                lookup.add_done_callback(partial(self._key_lookup_ended, group, hashed))
                found: tuple[str, str] | None = await asyncio.shield(lookup)
        except _TooManyFailedKeys:
            raise
        except Exception as exc:
            self._log_key_lookup_failed(exc)
            raise _KeyLookupFailed from exc
        if found is None:
            return None
        owner_id, agent = found
        caller.current.set(caller.Caller(agent, "key"))
        return owner_id

    def _key_lookup_ended(
        self, group: str, hashed: str, lookup: asyncio.Future[tuple[str, str] | None]
    ) -> None:
        """Free the slot and count the result, even if nobody is waiting for it any more."""
        self._key_lookups.release()
        if lookup.cancelled() or lookup.exception() is not None:
            return
        if lookup.result() is None:
            self._failed_keys.failed(group, hashed)
        else:
            self._failed_keys.worked(hashed)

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
        fetched, so the token can't be checked either way, ``_UserLookupFailed``
        if the user couldn't be looked up, and ``_UnknownUser`` if there is none.
        """
        import asyncio

        from jwt import PyJWKClientConnectionError

        validator: OAuthTokenValidator = self.oauth_validator  # type: ignore[assignment]
        try:
            claims = await asyncio.to_thread(validator.validate, token)
        except PyJWKClientConnectionError as exc:
            _log_keys_unavailable(exc)
            raise _SigningKeysUnavailable from exc
        except Exception:
            logger.warning("OAuth token validation failed", exc_info=True)
            return None

        owner_id = claims["owner_id"]
        # In a thread, so the database and the provider can't block the event loop.
        try:
            resolved_id = await asyncio.to_thread(self.resolve_user, claims, token)
        except Exception as exc:
            logger.warning("User resolution failed for owner_id=%r", owner_id, exc_info=True)
            raise _UserLookupFailed from exc

        if resolved_id is None:
            logger.warning("Sign-in refused: no user for owner_id=%r", owner_id)
            raise _UnknownUser
        if (client := claims.get("client_id")) and _can_be_stored(client):
            caller.current.set(caller.Caller(client[:_MAX_CLIENT_ID], "oauth-client"))
        return resolved_id

    def resolve_user(self, claims: dict[str, str], token: str) -> str | None:
        """Find the user a valid OAuth token belongs to, linking or creating it as needed.

        1. The user this sign-in (issuer + subject) is linked to
        2. A user with the same email, if the provider says it's verified: link it
        3. A user whose id is the token's owner_id: link it
        4. If auto_provision is on, a new user

        A user linked to another sign-in is never returned. Returns None if there's no
        user. Raises if the database, or a provider reply this depends on, can't be had.
        """
        from .server import store

        owner_id = claims["owner_id"]
        subject = claims.get("oauth_subject")
        issuer = claims.get("oauth_issuer")

        if owner_id == _SYSTEM_OWNER or not _can_be_stored(owner_id + (subject or "")):
            return None

        def linked_user() -> dict[str, Any] | None:
            return store.get_user_by_oauth(issuer, subject) if issuer and subject else None

        if user := linked_user():
            if not (user["email"] and user["display_name"]):
                try:
                    email, name = self._profile(claims, token)
                    store.update_user_profile(str(user["id"]), email, name)
                except Exception:  # the sign-in doesn't depend on it
                    logger.warning("Couldn't update the profile of %r", user["id"], exc_info=True)
            return str(user["id"])

        email, name = self._profile(claims, token)

        if email and subject and issuer:
            linked = store.link_oauth_identity(subject, issuer, email)
            # Another request may have linked it since the lookup above.
            if linked or (user := linked_user()):
                return linked or str(user["id"])  # type: ignore[index]

        # An id that is an email, from a claim other than the subject, has to be verified too.
        if (
            "@" in owner_id
            and owner_id != subject
            and self.require_verified_email
            and owner_id.lower() != (email or "").lower()
        ):
            return None

        if not (subject and issuer):
            # Nothing to link: only the id says whose token it is.
            if self.auto_provision:
                store.create_user_if_not_exists(owner_id, email, name)
            user = store.get_user(owner_id)
            return owner_id if user and user["oauth_subject"] is None else None

        if store.link_oauth_identity_by_id(subject, issuer, owner_id):
            return owner_id

        if self.auto_provision:
            # The second try is for an email that another user already has.
            for new_email in (email, None):
                store.create_user_if_not_exists(owner_id, new_email, name, subject, issuer)
                if user := linked_user():
                    return str(user["id"])
        user = linked_user()
        return str(user["id"]) if user else None

    def _profile(self, claims: dict[str, str], token: str) -> tuple[str | None, str | None]:
        """The email and name to use for a token; the email only if it can be trusted.

        Asks the provider's userinfo endpoint for what the token doesn't say: WorkOS
        AuthKit's access tokens, for example, have no email or name. Raises
        UserinfoUnavailable if it can't be reached.
        """
        email, name = claims.get("email"), claims.get("name")
        verified = claims.get("email_verified")
        if email is None or (verified is None and self.require_verified_email):
            userinfo = self.oauth_validator.fetch_userinfo(token)  # type: ignore[union-attr]
            if email is None or email.lower() == userinfo.get("email", "").lower():
                email = userinfo.get("email", email)
                verified = userinfo.get("email_verified")
            name = name or userinfo.get("name") or userinfo.get("preferred_username")
        if email and self.require_verified_email and verified != "true":
            logger.info(
                "Not using the email of owner_id=%r: the provider doesn't say it's verified"
                " (AWARENESS_OAUTH_REQUIRE_VERIFIED_EMAIL)",
                claims["owner_id"],
            )
            email = None
        return (
            email if email and _can_be_stored(email) else None,
            name if name and _can_be_stored(name) else None,
        )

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
