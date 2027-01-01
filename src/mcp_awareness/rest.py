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


"""The REST API: plain JSON over HTTP, for everything that doesn't connect through MCP.

A FastAPI app is on the outside, with the MCP endpoint mounted in it. FastAPI also makes
the API's description (OpenAPI) and serves it, with two pages to read it on; those are
open to anyone. What a call is given goes to its tool unchecked, because the tool checks
it, and the description takes its fields from the tool, so the two can't differ.

Each call runs a tool through the MCP server, so the checks, the call counts and who is
recorded as having changed an entry are the same as for an agent. ``AuthMiddleware`` runs
first and says who is calling. What only a person may do isn't here, but on the site.
"""

from __future__ import annotations

import gzip
import json
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import psycopg
from fastapi import Depends, FastAPI
from fastapi.security import HTTPBearer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.types import CallToolResult
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from .helpers import to_reply, unknown_arguments

logger = logging.getLogger(__name__)

PREFIX = "/api/v1/"
_BODY_MAX_BYTES = 4 * 1024 * 1024  # the SDK's limit for an MCP request

# Address, then method: the tool that answers.
ROUTES = {
    "alerts": {"GET": "get_alerts", "POST": "report_alert"},
    "briefing": {"GET": "get_briefing"},
    "context": {"POST": "add_context"},
    "knowledge": {"GET": "get_knowledge"},
    "notes": {"POST": "remember"},
    "reminders": {"GET": "get_intentions", "POST": "remind"},
    "status": {"POST": "report_status"},
}

# A tool's error code: the HTTP status. Any other code is a 400.
_STATUS = {"type_mismatch": 409}
# Values the database or a date can't hold: a limit with 20 digits, half an emoji.
_BAD_VALUE = (
    psycopg.DataError,
    psycopg.errors.ProgramLimitExceeded,
    OverflowError,
    UnicodeEncodeError,
)
# Sending these twice does no harm: the second replaces the first.
_REPLACES = ("report_status", "report_alert")
_LEARNED_FROM = "rest-api"  # the tools' own default is a conversation

CallTool = Callable[[str, dict[str, Any]], Awaitable[Any]]
# A tool's name: the JSON Schema of its arguments.
SchemaOf = Callable[[str], dict[str, Any]]

# The description and its pages, and the files that the pages load. Anyone can read these.
_PAGES = Path(__file__).parent / "api_docs"
_FILES = {
    "/docs": ("swagger.html", "text/html"),
    "/redoc": ("redoc.html", "text/html"),
    "/api-docs/start.js": ("start.js", "text/javascript"),
    "/api-docs/swagger-ui-bundle.js": ("swagger-ui-bundle.js", "text/javascript"),
    "/api-docs/swagger-ui.css": ("swagger-ui.css", "text/css"),
    "/api-docs/redoc.standalone.js": ("redoc.standalone.js", "text/javascript"),
}
PUBLIC_PATHS = frozenset({"/openapi.json", *_FILES})
# The pages load nothing from elsewhere, and no other site can show them in a frame.
_PAGE_HEADERS = {
    "Cache-Control": "public, max-age=3600",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline';"
        " img-src 'self' data:; font-src 'self' data:; connect-src 'self'; worker-src blob:;"
        " base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "Vary": "Accept-Encoding",
    "X-Content-Type-Options": "nosniff",
}

_INTRO = """\
Save to Awareness and read from it with plain JSON. AI agents connect through MCP; everything \
else can use this API.

Every call needs a key: `Authorization: Bearer awareness_…`.

[The guide](https://github.com/cmeans/mcp-awareness/blob/main/docs/rest-api.md) says how to \
get a key, and has examples."""

