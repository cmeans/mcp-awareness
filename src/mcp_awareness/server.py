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

"""MCP server — resources + tools for the awareness service.

Transport is selected via the AWARENESS_TRANSPORT environment variable:
  - "stdio" (default): stdin/stdout, for direct MCP client integration
  - "streamable-http": HTTP server on AWARENESS_HOST:AWARENESS_PORT/mcp

All mutable state (store, mcp, _embedding_provider, env-derived constants)
lives here so that test monkeypatching via ``server_mod.X = …`` works
through a single module.
"""

from __future__ import annotations

import concurrent.futures
import logging
import os
import pathlib
import re
import threading
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from mcp import MCPError
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import UnexpectedResourceError, UnexpectedToolError
from mcp.types import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    CallToolResult,
    GetPromptResult,
    Icon,
    InputRequiredResult,
)
from mcp.types import Tool as MCPTool

from . import __version__, caller
from .caller import SERVER, acting_as
from .embeddings import (
    EmbeddingProvider,
    compose_embedding_text,
    create_provider,
    has_usable_length,
    should_embed,
    text_hash,
)
from .health import HEALTH_TIMEOUT, Probe, check_components
from .helpers import (  # noqa: F401 — re-exports for backward compat
    DEFAULT_QUERY_LIMIT,
    VALID_ALERT_LEVELS,
    VALID_ALERT_TYPES,
    VALID_URGENCY,
    _error_response,
    _log_timing,
    _parse_entry_type,
    _timed,
    _validate_pagination,
    parse_min_similarity,
    unknown_arguments,
)
from .owners import HEALTH_SOURCE, default_owner, describe
from .postgres_store import PostgresStore
from .schema import Entry, now_utc, to_iso
from .store import Store

if TYPE_CHECKING:
    from .in_progress import CallsInProgress

logger = logging.getLogger(__name__)

_start_time = time.monotonic()

# ---------------------------------------------------------------------------
# Environment configuration
# ---------------------------------------------------------------------------

TRANSPORT: Literal["stdio", "streamable-http"] = os.environ.get(  # type: ignore[assignment]
    "AWARENESS_TRANSPORT", "stdio"
)
HOST = os.environ.get("AWARENESS_HOST", "0.0.0.0")
PORT = int(os.environ.get("AWARENESS_PORT", "8420"))
MOUNT_PATH = os.environ.get("AWARENESS_MOUNT_PATH", "")
DATABASE_URL = os.environ.get("AWARENESS_DATABASE_URL", "")

# Auth — opt-in via AWARENESS_AUTH_REQUIRED=true
AUTH_REQUIRED = os.environ.get("AWARENESS_AUTH_REQUIRED", "false").lower() == "true"
JWT_SECRET = os.environ.get("AWARENESS_JWT_SECRET", "")
JWT_ALGORITHM = os.environ.get("AWARENESS_JWT_ALGORITHM", "HS256")

# OAuth — external provider (WorkOS, Auth0, Cloudflare Access, Keycloak, etc.)
OAUTH_ISSUER = os.environ.get("AWARENESS_OAUTH_ISSUER", "")
OAUTH_AUDIENCE = os.environ.get("AWARENESS_OAUTH_AUDIENCE", "")
OAUTH_JWKS_URI = os.environ.get("AWARENESS_OAUTH_JWKS_URI", "")
OAUTH_USER_CLAIM = os.environ.get("AWARENESS_OAUTH_USER_CLAIM", "sub")
OAUTH_AUTO_PROVISION = os.environ.get("AWARENESS_OAUTH_AUTO_PROVISION", "false").lower() == "true"
OAUTH_REQUIRE_VERIFIED_EMAIL = (
    os.environ.get("AWARENESS_OAUTH_REQUIRE_VERIFIED_EMAIL", "true").lower() != "false"
)
PUBLIC_URL = os.environ.get("AWARENESS_PUBLIC_URL", "")

# OAuth proxy workaround — feature-gated
# See docs/superpowers/specs/2026-04-02-oauth-proxy-workaround-design.md
OAUTH_PROXY = os.environ.get("AWARENESS_OAUTH_PROXY", "false").lower() == "true"
OAUTH_PROXY_BAN_DURATION = int(os.environ.get("AWARENESS_OAUTH_PROXY_BAN_DURATION", "3600"))
MAX_CONCURRENT_PER_OWNER = int(os.environ.get("AWARENESS_MAX_CONCURRENT_PER_OWNER", "10"))
MAX_STREAMS_PER_OWNER = int(os.environ.get("AWARENESS_MAX_STREAMS_PER_OWNER", "50"))
OAUTH_PROXY_RATE_AUTHORIZE = int(os.environ.get("AWARENESS_OAUTH_PROXY_RATE_AUTHORIZE", "60"))
OAUTH_PROXY_RATE_TOKEN = int(os.environ.get("AWARENESS_OAUTH_PROXY_RATE_TOKEN", "60"))
OAUTH_PROXY_RATE_REGISTER = int(os.environ.get("AWARENESS_OAUTH_PROXY_RATE_REGISTER", "30"))
OAUTH_PROXY_RATE_WINDOW = int(os.environ.get("AWARENESS_OAUTH_PROXY_RATE_WINDOW", "60"))
OAUTH_PROXY_IP_HEADERS = [
    h.strip()
    for h in os.environ.get("AWARENESS_OAUTH_PROXY_IP_HEADERS", "CF-Connecting-IP,X-Real-IP").split(
        ","
    )
    if h.strip()
]

# Approval requests: being built, so off unless turned on
APPROVALS = os.environ.get("AWARENESS_APPROVALS", "false").lower() == "true"

# The site, for people's agents and keys, and for approving: off unless its address is set
SITE_URL = os.environ.get("AWARENESS_SITE_URL", "")
SITE_CLIENT_ID = os.environ.get("AWARENESS_SITE_CLIENT_ID", "")
SITE_CLIENT_SECRET = os.environ.get("AWARENESS_SITE_CLIENT_SECRET", "")
SITE_CODES_KEY = os.environ.get("AWARENESS_SITE_CODES_KEY", "")
REST_ENABLED = os.environ.get("AWARENESS_REST_ENABLED", "false").lower() == "true"

# Embedding provider — optional, configured via env vars
EMBEDDING_PROVIDER = os.environ.get("AWARENESS_EMBEDDING_PROVIDER", "")
EMBEDDING_MODEL = os.environ.get("AWARENESS_EMBEDDING_MODEL", "granite-embedding:278m")
OLLAMA_URL = os.environ.get("AWARENESS_OLLAMA_URL", "http://ollama:11434")
EMBEDDING_DIMENSIONS = int(os.environ.get("AWARENESS_EMBEDDING_DIMENSIONS", "768"))
# Cutoff for searches that don't pass min_similarity, per embedding model
SEARCH_MIN_SIMILARITY = parse_min_similarity(os.environ.get("AWARENESS_SEARCH_MIN_SIMILARITY", ""))

# Stateless HTTP — no MCP session tracking, fresh transport per request.
# Eliminates session drop/409 issues. Recommended for production since
# awareness tools are all request/response (no server-initiated push).
STATELESS_HTTP = os.environ.get("AWARENESS_STATELESS_HTTP", "").lower() in ("1", "true")

