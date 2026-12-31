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


"""The REST API: plain JSON over HTTP, for scripts that don't speak MCP.

Each call runs a tool through the MCP server, so the checks, the call counts and who is
recorded as having changed an entry are the same as for an agent. ``AuthMiddleware`` runs
first and says who is calling. What only a person may do isn't here, but on the site.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Awaitable, Callable
from typing import Any

import psycopg
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.types import CallToolResult
from pydantic import ValidationError
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from .helpers import to_reply

logger = logging.getLogger(__name__)

PREFIX = "/api/v1/"
_BODY_MAX_BYTES = 4 * 1024 * 1024  # the SDK's limit for an MCP request

# Address, then method: the tool that answers.
ROUTES = {
    "alerts": {"GET": "get_alerts", "POST": "report_alert"},
    "briefing": {"GET": "get_briefing"},
    "context": {"POST": "add_context"},
    "notes": {"POST": "remember"},
    "reminders": {"POST": "remind"},
    "status": {"POST": "report_status"},
}

# A tool's error code: the HTTP status. Any other code is a 400.
_STATUS = {"type_mismatch": 409}
# Values the database or a date can't hold, such as a limit with 20 digits.
_BAD_VALUE = (psycopg.DataError, psycopg.errors.ProgramLimitExceeded, OverflowError)
_BAD_TEXT = re.compile("[\0\ud800-\udfff]")
# Sending these twice does no harm: the second replaces the first.
_REPLACES = ("report_status", "report_alert")

CallTool = Callable[[str, dict[str, Any]], Awaitable[Any]]


class RestMiddleware:
    """Answers ``/api/v1/``; passes everything else on."""

    def __init__(
        self, app: ASGIApp, call_tool: CallTool, arguments_of: Callable[[str], set[str]]
    ) -> None:
        self.app = app
        self._call_tool = call_tool
        self._arguments_of = arguments_of

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope.get("path", "").startswith(PREFIX):
            await self.app(scope, receive, send)
            return
        try:
            response = await self._respond(Request(scope, receive))
        except ClientDisconnect:
            return
        response.headers["Cache-Control"] = "no-store"
        await response(scope, receive, send)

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
        if request.method == "GET":
            arguments: dict[str, Any] = dict(request.query_params)
            if len(arguments) < len(request.query_params.multi_items()):
                return _error(400, "invalid_parameter", "Send each field only once.")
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
                arguments = json.loads(body)
            except (ValueError, RecursionError):
                return _error(400, "invalid_json", "The body isn't valid JSON.")
            if not isinstance(arguments, dict):
                return _error(400, "invalid_json", "The body has to be a JSON object.")
        # The tool would ignore a name it doesn't know, so a typo would go unnoticed.
        known = self._arguments_of(tool)
        if unknown := sorted(set(arguments) - known):
            names = ", ".join(sorted(known)) or "none"
            return _error(
                400,
                "invalid_parameter",
                f"Unknown: {', '.join(unknown)[:200]}. Known: {names}.",
            )
        if problem := _cannot_be_saved(arguments):
            return _error(400, "invalid_parameter", problem)
        if "learned_from" in known:  # the tool's own default is a conversation
            arguments.setdefault("learned_from", "rest-api")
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
                    " large, or it has a NUL character or NaN.",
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


def _json(status: int, text: str) -> Response:
    return Response(text, status_code=status, media_type="application/json")


def _error(status: int, code: str, message: str, retryable: bool | None = None) -> Response:
    if retryable is None:
        retryable = status == 503
    error = {"code": code, "message": message, "retryable": retryable}
    return _json(status, to_reply({"status": "error", "error": error}))


def _cannot_be_saved(arguments: dict[str, Any]) -> str | None:
    """Why the database couldn't hold these arguments, if it couldn't."""
    waiting: list[Any] = [arguments]
    if isinstance(arguments.get("content"), dict | list):  # saved as JSON text, which can
        waiting = [{**arguments, "content": None}]
    while waiting:
        value = waiting.pop()
        if isinstance(value, dict):
            waiting += [*value, *value.values()]
        elif isinstance(value, list):
            waiting += value
        elif isinstance(value, float) and not math.isfinite(value):
            return "Numbers can't be NaN or infinite."
        elif isinstance(value, str) and _BAD_TEXT.search(value):
            return "Text can't have a NUL character or half of a surrogate pair."
    return None


def _tool_error(exc: ToolError) -> Response:
    """The reply for a tool's own error, or for arguments that don't fit the tool."""
    cause = exc.__cause__
    if isinstance(cause, ValidationError):
        problems = dict.fromkeys(f"{p['loc'][0]}: {p['msg']}" for p in cause.errors())
        return _error(400, "invalid_parameter", "; ".join(problems) + ".")
    text = str(cause)
    return _json(_STATUS.get(json.loads(text)["error"]["code"], 400), text)