# For the description, per tool: what the call is called, what it does, an example to send.
_CALLS: dict[str, tuple[str, str, dict[str, Any] | None]] = {
    "get_alerts": ("List the open alerts", "", None),
    "report_alert": (
        "Report a problem, or that it's over",
        "When it's over, send the same again with `resolved` set to true.",
        {
            "source": "nas",
            "tags": ["nas"],
            "alert_id": "disk-space",
            "level": "warning",
            "alert_type": "threshold",
            "message": "The disk is 91% full",
        },
    ),
    "get_briefing": (
        "What needs attention now",
        "This also marks reminders that are due as delivered.",
        None,
    ),
    "add_context": (
        "Save something for a while",
        "It expires after `expires_days`.",
        {"source": "nas", "tags": ["nas"], "description": "Rebuilding the array"},
    ),
    "get_knowledge": (
        "List what's saved",
        "The newest first. Without `entry_type`, these are notes, patterns, context and"
        " preferences.",
        None,
    ),
    "remember": (
        "Save something for good",
        "",
        {"source": "nas", "tags": ["nas"], "description": "Replaced the disk in bay 2"},
    ),
    "get_intentions": ("List reminders and things to do", "", None),
    "remind": (
        "Add a reminder or something to do",
        "Without `deliver_at`, it never comes up by itself.",
        {
            "source": "home",
            "tags": ["home"],
            "goal": "Change the furnace filter",
            "deliver_at": "2027-01-15T09:00:00-06:00",
        },
    ),
    "report_status": (
        "Say how a system is doing",
        "Each report replaces the one before from the same `source`.",
        {"source": "nas", "tags": ["nas"], "metrics": {"cpu_pct": 12}},
    ),
}
_TIME = "An ISO 8601 time, like `2027-01-15T09:00:00-06:00`."
# What a field means; "tool.field" where a call differs from the others.
_FIELDS = {
    "source": "What or where it's about, like `nas`.",
    "tags": "Words to find it by.",
    "description": "What to save, or a summary of `content`.",
    "content": "The full text, or any JSON.",
    "content_type": "The MIME type of `content`.",
    "learned_from": "What saved it.",
    "logical_key": "A name for the note. Sending the same `source` and `logical_key` again"
    " replaces the note instead of adding another.",
    "language": "The text's language as an ISO 639-1 code, like `fr`. Found out if left out.",
    "related_ids": "The ids of up to 50 entries this one is linked to.",
    "expires_days": "How many days to keep it.",
    "goal": "What needs to happen.",
    "deliver_at": "When to bring it up. " + _TIME,
    "constraints": "Anything to keep in mind, like `under $50`.",
    "urgency": "`low`, `normal` or `high`.",
    "recurrence": "Not used yet.",
    "metrics": "The values to report.",
    "inventory": "What the system has or runs.",
    "ttl_sec": "Report again within this many seconds, or the system shows as out of date.",
    "alert_id": "A name for this problem, the same each time it's reported.",
    "level": "`warning` or `critical`.",
    "alert_type": "`threshold`, `structural` or `baseline`.",
    "message": "The problem, in words.",
    "details": "More about the problem.",
    "diagnostics": "What was seen when it was found.",
    "resolved": "True when it's over.",
    "metric": "What it's about, like `cpu_pct`.",
    "since": "Only what changed after this. " + _TIME,
    "until": "Only what changed before this. " + _TIME,
    "created_after": "Only what was saved after this. " + _TIME,
    "created_before": "Only what was saved before this. " + _TIME,
    "mode": "`list` leaves out the longer fields.",
    "limit": "At most this many.",
    "offset": "Leave out this many first, to get the next page.",
    "entry_type": "`note`, `pattern`, `context`, `preference`, `intention`, `schema`, `record`,"
    " `status`, `alert` or `suppression`.",
    "include_history": "`true` adds earlier versions; `only` lists just entries that have some.",
    "include_expired": "True to list expired entries too.",
    "hint": "Puts the entries closest to these words first, within the page.",
    "state": "`pending`, `fired`, `active`, `completed`, `snoozed` or `cancelled`.",
    "get_alerts.source": "Only from this source.",
    "get_knowledge.source": "Only from this source.",
    "get_knowledge.tags": "Only what has all of these. Send it once per tag.",
    "get_knowledge.learned_from": "Only what was saved by this.",
    "get_knowledge.language": "Only in this language, as an ISO 639-1 code, like `fr`.",
    "get_intentions.source": "Only from this source.",
    "get_intentions.tags": "Only what has all of these. Send it once per tag.",
}