# Session persistence — opt-in via AWARENESS_SESSION_DATABASE_URL.
# Ignored when AWARENESS_STATELESS_HTTP is enabled (no sessions to persist).
SESSION_DATABASE_URL = os.environ.get("AWARENESS_SESSION_DATABASE_URL", "")
SESSION_TTL = int(os.environ.get("AWARENESS_SESSION_TTL", "1800"))
SESSION_POOL_MIN = int(os.environ.get("AWARENESS_SESSION_POOL_MIN", "1"))
SESSION_POOL_MAX = int(os.environ.get("AWARENESS_SESSION_POOL_MAX", "5"))
MAX_SESSIONS_PER_OWNER = int(os.environ.get("AWARENESS_MAX_SESSIONS_PER_OWNER", "10"))
SESSION_NODE_NAME = os.environ.get("AWARENESS_SESSION_NODE_NAME", "")

# ---------------------------------------------------------------------------
# Owner context
# ---------------------------------------------------------------------------

import contextvars  # noqa: E402

_owner_ctx: contextvars.ContextVar[str] = contextvars.ContextVar("owner_id")

DEFAULT_OWNER = default_owner()


def _owner_id() -> str:
    """Get current owner_id from request context or default."""
    try:
        return _owner_ctx.get()
    except LookupError:
        return DEFAULT_OWNER


# ---------------------------------------------------------------------------
# Store (lazy-initialised)
# ---------------------------------------------------------------------------


def _create_store() -> Store:
    """Create the PostgreSQL storage backend.

    Returns a PostgresStore if DATABASE_URL is set, otherwise raises.
    Called lazily at first use (not at import time) to avoid side effects
    during testing and to allow monkeypatching before initialization.
    """
    url = os.environ.get("AWARENESS_DATABASE_URL", "")
    if not url:
        raise ValueError(
            "AWARENESS_DATABASE_URL is required. "
            "Example: postgresql://user:pass@localhost:5432/awareness"
        )
    return PostgresStore(url, embedding_dimensions=EMBEDDING_DIMENSIONS)


class _LazyStore:
    """Descriptor that initializes the store on first attribute access.

    Avoids import-time side effects (DB connections, env var requirements).
    Tests can monkeypatch server_mod.store before any access occurs.
    """

    _instance: Store | None = None
    _lock: threading.Lock = threading.Lock()

    def __getattr__(self, name: str) -> Any:
        # Double-checked locking: safe in CPython — GIL ensures atomic
        # reference assignment, so the outer check never sees a
        # partially-constructed object.
        if _LazyStore._instance is None:
            with _LazyStore._lock:
                if _LazyStore._instance is None:
                    _LazyStore._instance = _create_store()
        return getattr(_LazyStore._instance, name)


store: Any = _LazyStore()

# OAuth proxy middleware instance (set during _run() if enabled)
_oauth_proxy: Any = None
_calls_in_progress: CallsInProgress | None = None  # set when serving over HTTP

# ---------------------------------------------------------------------------
# Embedding helpers
# ---------------------------------------------------------------------------

_embedding_provider: EmbeddingProvider | None = None


def _get_embedding_provider() -> EmbeddingProvider:
    """Lazy-init the embedding provider from env vars."""
    global _embedding_provider
    if _embedding_provider is None:
        _embedding_provider = create_provider(
            provider=EMBEDDING_PROVIDER,
            model=EMBEDDING_MODEL,
            ollama_url=OLLAMA_URL,
            dimensions=EMBEDDING_DIMENSIONS,
        )
    return _embedding_provider


# Thread pool for background embedding generation — max 2 workers to avoid
# overwhelming Ollama while keeping writes non-blocking.
_embedding_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="embed")


# Index upkeep. Writes are embedded in the background, so an entry can be left
# without an embedding, or with an outdated one, by an outage or a restart. A
# background check finds and fixes such entries. A write or search whose embedding
# works starts it: the first one after a start, the first one a minute or more after
# an outage began, and otherwise at most one an hour. Each process keeps
# its own schedule, so two servers can do the same work; the result is the same.
_CATCH_UP_INTERVAL = 3600.0
_CATCH_UP_RETRY = 60.0
_CATCH_UP_PAGE = 500
_index_lock = threading.Lock()
_next_catch_up: dict[str, float] = {}  # owner -> time.monotonic() of the next check
_catch_up_running = False
_embedding_down = False
# Until this time.monotonic(), searches don't wait for the provider. Set by tools.py
# when a search finds it unavailable, and cleared by any embedding that works.
_query_retry_at = 0.0


class _ProviderBroken(Exception):
    """The embedding provider fails for any text, not only for one entry's."""


_SAVING_FAILS = "saving embeddings fails"
# How _failure_reason names that in the health state.
_SAVE_REFUSED = "the database won't save embeddings"


# Server health (#484). The server reports failures of what it depends on into
# Awareness, so the briefing shows them: an alert under HEALTH_SOURCE, one per
# component, raised when the component starts failing and resolved when it works
# again, plus a status entry with each component's state and the last index check.
# They go to DEFAULT_OWNER, the owner of stdio and unauthenticated connections,
# which an operator sets with AWARENESS_DEFAULT_OWNER.
#
# Only a change of state is written, so an outage gives one alert however many
# requests fail during it. The state is per process: two servers can each report
# the same outage, but an alert is keyed by its alert_id, so they update one alert.
# The writes run on their own thread, never on a request's, and don't embed what
# they write (the index check embeds it later), so a failing provider can't make
# them fail and report again. They're queued while _health_lock is held, and the
# pool has one worker, so they're written in the order the changes happened.
_HEALTH_TAGS = ["awareness-server", "health"]
_LOG_HINT = (
    "The server log has the details, in WARNING lines containing 'it will be retried' "
    "or 'searching by words only'."
)
_HEALTH_ALERTS = {
    "embeddings": (
        "embedding-provider",
        "Embeddings with {model} are failing ({error}). New and changed entries are saved, "
        "but searches match them by words only until it works again. " + _LOG_HINT,
    ),
    "index_check": (
        "search-index-check",
        "The search index check is failing ({error}). Entries saved without an embedding "
        "stay that way until it works again. " + _LOG_HINT,
    ),
}
# A status written for an index check, rather than a change of state, waits this long.
_HEALTH_STATUS_INTERVAL = 300.0
# After a write fails, that component isn't written again for this long.
_HEALTH_RETRY = 60.0
_health_lock = threading.Lock()
_health: dict[str, dict[str, str]] = {}  # component -> state, since, error, model
_health_checked: dict[str, str] = {}  # "last_index_check" -> ISO time
_health_status_due = 0.0  # time.monotonic() after which a check writes the status
_index_failing: set[str] = set()  # owners whose last index check failed
# component -> time.monotonic() after which a write that failed is tried again.
# The writer takes only this lock, never _health_lock.
_health_retry_lock = threading.Lock()
_health_unwritten: dict[str, float] = {}
# The status this process found when it first wrote one; only the writer uses it.
_health_seed: dict[str, Any] | None = None
# component -> time.monotonic() after which a failure raises its alert again.
_health_reassert_at: dict[str, float] = {}
_health_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="health")


def _drop_queued_health_writes() -> None:
    """At exit, drop writes still waiting: with the database down, each could wait."""
    _health_pool.shutdown(wait=False, cancel_futures=True)


