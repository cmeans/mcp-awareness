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

"""Pure helper functions — no module-level mutable state.

Every function here is either a pure computation or reads its dependencies
from arguments / late imports.  All mutable state (``store``, ``mcp``,
``_embedding_provider``, constants read from env) lives in ``server.py``
so that test monkeypatching works through a single module.
"""

from __future__ import annotations

import functools
import json
import re
import time
from collections.abc import Callable, Collection, Iterable
from datetime import UTC, datetime
from typing import Any, NamedTuple, NoReturn

from .schema import EntryType

# Valid values for enum-like parameters
VALID_ALERT_LEVELS = {"warning", "critical"}
VALID_ALERT_TYPES = {"threshold", "structural", "baseline"}
VALID_URGENCY = {"low", "normal", "high"}

DEFAULT_QUERY_LIMIT = 100
# The most full entries in one reply, so that one call can't use up the memory (#561).
MAX_QUERY_LIMIT = 200


def dsn_to_sqlalchemy_url(dsn: str) -> str:
    """Convert a database connection string to a SQLAlchemy-compatible URL.

    Accepts either:
    - A psycopg DSN (``host=X dbname=Y user=Z password=W port=P``)
    - A URL (``postgresql://...`` or ``postgresql+psycopg://...``)

    DSN parsing delegates to ``psycopg.conninfo.conninfo_to_dict`` for
    correctness (quoted values, sslmode, socket paths, etc.).  Extra
    parameters beyond host/port/dbname/user/password are forwarded as
    URL query string parameters.

    Raises ``ValueError`` on empty input.  Unparseable DSN strings
    propagate ``psycopg.ProgrammingError`` from the underlying parser.
    Always returns a ``postgresql+psycopg://`` URL.
    """
    from urllib.parse import quote, urlencode, urlparse

    from psycopg.conninfo import conninfo_to_dict

    dsn = dsn.strip()
    if not dsn:
        raise ValueError("Database connection string must not be empty")

    # Already a URL — normalise the dialect prefix, validate credentials
    if dsn.startswith(("postgresql://", "postgresql+psycopg://")):
        if dsn.startswith("postgresql://"):
            dsn = "postgresql+psycopg://" + dsn[len("postgresql://") :]
        # Detect ambiguous URLs where unencoded @ in password makes the
        # netloc unparseable (e.g. "u:p@ss@host" → host looks like "ss").
        parsed = urlparse(dsn)
        netloc = parsed.netloc
        if netloc.count("@") > 1:
            raise ValueError(
                "Ambiguous URL: password appears to contain an unencoded '@'. "
                "Percent-encode it as %40, or use DSN format instead."
            )
        return dsn

    # Parse DSN via psycopg's battle-tested parser.
    # conninfo_to_dict returns dict[str, Any] (values are str or int);
    # coerce to str for URL construction.
    raw = conninfo_to_dict(dsn)
    parts: dict[str, str] = {k: str(v) for k, v in raw.items() if v is not None and v != ""}

    host = parts.pop("host", "") or "localhost"
    port = parts.pop("port", "") or "5432"
    dbname = parts.pop("dbname", "") or "awareness"
    user = quote(parts.pop("user", "") or "awareness", safe="")
    password = quote(parts.pop("password", "") or "", safe="")

    # Unix socket: host goes in query string, not netloc
    if host.startswith("/"):
        parts["host"] = host
        host = ""

    base = f"postgresql+psycopg://{user}:{password}@{host}:{port}/{dbname}"

    # Forward remaining DSN params (sslmode, connect_timeout, etc.)
    if parts:
        base += "?" + urlencode(parts)

    return base


def safe_url_for_log(url: str) -> str:
    """Render a URL for logging with credential-carrying parts stripped.

    Keeps ``scheme://host[:port]/path`` so an operator can still read the
    log and identify the endpoint. Strips:

    - ``userinfo`` (anything before ``@`` in the netloc) — RFC 3986 lets
      URLs embed ``user:password@host``; an OAuth issuer URL
      misconfigured that way would leak credentials through every log
      line that mentioned it.
    - ``query`` string — the OAuth authorization-code flow passes codes,
      state, and PKCE verifiers here; anything on the query string is
      a candidate to be secret.
    - ``fragment`` — the OAuth implicit flow (deprecated but still
      occasionally seen) puts access tokens in fragments.

    Defensive rather than currently-exploitable: the issuer URLs this
    server consumes today are plain ``https://provider/...`` strings
    with no userinfo / query / fragment. The helper exists so that if a
    future misconfiguration, provider change, or redirect ever put a
    credential into a URL that's about to be logged, we've already
    redacted it.

    Unparseable or empty inputs return ``"<redacted url>"`` rather than
    raising — a log helper should never itself become a failure source.
    """
    from urllib.parse import urlparse, urlunparse

    if not url:
        return "<redacted url>"
    try:
        parsed = urlparse(url)
        if not parsed.netloc:
            return "<redacted url>"
        # Rebuild netloc without the userinfo portion.
        host = parsed.hostname or ""
        netloc = f"{host}:{parsed.port}" if parsed.port else host
        return urlunparse((parsed.scheme, netloc, parsed.path, "", "", ""))
    except Exception:
        return "<redacted url>"


