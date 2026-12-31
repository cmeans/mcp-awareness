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
from collections.abc import Awaitable, Callable
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.types import CallToolResult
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
_STATUS = {
    "not_found": 404,
    "conflict": 409,
    "type_mismatch": 409,
    "unavailable": 503,
}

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
        methods = ROUTES.get(request.url.path.removeprefix(PREFIX))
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
            return _error(
                400,
                "invalid_parameter",
                f"Unknown: {', '.join(unknown)}. Known: {', '.join(sorted(known))}.",
            )
        if "learned_from" in known:  # the tool's own default is a conversation
            arguments.setdefault("learned_from", "rest-api")
        return await self._run(tool, arguments)

    async def _run(self, tool: str, arguments: dict[str, Any]) -> Response:
        try:
            result = await self._call_tool(tool, arguments)
        except UnexpectedToolError as exc:
            logger.error("REST: %s failed", tool, exc_info=exc.__cause__)
            return _error(500, "internal_error", "Something went wrong here; the log says what.")
        except ToolError as exc:
            return _tool_error(str(exc))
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


def _error(status: int, code: str, message: str) -> Response:
    error = {"code": code, "message": message, "retryable": status == 503}
    return _json(status, to_reply({"status": "error", "error": error}))


def _tool_error(text: str) -> Response:
    """The reply for a tool's own error, which is JSON unless the arguments didn't fit."""
    try:
        code = json.loads(text)["error"]["code"]
    except (ValueError, TypeError, KeyError):
        return _error(400, "invalid_parameter", text)
    return _json(_STATUS.get(code, 400), text)