# Registered after concurrent.futures' own exit hook, so it runs first (see
# _drop_queued_tool_calls).
threading._register_atexit(_drop_queued_health_writes)  # type: ignore[attr-defined]


def _failure_reason(exc: BaseException) -> str:
    """Say what failed without the exception's text, which can name hosts or users."""
    if isinstance(exc, _ProviderBroken):
        if str(exc).startswith(_SAVING_FAILS):
            return f"{_SAVE_REFUSED}: {type(exc.__cause__).__name__}"
        if exc.__cause__ is None:
            return "the provider is unavailable"
        exc = exc.__cause__
    return type(exc).__name__


def _health_snapshot() -> dict[str, Any]:
    """The status entry's data. Call with _health_lock held."""
    metrics: dict[str, Any] = {c: s["state"] for c, s in _health.items()}
    metrics.update(_health_checked)
    # No ttl_sec: the server reports only when something happens, so an idle server
    # mustn't show as stale.
    return {"metrics": metrics, "inventory": {c: dict(s) for c, s in _health.items()}}


def _health_submit(components: tuple[str, ...], news: bool) -> None:
    """Queue a write of `components`' alerts and the status, if one is due.

    Call with _health_lock held, so that writes queue in the order of the changes.
    `news` is whether something changed. A component whose last write failed is
    written again only after _HEALTH_RETRY, whether or not anything changed.
    """
    now = time.monotonic()
    with _health_retry_lock:
        retry = [c for c in components if c in _health_unwritten]
        if any(now < _health_unwritten[c] for c in retry):
            return
        for c in retry:
            del _health_unwritten[c]
    if not news and not retry:
        return
    try:
        _health_pool.submit(_write_health, components, _health_snapshot())
    except RuntimeError:  # shutting down
        logger.debug("The server's health wasn't recorded", exc_info=True)


def _health_failed(component: str, exc: BaseException, owner_id: str = "") -> None:
    """Note that a component fails. Writes if it worked, or wasn't known, before.

    While it keeps failing, its alert is raised again at most every
    _HEALTH_STATUS_INTERVAL: another process that finds it working resolves it.
    """
    with _health_lock:
        if component == "index_check":
            _index_failing.add(owner_id)
        now = time.monotonic()
        current = _health.get(component, {})
        news = current.get("state") != "failing"
        reason = _failure_reason(exc)
        # Failing for another reason (the provider came back but saving fails): the
        # state says so, keeping when the outage began. A new dict, so a check that
        # read the old one (_embeddings_available) can tell it changed.
        changed = not news and current.get("error") != reason
        again = not news and now >= _health_reassert_at.get(component, 0.0)
        if news:
            state = {"state": "failing", "since": to_iso(now_utc()), "error": reason}
            if component == "embeddings":
                state["model"] = _get_embedding_provider().model_name
            _health[component] = state
        elif changed:
            _health[component] = {**current, "error": reason}
        if news or again:
            _health_reassert_at[component] = now + _HEALTH_STATUS_INTERVAL
        _health_submit((component,), news or again or changed)


def _health_ok(
    component: str,
    checked: bool = False,
    owner_id: str = "",
    expected: dict[str, str] | None = None,
) -> bool:
    """Note that a component works. Cheap unless that's news; never blocks.

    `checked` records an owner's index check, and writes the status if it's due. The
    check's alert ends only once no owner's check is failing.

    With `expected`, only if the component's state is still that one (compare-and-set):
    returns False, changing nothing, if a failure was recorded since it was read.
    """
    global _health_status_due
    with _health_lock:
        if expected is not None and _health.get(component) is not expected:
            return False
        if checked:
            _index_failing.discard(owner_id)
            _health_checked["last_index_check"] = to_iso(now_utc())
        news = _health.get(component, {}).get("state") != "ok" and not (
            component == "index_check" and _index_failing
        )
        due = checked and time.monotonic() >= _health_status_due
        # Every write is a new status entry for the index check to embed, so writing
        # on every embed that works would keep the check going forever.
        if not news and not due and component not in _health_unwritten:
            return True
        if news:
            _health[component] = {"state": "ok", "since": to_iso(now_utc())}
        if news or due:
            _health_status_due = time.monotonic() + _HEALTH_STATUS_INTERVAL
        # A status that's only due leaves the alerts alone.
        retrying = component in _health_unwritten
        _health_submit((component,) if news or retrying else (), news or due)
    return True


def _health_startup() -> None:
    """With embeddings turned off, nothing will end an earlier outage's alerts: end them."""
    if _get_embedding_provider().model_name:
        return
    with _health_lock:
        for component in _HEALTH_ALERTS:
            _health[component] = {"state": "disabled", "since": to_iso(now_utc())}
        _health_submit(tuple(_HEALTH_ALERTS), True)


def _seeded(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Add what an earlier process last reported about components this one hasn't seen."""
    global _health_seed
    if _health_seed is None:
        earlier = store.get_latest_status(DEFAULT_OWNER, HEALTH_SOURCE)
        _health_seed = earlier.data if earlier else {}
    for key in ("metrics", "inventory"):
        old = _health_seed.get(key)
        if isinstance(old, dict):
            snapshot[key] = {**old, **snapshot[key]}
    return snapshot


@acting_as(SERVER)
def _write_health(components: tuple[str, ...], snapshot: dict[str, Any]) -> None:
    """Raise or resolve components' alerts, then write the status. Runs in _health_pool.

    Never takes _health_lock: tests run it inline, while that lock is held. Its own
    failures are logged and go no further. The components are written again at
    their next event, a failure or a success, once _HEALTH_RETRY has passed.
    """
    try:
        active: list[Entry] | None = None
        for component in components:
            state = snapshot["inventory"][component]
            alert_id, message = _HEALTH_ALERTS[component]
            if state["state"] == "failing":
                data = {
                    "alert_id": alert_id,
                    "level": "warning",
                    "alert_type": "structural",
                    "message": message.format(error=state["error"], model=state.get("model")),
                    "resolved": False,
                    "details": {"component": component, **state},
                }
                store.upsert_alert(DEFAULT_OWNER, HEALTH_SOURCE, _HEALTH_TAGS, alert_id, data)
                continue
            # Also ends an alert left open by an earlier process.
            if active is None:
                active = store.get_active_alerts(DEFAULT_OWNER, source=HEALTH_SOURCE)
            if any(a.data.get("alert_id") == alert_id for a in active):
                store.upsert_alert(
                    DEFAULT_OWNER,
                    HEALTH_SOURCE,
                    _HEALTH_TAGS,
                    alert_id,
                    {"resolved": True, "details": {"component": component, **state}},
                )
        store.upsert_status(DEFAULT_OWNER, HEALTH_SOURCE, _HEALTH_TAGS, _seeded(snapshot))
    except Exception:
        logger.warning("The server's own health couldn't be recorded", exc_info=True)
        retry_at = time.monotonic() + _HEALTH_RETRY
        with _health_retry_lock:
            for component in components:
                _health_unwritten[component] = retry_at


def _embedding_outage(
    owner_id: str, what: str, exc: Exception, component: str | None = "embeddings"
) -> None:
    """Log the start of an outage, once, and have the owner's entries checked soon.

    `component` is the one whose alert this raises, if any.
    """
    global _embedding_down
    with _index_lock:
        level = logging.DEBUG if _embedding_down else logging.WARNING
        _embedding_down = True
        soon = time.monotonic() + _CATCH_UP_RETRY
        _next_catch_up[owner_id] = min(_next_catch_up.get(owner_id, soon), soon)
    traceback = None if isinstance(exc, _ProviderBroken) else exc  # the message says it all
    logger.log(level, "%s; it will be retried (%s)", what, exc, exc_info=traceback)
    if component is not None:
        _health_failed(component, exc, owner_id)


def _embedding_recovered(expected: dict[str, str] | None = None) -> bool:
    """Note that embeddings work again. With `expected`, only if the health state is
    still that one (see _health_ok); returns whether the recovery was recorded."""
    global _embedding_down, _query_retry_at
    if expected is not None and not _health_ok("embeddings", expected=expected):
        return False
    with _index_lock:
        was_down, _embedding_down = _embedding_down, False
        _query_retry_at = 0.0
    if was_down:
        logger.info("Embeddings are working again")
    if expected is None:
        _health_ok("embeddings")
    return True


def _embedding_worked(owner_id: str) -> None:
    """Note that the provider works, and start the index check if it's due. Never blocks.

    One check runs at a time. Its thread is a daemon, so it can't delay a shutdown.
    """
    global _catch_up_running
    _embedding_recovered()
    now = time.monotonic()
    with _index_lock:
        start = not _catch_up_running and now >= _next_catch_up.get(owner_id, now)
        if start:
            _catch_up_running = True
            _next_catch_up[owner_id] = now + _CATCH_UP_INTERVAL
    if not start:
        return
    try:
        threading.Thread(
            target=_run_catch_up, args=(owner_id,), name="awareness-index", daemon=True
        ).start()
    except RuntimeError as exc:
        with _index_lock:
            _catch_up_running = False
        logger.warning("The search index check couldn't start (%s)", exc)


def _timed_out(exc: BaseException) -> bool:
    reason = getattr(exc, "reason", None)  # urllib wraps a connect timeout in URLError
    return isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError)