def canonical_email(email: str) -> str:
    """Normalize email for uniqueness: strip +tags, dots for gmail, lowercase."""
    email = email.lower().strip()
    local, _, domain = email.partition("@")
    if not domain:
        return email
    # Strip +tag
    local = local.split("+")[0]
    # Gmail/Googlemail: strip dots
    if domain in ("gmail.com", "googlemail.com"):
        local = local.replace(".", "")
        domain = "gmail.com"
    return f"{local}@{domain}"


_VALID_ENTRY_TYPES = [e.value for e in EntryType]


def _parse_entry_type(entry_type: str | None) -> EntryType | None:
    """Parse entry_type string. Returns EntryType or None. Raises on invalid."""
    if not entry_type:
        return None
    try:
        return EntryType(entry_type)
    except ValueError:
        _validate_enum(entry_type, "entry_type", _VALID_ENTRY_TYPES)
        raise  # pragma: no cover — unreachable, _validate_enum always raises


class UnknownArguments(NamedTuple):
    names: str  # cut short: they can be anything
    message: str


def unknown_arguments(arguments: Iterable[str], known: Collection[str]) -> UnknownArguments | None:
    """What to say about the names in ``arguments`` that aren't ``known``, if there are any."""
    unknown = sorted(set(arguments) - set(known))
    if not unknown:
        return None
    names = ", ".join(unknown)[:200]
    return UnknownArguments(
        names, f"Unknown: {names}. Known: {', '.join(sorted(known)) or 'none'}."
    )


def _validate_pagination(
    limit: int | None, offset: int | None, *, default_limit: int = DEFAULT_QUERY_LIMIT
) -> tuple[int | None, int | None] | str:
    """Validate and clamp pagination params. Returns (limit, offset) or error string.

    Applies default_limit when the caller omits limit, and never goes over
    MAX_QUERY_LIMIT: has_more says if there's more, and offset gets it.
    """
    if limit is not None and limit < 0:
        return "limit must be non-negative"
    if offset is not None and offset < 0:
        return "offset must be non-negative"
    if limit is None:
        limit = default_limit
    return min(limit, MAX_QUERY_LIMIT), offset


def parse_min_similarity(raw: str) -> dict[str, float]:
    """Parse AWARENESS_SEARCH_MIN_SIMILARITY: ``model=threshold``, comma-separated.

    Keyed by embedding model, because cosine scores from different models
    aren't comparable. Raises ValueError on a malformed entry, which stops
    startup. Model names aren't checked: search applies no cutoff of its own
    when the current model has no entry.
    """
    thresholds: dict[str, float] = {}
    for item in filter(None, (part.strip() for part in raw.split(","))):
        model, _, value = item.rpartition("=")
        try:
            threshold = float(value)
        except ValueError:
            threshold = -1.0
        if not model.strip() or not 0 <= threshold <= 1:
            raise ValueError(
                f"AWARENESS_SEARCH_MIN_SIMILARITY: bad entry {item!r}. "
                "Use model=threshold with a threshold from 0 to 1, "
                "comma-separated for several models."
            )
        thresholds[model.strip()] = threshold
    return thresholds


def _paginate(
    items: list[Any],
    limit: int,
    offset: int | None,
) -> dict[str, Any]:
    """Apply limit+1 pattern: trim to limit, set has_more flag.

    Callers should fetch ``limit + 1`` rows from the store, then pass
    all results here. If len(items) > limit, the extra row proves more
    data exists and is trimmed from the response.
    """
    has_more = len(items) > limit
    return {
        "entries": items[:limit],
        "limit": limit,
        "offset": offset or 0,
        "has_more": has_more,
    }


def _levenshtein(a: str, b: str) -> int:
    """Compute Levenshtein edit distance between two strings."""
    if len(a) < len(b):
        return _levenshtein(b, a)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a):
        curr = [i + 1]
        for j, cb in enumerate(b):
            curr.append(
                min(
                    prev[j + 1] + 1,
                    curr[j] + 1,
                    prev[j] + (ca != cb),
                )
            )
        prev = curr
    return prev[-1]


def _suggest(value: str, valid_values: set[str] | list[str]) -> str | None:
    """Return the closest valid value if edit distance <= 2, else None.

    Returns None for exact matches (the value is already valid).
    Case-insensitive comparison — suggestion returned in its original case.
    """
    if value in valid_values:
        return None  # exact match (already valid)
    lower_value = value.lower()
    best: str | None = None
    best_dist = 3  # threshold: only suggest if distance <= 2
    for v in valid_values:
        dist = _levenshtein(lower_value, v.lower())
        if dist < best_dist:
            best_dist = dist
            best = v
    return best