class Saved(BaseModel):
    """It was saved."""

    model_config = ConfigDict(extra="allow")
    status: str = Field(examples=["ok"])
    id: str = Field(description="The entry's id.")


class Listed(BaseModel):
    """A page of entries."""

    model_config = ConfigDict(extra="allow")
    entries: list[dict[str, Any]]
    limit: int
    offset: int
    has_more: bool = Field(description="True if there's another page.")


class Briefing(BaseModel):
    """What needs attention."""

    model_config = ConfigDict(extra="allow")
    attention_needed: bool


class Problem(BaseModel):
    """What went wrong."""

    model_config = ConfigDict(extra="allow")
    code: str
    message: str
    retryable: bool = Field(description="True if sending it again may work and does no harm.")


class Failed(BaseModel):
    """The call didn't work."""

    status: str = Field(examples=["error"])
    error: Problem


class Refused(BaseModel):
    """The sign-in check, which comes before the API, refused the call."""

    model_config = ConfigDict(extra="allow")
    error: str


class _SentTwice(Exception):
    """A JSON object has the same field twice."""


class _Nothing(Response):
    """For a caller that hung up: there's nobody to send a reply to."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        return


def make_app(
    mcp_app: ASGIApp,
    call_tool: CallTool,
    schema_of: SchemaOf,
    *,
    mount_path: str = "",
    lifespan: Callable[[Any], Any] | None = None,
) -> FastAPI:
    """The REST API, with *mcp_app* answering every other address.

    Starlette doesn't start and stop a mounted app, so *lifespan* has to do that for the MCP
    one: without it, MCP sessions fail while the REST API works.
    """
    calls = _Calls(call_tool, schema_of)
    app = FastAPI(
        title="Awareness",
        description=_INTRO,
        # The API's own version, as in its address; the server's would change the description
        # with every release.
        version="1",
        servers=[{"url": mount_path.rstrip("/")}] if mount_path.rstrip("/") else None,
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
        exception_handlers={404: _no_such_address},
    )
    # Only for the description: AuthMiddleware has checked the key by now.
    key = HTTPBearer(auto_error=False, scheme_name="key", description="A key: `awareness_…`")
    for address, methods in ROUTES.items():
        for method, tool in methods.items():
            summary, text, _ = _CALLS[tool]
            app.add_api_route(
                PREFIX + address,
                calls.answer,
                methods=[method],
                summary=summary,
                description=text,
                response_description="It worked.",
                tags=["Read" if method == "GET" else "Save"],
                operation_id=f"{method.lower()}_{address}",
                response_model=None,
                dependencies=[Depends(key)],
                responses=_replies(tool, method),
                openapi_extra=_fields_of(tool, method, schema_of(tool)),
            )
    # Any other method or address under /api/v1/.
    app.router.routes.append(Route(PREFIX + "{rest:path}", calls, include_in_schema=False))
    for address, (name, kind) in _FILES.items():
        app.add_api_route(address, _page(name, kind), include_in_schema=False)
    app.mount("/", mcp_app)
    return app


def described(schema_of: SchemaOf) -> str:
    """The API's description, as docs/openapi.json has it."""

    async def nothing(*_: Any) -> None: ...

    app = make_app(nothing, nothing, schema_of)
    return json.dumps(app.openapi(), indent=2, ensure_ascii=False) + "\n"