def _embed_text(provider: EmbeddingProvider, text: str) -> list[float]:
    vector = provider.embed([text])[0]
    if len(vector) != provider.dimensions:
        raise ValueError(
            f"{provider.model_name} returned {len(vector)} values, but "
            f"AWARENESS_EMBEDDING_DIMENSIONS is {provider.dimensions}"
        )
    if not has_usable_length(vector):
        raise ValueError(f"{provider.model_name} returned an unusable embedding")
    return vector


def _embed_entry(owner_id: str, entry: Entry) -> None:
    """Embed an entry as read from the store. Raises if that fails.

    The entry can change while its older text is being embedded, so it's read again
    after saving, and embedded again if its text is different. One that is deleted or
    replaced meanwhile needs nothing more.

    Raises _ProviderBroken if the provider can't embed a plain word either, so that
    one entry it can't handle isn't mistaken for an outage, or if saving fails.
    """
    provider = _get_embedding_provider()
    current: Entry | None = entry
    saved_hash = ""
    for _ in range(5):  # an entry that keeps changing is left to its latest write
        if current is None:
            return
        text = compose_embedding_text(current)
        h = text_hash(text)
        if h == saved_hash:
            return
        try:
            vector = _embed_text(provider, text)
        except Exception as exc:
            cause = f"{type(exc).__name__}: {exc}"
            if _timed_out(exc):  # a probe could wait as long again
                raise _ProviderBroken(cause) from exc
            try:
                _embed_text(provider, "test")
            except Exception:
                raise _ProviderBroken(cause) from exc
            raise
        try:
            store.upsert_embedding(
                owner_id, entry.id, provider.model_name, provider.dimensions, h, vector
            )
        except Exception as exc:
            try:
                gone = store.get_entry_by_id(owner_id, entry.id) is None
            except Exception:
                gone = False  # the database itself is failing
            if gone:
                return
            # Saving doesn't depend on the entry, so every other one would fail too.
            raise _ProviderBroken(f"{_SAVING_FAILS}: {type(exc).__name__}: {exc}") from exc
        _embedding_recovered()
        saved_hash = h
        current = store.get_entry_by_id(owner_id, entry.id)


def _embed_entries(owner_id: str, entries: list[Entry]) -> set[str]:
    """Embed entries one at a time, so that searches don't wait behind a batch.

    Returns the IDs that failed. Raises _ProviderBroken as soon as the provider does.
    """
    failed: set[str] = set()
    for entry in entries:
        try:
            _embed_entry(owner_id, entry)
        except _ProviderBroken:
            raise
        except Exception as exc:
            failed.add(entry.id)
            logger.warning("Entry %s can't be embedded: %s", entry.id, exc)
    return failed


def _do_embed(owner_id: str, entry_id: str) -> None:
    """Embed one entry as it is now in the store. Runs in the thread pool."""
    try:
        provider = _get_embedding_provider()
        if not provider.model_name:  # embeddings are turned off
            return
        if not provider.is_available():
            raise _ProviderBroken(f"{provider.model_name} is unavailable")
        entry = store.get_entry_by_id(owner_id, entry_id)
        if entry is None or _embed_entries(owner_id, [entry]):
            return
        _embedding_worked(owner_id)
    except Exception as exc:
        what = f"Entry {entry_id} was saved without an up-to-date embedding"
        # Only the provider failing is an embeddings outage. Another error, such as the
        # database's, is logged, and the index check reports it if it lasts.
        component = "embeddings" if isinstance(exc, _ProviderBroken) else None
        _embedding_outage(owner_id, what, exc, component)


def _generate_embedding(entry: Entry) -> None:
    """Submit embedding generation to background thread pool. Never blocks."""
    if not should_embed(entry):
        return
    _embedding_pool.submit(_do_embed, _owner_id(), entry.id)


def _catch_up(owner_id: str) -> None:
    """Embed every entry of an owner whose embedding is missing or outdated."""
    model = _get_embedding_provider().model_name
    handled: set[str] = set()  # each entry gets one try per check, so this always ends
    failed: set[str] = set()
    for find in (store.get_entries_without_embeddings, store.get_stale_embeddings):
        while True:
            found = find(owner_id, model, limit=_CATCH_UP_PAGE + len(failed))
            todo = [e for e in found if e.id not in handled]
            if not todo:
                break
            logger.info("Repairing the search index: %d or more entries to embed", len(todo))
            handled |= {e.id for e in todo}
            failed |= _embed_entries(owner_id, todo)
    if handled:
        logger.info(
            "Repaired the search index: %d entries embedded, %d failed",
            len(handled) - len(failed),
            len(failed),
        )
    _health_ok("index_check", checked=True, owner_id=owner_id)


def _run_catch_up(owner_id: str) -> None:
    global _catch_up_running
    try:
        _catch_up(owner_id)
    except Exception as exc:
        # A provider that fails is the embeddings' alert; anything else is the check's.
        component = "embeddings" if isinstance(exc, _ProviderBroken) else "index_check"
        _embedding_outage(owner_id, "Repairing the search index stopped", exc, component)
    finally:
        with _index_lock:
            _catch_up_running = False