# Sent as \uXXXX even so. Some clients end a line at U+0085, U+2028 or U+2029, and lone
# surrogates can't be sent at all. The rest are control characters, or invisible, or change the
# direction of the text, so they could hide something from a reader. Left as they are, because
# ordinary text and emoji can need them: U+034F, U+180B to U+180D, U+180F, U+200C, U+200D and
# U+FE00 to U+FE0F.
_ESCAPED = re.compile(
    "[\x7f-\x9f\xad\u061c\u115f\u1160\u17b4\u17b5\u180e\u200b\u200e\u200f\u2028-\u202e"
    "\u2060-\u206f\u3164\ufeff\uffa0\ufff9-\ufffb\ud800-\udfff"
    "\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0000-\U000e0fff]"
)
_SURROGATE = re.compile("[\ud800-\udfff]")


def _escape(found: re.Match[str]) -> str:
    return json.dumps(found[0])[1:-1]


def json_text(value: Any) -> str:
    """*value* as JSON to store as an entry's content, with letters a search can find.

    Lone surrogates stay escaped: Postgres can't store them.
    """
    return _SURROGATE.sub(_escape, json.dumps(value, ensure_ascii=False))


def to_reply(value: Any) -> str:
    """*value* as JSON for an agent: no spacing, and letters as they are (#610)."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return _ESCAPED.sub(_escape, text)


def _error_response(
    code: str,
    message: str,
    *,
    retryable: bool,
    param: str | None = None,
    value: Any | None = None,
    valid: list[str] | None = None,
    suggestion: str | None = None,
    help_url: str | None = None,
    **extras: Any,
) -> NoReturn:
    """Build a structured error envelope and raise ToolError.

    The MCP SDK wraps ToolError in a CallToolResult with isError=True,
    so clients get proper error signaling. The JSON envelope provides
    structured fields for smart clients alongside a human-readable message.

    Extra keyword arguments (``**extras``) are merged into the error dict
    after the fixed fields, allowing structured context such as
    ``schema_ref``, ``validation_errors``, ``searched_owners``, etc.

    Raises:
        ToolError: always — this function never returns.
    """
    from mcp.server.mcpserver.exceptions import ToolError

    error: dict[str, Any] = {
        "code": code,
        "message": message,
        "retryable": retryable,
    }
    if param is not None:
        error["param"] = param
    if value is not None:
        error["value"] = value
    if valid is not None:
        error["valid"] = valid
    if suggestion is not None:
        error["suggestion"] = suggestion
    if help_url is not None:
        error["help_url"] = help_url
    for k, v in extras.items():
        error[k] = v

    raise ToolError(to_reply({"status": "error", "error": error}))


ISO_8601_HELP = "https://en.wikipedia.org/wiki/ISO_8601"


def _validate_enum(value: str, param: str, valid_values: set[str] | list[str]) -> None:
    """Raise structured error if value is not in valid_values.

    Includes did-you-mean suggestion if the value is close to a valid one.
    """
    if value in valid_values:
        return
    sorted_valid = sorted(valid_values)
    suggestion = _suggest(value, valid_values)
    msg = f"Invalid {param}: '{value}'. Valid: {', '.join(repr(v) for v in sorted_valid)}"
    if suggestion:
        msg += f". Did you mean '{suggestion}'?"
    _error_response(
        "invalid_parameter",
        msg,
        retryable=False,
        param=param,
        value=value,
        valid=sorted_valid,
        suggestion=suggestion,
    )


def _validate_timestamp(value: str | None, param: str) -> Any:
    """Validate and parse an ISO 8601 timestamp parameter.

    Returns parsed datetime if valid, None if value is None.
    Raises structured error for empty strings or unparseable values.
    """
    if value is None:
        return None
    if not value:
        _error_response(
            "invalid_parameter",
            f"{param} cannot be empty; omit or provide an ISO 8601 timestamp ({ISO_8601_HELP})",
            retryable=False,
            param=param,
            value="",
            help_url=ISO_8601_HELP,
        )
    from .schema import ensure_dt

    try:
        return ensure_dt(value)
    except (ValueError, TypeError):
        _error_response(
            "invalid_parameter",
            f"Invalid timestamp for '{param}': '{value}'."
            f" Provide an ISO 8601 timestamp ({ISO_8601_HELP})",
            retryable=False,
            param=param,
            value=value,
            help_url=ISO_8601_HELP,
        )


def _log_timing(tool_name: str, elapsed_ms: float) -> None:
    """Log tool call timing to stdout (Docker captures automatically)."""
    ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S")
    print(f"{ts} | {tool_name} | {elapsed_ms:.1f}ms", flush=True)


def _timed(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Decorator that logs wall-clock time for each tool/resource call."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        t0 = time.monotonic()
        result = await fn(*args, **kwargs)
        _log_timing(fn.__name__, (time.monotonic() - t0) * 1000)
        return result

    return wrapper