def _replies(tool: str, method: str) -> dict[int | str, dict[str, Any]]:
    """The replies to a call, for the description."""
    saved = Briefing if tool == "get_briefing" else Listed if method == "GET" else Saved
    replies: dict[int | str, dict[str, Any]] = {
        200: {"model": saved},
        400: {"model": Failed, "description": "Something in the request is wrong."},
        401: {"model": Refused, "description": "There's no key, or it doesn't work."},
        429: {"model": Refused, "description": "Too many requests at once. Wait, then try again."},
        500: {"model": Failed, "description": "Something broke on the server."},
        503: {"model": Failed, "description": "The server can't do it right now."},
    }
    if method == "POST":
        replies[409] = {"model": Failed, "description": "It clashes with an entry you have."}
        replies[413] = {"model": Failed, "description": "It's more than 4 MB."}
        replies[415] = {"model": Failed, "description": "It wasn't sent as JSON."}
    return dict(sorted(replies.items(), key=lambda one: str(one[0])))


def _fields_of(tool: str, method: str, schema: dict[str, Any]) -> dict[str, Any]:
    """A call's fields, for the description, from its tool's own."""
    fields = {}
    for name, field in schema["properties"].items():
        about = _FIELDS.get(f"{tool}.{name}") or _FIELDS[name]
        fields[name] = {**field, "description": about}
    required = schema.get("required", [])
    if method == "POST":
        if "learned_from" in fields:
            fields["learned_from"]["default"] = _LEARNED_FROM
        body = {"type": "object", "properties": fields, "additionalProperties": False}
        body |= {"required": required, "example": _CALLS[tool][2]}
        return {
            "requestBody": {"required": True, "content": {"application/json": {"schema": body}}}
        }
    parameters = []
    for name, field in fields.items():
        about = field.pop("description")
        # An address can't hold a null, and one that's left out is left out.
        kinds = [kind for kind in field.pop("anyOf", []) if kind != {"type": "null"}]
        if kinds:
            field = kinds[0]
        parameters.append({"name": name, "in": "query", "description": about, "schema": field})
    return {"parameters": parameters}


def _page(name: str, kind: str) -> Callable[[Request], Awaitable[Response]]:
    """Serve one of the files for reading the description."""
    content = (_PAGES / name).read_bytes()
    # Once, not per request: these are large, and anyone can ask for them.
    smaller = gzip.compress(content, mtime=0)

    async def serve(request: Request) -> Response:
        headers = dict(_PAGE_HEADERS)
        body = content
        if "gzip" in request.headers.get("accept-encoding", ""):
            headers["Content-Encoding"] = "gzip"
            body = smaller
        return Response(body, media_type=kind, headers=headers)

    return serve


async def _no_such_address(request: Request, exc: Exception) -> Response:
    return _error(404, "not_found", "There's no such address.")