def _log_reads(entries: list[Any], tool_name: str) -> None:
    """Log that entries were read. Fire-and-forget — never blocks the response."""
    try:
        ids = [e.id for e in entries if hasattr(e, "id")]
        if ids:
            store.log_read(_owner_id(), ids, tool_used=tool_name)
    except Exception:
        logger.debug("Read logging failed for %s", tool_name, exc_info=True)


# One worker keeps tool-call rows in order and off the request path.
_tool_call_pool = concurrent.futures.ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="tool-calls"
)
# Rows waiting to be written. Past the limit (a database outage, say) new rows
# are dropped, so the queue can't grow without bound or hold up shutdown.
_TOOL_CALL_QUEUE_LIMIT = 1000
_tool_calls_queued = 0
_tool_calls_lock = threading.Lock()


def _drop_queued_tool_calls() -> None:
    """At exit, drop rows still waiting instead of writing them one by one."""
    _tool_call_pool.shutdown(wait=False, cancel_futures=True)


# concurrent.futures joins its pools' workers, draining their queues, from a
# threading atexit hook, which runs before ``atexit``. Those hooks run in reverse
# order of registration, so this one, registered later, runs before that drain.
threading._register_atexit(_drop_queued_tool_calls)  # type: ignore[attr-defined]


def _queue_tool_call(
    owner_id: str, tool: str, mode: str | None, name: str | None, size: int | None = None
) -> None:
    """Queue one tool-call row for the pool, or drop it if the queue is full."""
    global _tool_calls_queued
    with _tool_calls_lock:
        if _tool_calls_queued >= _TOOL_CALL_QUEUE_LIMIT:
            logger.debug("Tool-call queue full; not recording a call to %s", tool)
            return
        _tool_calls_queued += 1
    try:
        _tool_call_pool.submit(_write_tool_call, owner_id, tool, mode, name, size)
    except Exception:
        _tool_call_written()
        raise


def _tool_call_written() -> None:
    global _tool_calls_queued
    with _tool_calls_lock:
        _tool_calls_queued -= 1


def _write_tool_call(
    owner_id: str, tool: str, mode: str | None, name: str | None, size: int | None
) -> None:
    """Save one tool-call row. Runs in the tool-call pool; never raises."""
    try:
        store.log_tool_call(owner_id, tool, mode, name, size)
    except Exception:
        logger.debug("Tool-call logging failed for %s", tool, exc_info=True)
    finally:
        _tool_call_written()


def _with_cause(message: str, exc: BaseException) -> str:
    """``message: <the original error>``, the text mcp 1.x gave clients for a failure."""
    cause = exc.__cause__
    return message if cause is None else f"{message}: {cause}"


class _AwarenessMCP(MCPServer):
    """MCPServer that counts every tool call (#473) and keeps errors' detail.

    Each call to a registered tool queues one ``tool_calls`` row on a background
    thread: the tool, the owner, the caller's name if it's known, the size of the
    reply unless the call failed and, for tools with a ``mode`` parameter, ``list``
    or ``full``. Queuing it never fails or delays the call.

    For an unexpected exception in a tool, resource or prompt, mcp 2 tells the
    client only which one failed. Clients get the exception's message too, as
    they did with mcp 1.x. Tool and resource errors stay of the same type, so
    the SDK still logs them with their traceback; prompt errors become
    ``MCPError`` (see ``get_prompt``) and are logged here.

    The SDK drops arguments a tool doesn't have, so a misspelled filter would go
    unnoticed (#639). Here they're refused, and the tools' schemas say so.
    """

    tools_running = 0  # for in_progress.py: a tool can outlast its request

    async def list_tools(self) -> list[MCPTool]:
        tools = await super().list_tools()
        for tool in tools:
            tool.input_schema = {**tool.input_schema, "additionalProperties": False}
        return tools

    def _refuse_unknown_arguments(self, name: str, arguments: dict[str, Any]) -> None:
        tool = self._tool_manager.get_tool(name)
        if tool is None:  # MCPServer reports the unknown tool
            return
        known = set(tool.parameters.get("properties", {}))
        if problem := unknown_arguments(arguments, known):
            # The names only: a value can be private.
            logger.warning("%s refused arguments it doesn't have: %r", name, problem.names)
            _error_response(
                "invalid_parameter", problem.message, retryable=False, valid=sorted(known)
            )

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[Any, Any] | None = None
    ) -> CallToolResult | InputRequiredResult:
        result = None
        self.tools_running += 1
        try:
            self._refuse_unknown_arguments(name, arguments)
            result = await super().call_tool(name, arguments, context)
            return result
        except UnexpectedToolError as exc:
            raise UnexpectedToolError(_with_cause(str(exc), exc)) from exc.__cause__
        finally:  # also if the client canceled the call
            self.tools_running -= 1
            self._record_tool_call(name, arguments, result)

    async def read_resource(
        self, uri: Any, context: Context[Any, Any] | None = None
    ) -> Iterable[ReadResourceContents] | InputRequiredResult:
        try:
            return await super().read_resource(uri, context)
        except UnexpectedResourceError as exc:
            raise UnexpectedResourceError(_with_cause(str(exc), exc)) from exc.__cause__

    async def get_prompt(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        context: Context[Any, Any] | None = None,
    ) -> GetPromptResult | InputRequiredResult:
        try:
            return await super().get_prompt(name, arguments, context)
        except ValueError as exc:
            # Raised as MCPError, the only error mcp 2 passes to clients of both
            # protocol versions: a plain one reaches 2026-07-28 clients as just
            # "Internal server error".
            inner = exc.__cause__
            if inner is None:
                raise
            if inner.__cause__ is None:
                # An unknown prompt or missing arguments: the request's fault.
                raise MCPError(INVALID_PARAMS, str(exc)) from exc
            # A prompt that raised reaches here as ValueError("Error rendering prompt
            # <name>"), caused by one with that text, caused by the original error.
            # MCPError isn't logged as a crash, so log it here, with its traceback.
            logger.error("Error getting prompt %s", name, exc_info=inner.__cause__)
            raise MCPError(INTERNAL_ERROR, _with_cause(str(inner), inner)) from inner.__cause__

    def _record_tool_call(self, name: str, arguments: dict[str, Any], result: Any) -> None:
        try:
            tool = self._tool_manager.get_tool(name)
            if tool is None:  # MCPServer reports the unknown tool
                return
            mode: str | None = None
            if "mode" in tool.parameters.get("properties", {}):
                mode = "list" if arguments.get("mode") == "list" else "full"
            who = caller.current.get()
            size: int | None = None
            if isinstance(result, CallToolResult):
                size = sum(len(getattr(part, "text", "")) for part in result.content)
            _queue_tool_call(_owner_id(), name, mode, who.id if who else None, size)
        except Exception:
            logger.debug("Tool-call logging failed for %s", name, exc_info=True)


# ---------------------------------------------------------------------------
# MCP server instance
# ---------------------------------------------------------------------------

_INSTRUCTIONS_PATH = pathlib.Path(__file__).parent / "instructions.md"
_INSTRUCTIONS = _INSTRUCTIONS_PATH.read_text(encoding="utf-8").strip()

_PUBLIC_URL = os.environ.get("AWARENESS_PUBLIC_URL", "")

