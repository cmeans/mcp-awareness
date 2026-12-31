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

"""The calls the server is working on: counted for /health, and finished before it stops (#635).

A deploy waits for the count to reach 0 before it closes connections. When the server
is told to stop, uvicorn already waits for every open reply, so listening streams,
which never finish, are ended here and everything else gets to finish.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

import uvicorn
from sse_starlette.sse import AppStatus
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .middleware import HEALTH_PATH, LIVENESS_PATH

logger = logging.getLogger(__name__)


class CallsInProgress:
    """ASGI middleware that counts requests from their arrival until their reply is sent.

    Health checks aren't counted: a deploy reads the count through one. Nor are the
    streams that clients keep open to hear about changes. Runs on one event loop.

    A tool can outlast its request: in the protocol versions with sessions, it goes on
    when its client leaves. So *tools_running* says how many tools are at work.
    """

    def __init__(
        self,
        app: ASGIApp,
        mount_path: str = "",
        tools_running: Callable[[], int] = lambda: 0,
    ) -> None:
        self.app = app
        self._requests = 0
        self._tools_running = tools_running
        prefix = mount_path.rstrip("/")
        self._health_paths = (prefix + HEALTH_PATH, prefix + LIVENESS_PATH)
        self._mcp_path = f"{prefix}/mcp"
        self._stopping = asyncio.Event()

    @property
    def count(self) -> int:
        """How many calls are in progress; 0 only if there are none.

        Most tools have a request that's counted too, so this isn't the sum.
        """
        return max(self._requests, self._tools_running())

    async def tools_finished(self, give_up: Callable[[], bool]) -> None:
        """Wait for the tools whose clients left, unless *give_up* says to stop."""
        while self._tools_running() and not give_up():
            await asyncio.sleep(0.1)

    def end_streams(self) -> None:
        """End the listening streams, and any that a client opens from now on."""
        self._stopping.set()

    def _is_listening(self, scope: Scope) -> bool:
        """Whether this request opens a stream of changes instead of making a call.

        That's a GET in the protocol versions with sessions, and subscriptions/listen in
        the later ones. There the SDK refuses a request whose Mcp-Method header differs
        from its body, so the header is enough.
        """
        if scope["path"] != self._mcp_path:
            return False
        return scope["method"] == "GET" or (
            scope["method"] == "POST"
            and (b"mcp-method", b"subscriptions/listen") in scope["headers"]
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in self._health_paths:
            await self.app(scope, receive, send)
        elif self._is_listening(scope):
            await self._serve_stream(scope, receive, send)
        else:
            self._requests += 1
            try:
                await self.app(scope, receive, send)
            finally:
                self._requests -= 1

    async def _serve_stream(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve a listening stream, telling the app the client left once the server stops."""
        unfinished = False

        async def receive_until_stopping() -> Message:
            if self._stopping.is_set():
                return {"type": "http.disconnect"}
            message = asyncio.ensure_future(receive())
            stopping = asyncio.ensure_future(self._stopping.wait())
            try:
                await asyncio.wait((message, stopping), return_when=asyncio.FIRST_COMPLETED)
                return message.result() if message.done() else {"type": "http.disconnect"}
            finally:
                message.cancel()
                stopping.cancel()

        async def note_and_send(message: Message) -> None:
            nonlocal unfinished
            await send(message)
            unfinished = message["type"] == "http.response.start" or message.get("more_body", False)

        await self.app(scope, receive_until_stopping, note_and_send)
        if unfinished and self._stopping.is_set():
            # The client is still there: end the reply properly instead of cutting it off.
            await send({"type": "http.response.body", "body": b"", "more_body": False})


class Server(uvicorn.Server):
    """uvicorn, ending the listening streams when it stops so that it waits only for calls.

    It sets no time limit of its own: Docker or systemd ends the process if a call hangs.
    """

    def __init__(self, config: uvicorn.Config, calls: CallsInProgress) -> None:
        super().__init__(config)
        self._calls = calls
        # Else sse-starlette cuts every reply it's streaming when the server is told to
        # stop. For clients of the protocol versions with sessions, that's every call.
        AppStatus.disable_automatic_graceful_drain()  # type: ignore[no-untyped-call]

    async def shutdown(self, sockets: list[Any] | None = None) -> None:
        self._calls.end_streams()
        if count := self._calls.count:
            logger.info("Finishing %d call(s) first", count)
        await super().shutdown(sockets)

    async def _wait_tasks_to_complete(self) -> None:
        # uvicorn waits here for the open requests. After that it shuts the app down,
        # which would cancel a tool whose client left.
        await super()._wait_tasks_to_complete()
        await self._calls.tools_finished(lambda: self.force_exit)