class _Calls:
    """Answers the calls, each through its tool."""

    def __init__(self, call_tool: CallTool, schema_of: SchemaOf) -> None:
        self._call_tool = call_tool
        self._schema_of = schema_of

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """As an app, because a route to a function takes only the methods it names."""
        response = await self.answer(Request(scope, receive))
        await response(scope, receive, send)

    async def answer(self, request: Request) -> Response:
        try:
            response = await self._respond(request)
        except ClientDisconnect:
            return _Nothing()
        response.headers["Cache-Control"] = "no-store"
        return response

    async def _respond(self, request: Request) -> Response:
        methods = ROUTES.get(request.scope["path"].removeprefix(PREFIX))
        if methods is None:
            return _error(404, "not_found", "There's no such address.")
        tool = methods.get(request.method)
        if tool is None:
            allowed = ", ".join(methods)
            response = _error(405, "method_not_allowed", f"Use {allowed} here.")
            response.headers["Allow"] = allowed
            return response
        known = self._schema_of(tool)["properties"]
        if request.method == "GET":
            arguments: dict[str, Any] = dict(request.query_params)
            lists = [name for name in arguments if _is_list(known.get(name, {}))]
            for name in lists:
                arguments[name] = request.query_params.getlist(name)
            count = sum(len(arguments[name]) if name in lists else 1 for name in arguments)
            if count < len(request.query_params.multi_items()):
                return _twice()
        else:
            # A web page on another site can't send this type without asking first.
            kind = request.headers.get("content-type", "").partition(";")[0].strip().lower()
            if kind != "application/json":
                return _error(
                    415, "unsupported_media_type", "Send JSON, with Content-Type: application/json."
                )
            body = await _read_body(request)
            if body is None:
                return _error(413, "too_large", f"At most {_BODY_MAX_BYTES} bytes.")
            try:
                arguments = json.loads(body, object_pairs_hook=_fields)
            except _SentTwice:
                return _twice()
            except (ValueError, RecursionError):
                return _error(400, "invalid_json", "The body isn't valid JSON.")
            if not isinstance(arguments, dict):
                return _error(400, "invalid_json", "The body has to be a JSON object.")
        # call_tool refuses these too, but with an error that _tool_error can't read.
        if problem := unknown_arguments(arguments, set(known)):
            return _error(400, "invalid_parameter", problem.message)
        if request.method == "POST" and "learned_from" in known:
            arguments.setdefault("learned_from", _LEARNED_FROM)
        return await self._run(tool, arguments)

    async def _run(self, tool: str, arguments: dict[str, Any]) -> Response:
        try:
            result = await self._call_tool(tool, arguments)
        except UnexpectedToolError as exc:
            if isinstance(exc.__cause__, _BAD_VALUE):
                logger.warning("REST: %s was given a bad value", tool, exc_info=exc.__cause__)
                return _error(
                    400,
                    "invalid_parameter",
                    "The database can't hold one of these values: a number or a text is too"
                    " large, or it has NaN or a character that can't be saved.",
                )
            if isinstance(exc.__cause__, psycopg.OperationalError):
                logger.warning("REST: %s couldn't use the database", tool, exc_info=exc.__cause__)
                if tool.startswith("get_") or tool in _REPLACES or arguments.get("logical_key"):
                    return _error(503, "unavailable", "The database can't be used right now.")
                # The connection may have broken after the entry was saved.
                message = "The database stopped answering. It may have been saved: check first."
                return _error(503, "unavailable", message, retryable=False)
            logger.error("REST: %s failed", tool, exc_info=exc.__cause__)
            return _error(500, "internal_error", "Something went wrong here; the log says what.")
        except ToolError as exc:
            return _tool_error(exc)
        assert isinstance(result, CallToolResult)
        return _json(200, "".join(getattr(part, "text", "") for part in result.content))


async def _read_body(request: Request) -> bytes | None:
    """The body, or None if it's too long."""
    body = bytearray()
    async for part in request.stream():
        body += part
        if len(body) > _BODY_MAX_BYTES:
            return None
    return bytes(body)


def _fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A JSON object's fields. Python alone would keep the last of two without a word."""
    fields = dict(pairs)
    if len(fields) < len(pairs):
        raise _SentTwice
    return fields


def _is_list(field: dict[str, Any]) -> bool:
    return any(kind.get("type") == "array" for kind in field.get("anyOf", [field]))


def _twice() -> Response:
    return _error(400, "invalid_parameter", "Send each field only once.")


def _json(status: int, text: str) -> Response:
    return Response(text, status_code=status, media_type="application/json")


def _error(status: int, code: str, message: str, retryable: bool | None = None) -> Response:
    if retryable is None:
        retryable = status == 503
    error = {"code": code, "message": message, "retryable": retryable}
    return _json(status, to_reply({"status": "error", "error": error}))


def _tool_error(exc: ToolError) -> Response:
    """The reply for a tool's own error, or for arguments that don't fit the tool."""
    cause = exc.__cause__
    if isinstance(cause, ValidationError):
        problems = dict.fromkeys(f"{p['loc'][0]}: {p['msg']}" for p in cause.errors())
        return _error(400, "invalid_parameter", "; ".join(problems) + ".")
    text = str(cause)
    return _json(_STATUS.get(json.loads(text)["error"]["code"], 400), text)