mcp = _AwarenessMCP(
    name="mcp-awareness",
    version=__version__,
    instructions=_INSTRUCTIONS,
    website_url="https://mcpawareness.com",
    icons=[
        Icon(
            src=f"{_PUBLIC_URL}/icons/awareness-32.svg",
            mime_type="image/svg+xml",
            sizes=["32x32"],
            theme="light",
        ),
        Icon(
            src=f"{_PUBLIC_URL}/icons/awareness-32-dark.svg",
            mime_type="image/svg+xml",
            sizes=["32x32"],
            theme="dark",
        ),
        Icon(
            src=f"{_PUBLIC_URL}/icons/awareness-64.svg",
            mime_type="image/svg+xml",
            sizes=["64x64"],
            theme="light",
        ),
        Icon(
            src=f"{_PUBLIC_URL}/icons/awareness-64-dark.svg",
            mime_type="image/svg+xml",
            sizes=["64x64"],
            theme="dark",
        ),
        Icon(
            src=f"{_PUBLIC_URL}/icons/awareness-200.svg",
            mime_type="image/svg+xml",
            sizes=["200x200"],
            theme="light",
        ),
        Icon(
            src=f"{_PUBLIC_URL}/icons/awareness-200-dark.svg",
            mime_type="image/svg+xml",
            sizes=["200x200"],
            theme="dark",
        ),
    ],
)

# ---------------------------------------------------------------------------
# User-defined prompts (stored as entries with source="custom-prompt")
# ---------------------------------------------------------------------------

_TEMPLATE_VAR_RE = re.compile(r"\{\{(\w+)\}\}")

# Debounce interval for custom prompt sync (seconds).
_PROMPT_SYNC_INTERVAL = 60
_last_prompt_sync: float = 0.0


def _sync_custom_prompts(*, force: bool = False) -> None:
    """Sync user-defined prompts from the store into the MCPServer registry.

    Uses DEFAULT_OWNER (not the request-scoped owner) because this syncs
    prompt *names* into MCPServer's global registry — it controls which
    prompts appear in the list, not their content.  Prompt content is
    per-user: each prompt handler queries the store with the request-scoped
    owner_id (e.g., agent_instructions returns the calling user's entries).

    Debounced: skips the DB query if called again within
    ``_PROMPT_SYNC_INTERVAL`` seconds (default 60).  Pass ``force=True``
    to bypass the debounce (used at server startup and in tests).

    Each entry with source="custom-prompt" becomes an MCP prompt:
    - logical_key -> prompt name (prefixed with "user/")
    - description -> prompt description
    - content -> template body ({{var}} placeholders become arguments)
    """
    global _last_prompt_sync

    now = time.monotonic()
    if not force and (now - _last_prompt_sync) < _PROMPT_SYNC_INTERVAL:
        return

    from mcp.server.mcpserver.prompts import Prompt
    from mcp.server.mcpserver.prompts.base import PromptArgument

    entries = store.get_entries(DEFAULT_OWNER, source="custom-prompt")
    _last_prompt_sync = time.monotonic()
    # The prompt manager's dict is used directly: MCPServer.add_prompt() keeps an
    # existing prompt of the same name, and this needs to replace changed ones.
    prompts_dict = mcp._prompt_manager._prompts
    to_remove = [name for name in prompts_dict if name.startswith("user/")]
    for name in to_remove:
        del prompts_dict[name]

    for entry in entries:
        key = entry.logical_key or entry.id
        name = f"user/{key}"
        desc = entry.data.get("description", "")
        template = entry.data.get("content", desc)

        # Extract {{var}} placeholders as prompt arguments
        var_names = _TEMPLATE_VAR_RE.findall(template)
        arguments = [
            PromptArgument(name=v, description=f"Value for {v}", required=True)
            for v in dict.fromkeys(var_names)  # deduplicate, preserve order
        ]

        def _make_fn(tmpl: str) -> Any:
            """Create a closure that renders the template."""

            async def _render(**kwargs: str) -> str:
                result = tmpl
                for k, v in kwargs.items():
                    result = result.replace(f"{{{{{k}}}}}", v)
                return result

            return _render

        prompt = Prompt(
            name=name,
            title=None,
            description=desc,
            arguments=arguments if arguments else None,
            fn=_make_fn(template),
            context_kwarg=None,
        )
        # Force overwrite — add_prompt() skips duplicates, but we need
        # to replace prompts whose content changed in the store.
        prompts_dict[name] = prompt


# Custom prompt sync happens at server start (in main()), not at import time.
# This avoids triggering a DB connection when the module is imported for testing.


def _streamable_http_app() -> Any:
    """The MCP endpoint at /mcp, as a Starlette app that runs its own session manager."""
    return mcp.streamable_http_app(stateless_http=STATELESS_HTTP, host=HOST)


def _ping_database() -> bool:
    store.ping(HEALTH_TIMEOUT)
    return True


def _embeddings_available() -> bool:
    """The provider answers; and, after embedding failed in use, it embeds again.

    Without that tiny embed, an idle server would show embeddings as failing until
    some write or search happened to embed something. One that works ends the outage
    here, alert included. An outage in saving embeddings isn't the provider's, so the
    embed can't prove it over: that waits for a real save.
    """
    provider = _get_embedding_provider()
    if not provider.is_available():
        return False
    state = _health.get("embeddings")
    if (
        state is not None
        and state.get("state") == "failing"
        and not state.get("error", "").startswith(_SAVE_REFUSED)
    ):
        _embed_text(provider, "test")  # raises while it still fails
        # Recover only from the outage read above: one recorded during the embed
        # (saving fails, say) isn't the embed's to end.
        return _embedding_recovered(expected=state)
    return True


def _embeddings_failing() -> bool:
    """Whether embedding has been failing in use (#484), which a live check can miss."""
    return _health.get("embeddings", {}).get("state") == "failing"


# /health's live checks. The database is checked at most once a second, the embedding
# provider at most every 30 s, however often /health is polled.
_database_probe = Probe("database", _ping_database, ttl=1.0)
_embeddings_probe = Probe("embeddings", _embeddings_available, ttl=30.0)


async def _health_check(
    scope: Any = None, include_proxy_stats: bool = True
) -> tuple[int, dict[str, Any]]:
    """/health: the base reply, with each component's state and the HTTP status.

    503 if the database fails; 200 with status "degraded" if only embeddings fail.
    """
    embeddings = _embeddings_probe if _get_embedding_provider().model_name else None
    status_code, checked = await check_components(_database_probe, embeddings, _embeddings_failing)
    result = _health_response(include_proxy_stats)
    result.update(checked)
    return status_code, result


async def _public_health_check(scope: Any) -> tuple[int, dict[str, Any]]:
    """/health with the OAuth proxy's counts only for a caller whose token is accepted.

    Served at /<mount>/health when sign-in is on: that path asked for a token until
    #485 made it public, so the counts it showed only to signed-in callers still are.
    AuthMiddleware checks a token sent there and marks the request; any other request
    gets the reply without them.
    """
    from .middleware import is_authenticated

    return await _health_check(scope, include_proxy_stats=is_authenticated(scope))


def _health_response(include_proxy_stats: bool = True) -> dict[str, Any]:
    """Build the base of the health check reply: no dependency is checked here."""
    result: dict[str, Any] = {
        "status": "ok",
        "uptime_sec": round(time.monotonic() - _start_time, 1),
        "timestamp": datetime.now(UTC).isoformat(),
        "transport": TRANSPORT,
    }
    if _calls_in_progress is not None:
        result["calls_in_progress"] = _calls_in_progress.count
    if include_proxy_stats and _oauth_proxy is not None:
        result["oauth_proxy"] = _oauth_proxy.health_stats()
    return result


def main() -> None:
    _adopt_blank()
    # Sync custom prompts from the store at server start (not at import time)
    _sync_custom_prompts(force=True)
    _health_startup()
    _warn_unclaimed()
    try:
        _run()
    except KeyboardInterrupt:
        print("Shutdown requested — exiting.", flush=True)


def _adopt_blank() -> None:
    """Give entries with a blank owner to the default owner. Never stops the start."""
    has_blank = store.has_blank_entries  # connects: without a database, stop here
    try:
        if not has_blank():
            return
        logger.warning(
            "Giving entries with a blank owner to '%s'. With thousands of entries this takes"
            " minutes, and the server answers only afterwards. Don't stop it",
            DEFAULT_OWNER,
        )
        moved = store.adopt_blank_entries(DEFAULT_OWNER)
    except Exception:
        logger.warning(
            "Couldn't give entries with a blank owner to '%s'. Nothing was changed, and nobody"
            " sees them until it works. The next start tries again",
            DEFAULT_OWNER,
            exc_info=True,
        )
        return
    if moved.total:
        logger.info("Gave %d entries that had a blank owner to '%s'", moved.total, DEFAULT_OWNER)
    if moved.left:
        logger.warning(
            "%d entries still have a blank owner, because '%s' has the same ones. To get an old"
            " one, delete the other or change its source, and restart.%s\n%s",
            len(moved.left),
            DEFAULT_OWNER,
            f" If nobody signs in as '{DEFAULT_OWNER}', first run: mcp-awareness-user claim <user>"
            " --confirm. Then restart, and run it again: it says what's left"
            if AUTH_REQUIRED
            else "",
            describe(moved.left),
        )


def _warn_unclaimed() -> None:
    """Say so if sign-in is on and there are entries that nobody who signs in can see."""
    if not AUTH_REQUIRED:
        return
    try:
        count = store.count_unclaimed_entries(DEFAULT_OWNER)
    except Exception:
        logger.warning("Couldn't check for entries that nobody can see", exc_info=True)
        return
    if count:
        logger.warning(
            "%d entries belong to '%s', and it looks as if nobody signs in as '%s'. To give them"
            " to a user: mcp-awareness-user claim <user>",
            count,
            DEFAULT_OWNER,
            DEFAULT_OWNER,
        )


def _build_oauth_validator() -> object | None:
    """Create an OAuthTokenValidator if an external issuer is configured."""
    if not OAUTH_ISSUER:
        return None
    from mcp_awareness.oauth import OAuthTokenValidator

    return OAuthTokenValidator(
        issuer=OAUTH_ISSUER,
        audience=OAUTH_AUDIENCE,
        jwks_uri=OAUTH_JWKS_URI,
        user_claim=OAUTH_USER_CLAIM,
    )


def _build_resource_metadata_url() -> str:
    """Build the well-known resource metadata URL for WWW-Authenticate headers.

    RFC 9728 requires an absolute URI.  Uses PUBLIC_URL when available,
    falls back to a relative path for local/development use.
    """
    suffix = "/.well-known/oauth-protected-resource"
    path = f"{MOUNT_PATH.rstrip('/')}{suffix}"
    if PUBLIC_URL:
        return f"{PUBLIC_URL.rstrip('/')}{path}"
    return path


def _wrap_with_auth(app: Any) -> Any:
    """Wrap an ASGI app with AuthMiddleware if auth is required."""
    if not AUTH_REQUIRED:
        return app

    oauth_validator = _build_oauth_validator()
    if not JWT_SECRET and not oauth_validator:
        raise ValueError(
            "AWARENESS_AUTH_REQUIRED=true requires either "
            "AWARENESS_JWT_SECRET or AWARENESS_OAUTH_ISSUER (or both)"
        )
    from mcp_awareness.middleware import AuthMiddleware

    public_paths: frozenset[str] = frozenset()
    if REST_ENABLED:
        from mcp_awareness.rest import PUBLIC_PATHS as public_paths

    return AuthMiddleware(
        app,
        public_paths=public_paths,
        jwt_secret=JWT_SECRET,
        algorithm=JWT_ALGORITHM,
        oauth_validator=oauth_validator,
        auto_provision=OAUTH_AUTO_PROVISION,
        require_verified_email=OAUTH_REQUIRE_VERIFIED_EMAIL,
        resource_metadata_url=_build_resource_metadata_url(),
        max_concurrent_per_owner=MAX_CONCURRENT_PER_OWNER,
        max_streams_per_owner=MAX_STREAMS_PER_OWNER,
        mount_path=MOUNT_PATH,
        ip_headers=OAUTH_PROXY_IP_HEADERS,
    )


def _wrap_with_oauth_proxy(app: Any) -> Any:
    """Wrap an ASGI app with OAuthProxyMiddleware if the proxy is enabled.

    Returns the (possibly wrapped) app and sets the module-level _oauth_proxy
    so the health endpoint can report proxy stats.
    """
    global _oauth_proxy
    if not (OAUTH_PROXY and OAUTH_ISSUER):
        return app

    from mcp_awareness.oauth_proxy import OAuthProxyMiddleware, discover_oidc_endpoints

    endpoints = discover_oidc_endpoints(OAUTH_ISSUER)
    if endpoints:
        _oauth_proxy = OAuthProxyMiddleware(
            app,
            endpoints=endpoints,
            ban_duration=OAUTH_PROXY_BAN_DURATION,
            ip_headers=OAUTH_PROXY_IP_HEADERS,
            rate_limits={
                "/authorize": OAUTH_PROXY_RATE_AUTHORIZE,
                "/token": OAUTH_PROXY_RATE_TOKEN,
                "/register": OAUTH_PROXY_RATE_REGISTER,
            },
            rate_window=OAUTH_PROXY_RATE_WINDOW,
        )
        logger.info("OAuth proxy: enabled — intercepting /authorize, /token, /register")
        return _oauth_proxy

    logger.error("OAuth proxy: OIDC discovery failed — proxy disabled")
    return app


def _wrap_with_site(app: Any, auth: Any) -> Any:
    """Serve the site on its own address, if one is set. *auth* finds the user."""
    if not SITE_URL:
        return app
    if not (AUTH_REQUIRED and OAUTH_ISSUER and SITE_CLIENT_ID and SITE_CLIENT_SECRET):
        raise ValueError(
            "AWARENESS_SITE_URL also needs AWARENESS_AUTH_REQUIRED=true, AWARENESS_OAUTH_ISSUER,"
            " AWARENESS_SITE_CLIENT_ID and AWARENESS_SITE_CLIENT_SECRET"
        )
    from mcp_awareness.site import SiteMiddleware, check_url, hide_sign_in_answers

    if PUBLIC_URL and urlsplit(check_url(SITE_URL)).hostname == urlsplit(PUBLIC_URL).hostname:
        raise ValueError(
            "AWARENESS_SITE_URL needs an address of its own, not AWARENESS_PUBLIC_URL's"
        )
    logger.info("Site: enabled at %s", check_url(SITE_URL))
    logging.getLogger("uvicorn.access").addFilter(hide_sign_in_answers)
    return SiteMiddleware(
        app,
        url=SITE_URL,
        client_id=SITE_CLIENT_ID,
        client_secret=SITE_CLIENT_SECRET,
        issuer=OAUTH_ISSUER,
        store=store,
        resolve_user=auth.resolve_user,
        user_claim=OAUTH_USER_CLAIM,
        jwks_uri=OAUTH_JWKS_URI,
        ip_headers=OAUTH_PROXY_IP_HEADERS,
        codes_key=SITE_CODES_KEY,
        mcp_url=f"{PUBLIC_URL.rstrip('/')}{MOUNT_PATH.rstrip('/')}/mcp" if PUBLIC_URL else "",
    )


def _schema_of(tool_name: str) -> dict[str, Any]:
    """The JSON Schema of a tool's arguments."""
    tool = mcp._tool_manager.get_tool(tool_name)
    assert tool is not None
    return tool.parameters


def _wrap_with_rest(app: Any, lifespan: Any = None) -> Any:
    """Serve the REST API next to the MCP endpoint, if it's turned on.

    *lifespan* starts and stops what the MCP endpoint needs.
    """
    if not REST_ENABLED:
        return app
    if not AUTH_REQUIRED:
        # Without a key to show, any program that reaches the server could write entries.
        raise ValueError("AWARENESS_REST_ENABLED also needs AWARENESS_AUTH_REQUIRED=true")
    from mcp_awareness.rest import make_app

    logger.info("REST API: enabled, described at /docs")
    return make_app(app, mcp.call_tool, _schema_of, mount_path=MOUNT_PATH, lifespan=lifespan)


def _wrap_with_session_registry(app: Any) -> Any:
    """Wrap an ASGI app with SessionRegistryMiddleware if configured.

    Skipped in stateless mode — no sessions to persist.
    """
    if STATELESS_HTTP:
        logger.info("Session registry: disabled (stateless HTTP mode)")
        return app
    if not SESSION_DATABASE_URL:
        return app

    import socket

    from mcp_awareness.session_registry import SessionRegistryMiddleware, SessionStore

    node_name = SESSION_NODE_NAME or socket.gethostname()
    session_store = SessionStore(
        dsn=SESSION_DATABASE_URL,
        ttl_seconds=SESSION_TTL,
        min_pool=SESSION_POOL_MIN,
        max_pool=SESSION_POOL_MAX,
    )
    logger.info(
        "Session registry: enabled (node=%s, ttl=%ds, max_per_owner=%d)",
        node_name,
        SESSION_TTL,
        MAX_SESSIONS_PER_OWNER,
    )
    return SessionRegistryMiddleware(
        app,
        session_store=session_store,
        node_name=node_name,
        max_sessions_per_owner=MAX_SESSIONS_PER_OWNER,
    )


def _serve(app: Any) -> None:
    """Serve the finished app over HTTP until the server is told to stop."""
    global _calls_in_progress
    import anyio
    import uvicorn
    from starlette.middleware.gzip import GZipMiddleware

    from mcp_awareness.in_progress import CallsInProgress, Server

    # Outermost, so that a call counts until its whole reply is sent.
    calls = CallsInProgress(
        GZipMiddleware(app, minimum_size=500), MOUNT_PATH, lambda: mcp.tools_running
    )
    _calls_in_progress = calls
    anyio.run(Server(uvicorn.Config(calls, host=HOST, port=PORT), calls).serve)


def _run() -> None:
    if STATELESS_HTTP:
        logger.info("Transport mode: stateless HTTP (no session tracking)")
    if TRANSPORT == "streamable-http" and MOUNT_PATH:
        from starlette.types import ASGIApp as _ASGIApp

        from mcp_awareness.middleware import (
            McpRequestLogger,
            SecretPathMiddleware,
            WellKnownMiddleware,
        )

        mcp_app = _streamable_http_app()
        inner_app = _wrap_with_session_registry(mcp_app)
        rest_app = _wrap_with_rest(inner_app, lambda _: mcp_app.router.lifespan_context(mcp_app))
        logged_app: _ASGIApp = McpRequestLogger(rest_app)
        app: _ASGIApp = SecretPathMiddleware(
            logged_app, MOUNT_PATH, _public_health_check if AUTH_REQUIRED else _health_check
        )

        if OAUTH_ISSUER:
            app = WellKnownMiddleware(
                app,
                OAUTH_ISSUER,
                public_url=PUBLIC_URL,
                host=HOST,
                port=PORT,
                mount_path=MOUNT_PATH,
            )

        auth = _wrap_with_auth(app)
        app = _wrap_with_site(_wrap_with_oauth_proxy(auth), auth)

        _serve(app)
    elif TRANSPORT == "streamable-http":
        from mcp_awareness.middleware import HealthMiddleware, McpRequestLogger

        mcp_app = _streamable_http_app()
        inner_app = _wrap_with_session_registry(mcp_app)
        rest_app = _wrap_with_rest(inner_app, lambda _: mcp_app.router.lifespan_context(mcp_app))
        mcp_logged: Any = McpRequestLogger(rest_app)
        health_app: Any = HealthMiddleware(mcp_logged, _health_check)

        if OAUTH_ISSUER:
            from mcp_awareness.middleware import WellKnownMiddleware

            health_app = WellKnownMiddleware(
                health_app,
                OAUTH_ISSUER,
                public_url=PUBLIC_URL,
                host=HOST,
                port=PORT,
                mount_path=MOUNT_PATH,
            )

        auth = _wrap_with_auth(health_app)
        health_app = _wrap_with_site(_wrap_with_oauth_proxy(auth), auth)

        _serve(health_app)
    else:
        mcp.run(transport=TRANSPORT)


# ---------------------------------------------------------------------------
# Import submodules AFTER mcp/store are defined so that @mcp.resource /
# @mcp.tool / @mcp.prompt decorators bind to the live instance at import time.
# Re-export all public names so ``server_mod.get_briefing()`` etc. still work.
# ---------------------------------------------------------------------------

from . import prompts as prompts  # noqa: E402
from . import resources as resources  # noqa: E402
from . import tools as tools  # noqa: E402
from .prompts import (  # noqa: E402, F401
    _extract_entry_number,
    agent_instructions,
    catchup,
    project_context,
    system_status,
    write_guide,
)
from .resources import (  # noqa: E402, F401
    alerts_resource,
    briefing_resource,
    knowledge_resource,
    source_alerts_resource,
    source_status_resource,
    suppressions_resource,
)
from .tools import (  # noqa: E402, F401
    acted_on,
    add_context,
    backfill_embeddings,
    cancel_approval_request,
    create_record,
    delete_entry,
    get_actions,
    get_activity,
    get_alerts,
    get_approval_requests,
    get_briefing,
    get_deleted,
    get_intentions,
    get_knowledge,
    get_reads,
    get_related,
    get_stats,
    get_status,
    get_suppressions,
    get_tags,
    get_unread,
    learn_pattern,
    register_schema,
    remember,
    remind,
    report_alert,
    report_status,
    request_approval,
    restore_entry,
    search,
    semantic_search,
    set_preference,
    suppress_alert,
    update_entry,
    update_intention,
)
