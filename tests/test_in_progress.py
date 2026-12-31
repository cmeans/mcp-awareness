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

"""Calls in progress (#635): counted in /health, and finished when the server stops.

Each test runs the real server in a process of its own, with one more tool that waits
for a file and then saves an entry, so a call can be held open for as long as needed.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx2
import pytest

from mcp_awareness.in_progress import CallsInProgress

from .conftest import TEST_OWNER

_SERVER = """
import os, pathlib, sys
import anyio
from mcp_awareness import server, tools

@server.mcp.tool()
async def slow_remember(description: str) -> str:
    while not pathlib.Path(sys.argv[1]).exists():
        await anyio.sleep(0.02)
    return await tools.remember("test", ["slow"], description)

server.main()
"""
_LEGACY, _MODERN = "2025-11-25", "2026-07-28"


def _until(condition: Callable[[], Any], what: str, seconds: float = 15) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, f"Timed out waiting: {what}"
        time.sleep(0.05)


class _Running:
    def __init__(self, tmp_path: Path, pg_dsn: str, **env: str) -> None:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.go = tmp_path / "go"
        self.log = tmp_path / "log"
        self.mount = env.get("AWARENESS_MOUNT_PATH", "")
        clean = {k: v for k, v in os.environ.items() if not k.startswith("AWARENESS_")}
        with self.log.open("w") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-c", _SERVER, str(self.go)],
                env=clean
                | {
                    "AWARENESS_TRANSPORT": "streamable-http",
                    "AWARENESS_HOST": "127.0.0.1",
                    "AWARENESS_PORT": str(port),
                    "AWARENESS_DATABASE_URL": pg_dsn,
                    "AWARENESS_DEFAULT_OWNER": TEST_OWNER,
                }
                | env,
                stdout=log,
                stderr=log,
            )
        self.client = httpx2.Client(base_url=f"http://127.0.0.1:{port}{self.mount}", timeout=30)
        self.threads = ThreadPoolExecutor()
        self.session: dict[str, str] = {}

    def answers(self) -> bool:
        assert self.process.poll() is None, self.log.read_text()
        try:
            return bool(self.client.get("/livez").status_code == 200)
        except httpx2.TransportError:
            return False

    def count(self) -> int:
        return int(self.client.get("/health").json()["calls_in_progress"])

    def post(self, version: str, method: str, params: dict[str, Any], **kwargs: Any) -> Any:
        headers = {"accept": "application/json, text/event-stream", **self.session}
        if version == _MODERN:
            headers |= {"mcp-protocol-version": version, "mcp-method": method}
            if "name" in params:
                headers["mcp-name"] = params["name"]
            params = params | {
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": version,
                    "io.modelcontextprotocol/clientCapabilities": {},
                }
            }
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        return self.client.stream("POST", "/mcp", json=body, headers=headers, **kwargs)

    def start_session(self) -> None:
        info = {"name": "test", "version": "1"}
        hello = {"protocolVersion": _LEGACY, "capabilities": {}, "clientInfo": info}
        with self.post(_LEGACY, "initialize", hello) as reply:
            reply.read()
            session = reply.headers.get("mcp-session-id")
        self.session = {"mcp-protocol-version": _LEGACY}
        if session:
            self.session["mcp-session-id"] = session

    def call_slow(self, version: str) -> Future[str]:
        def call() -> str:
            arguments = {"name": "slow_remember", "arguments": {"description": "saved once"}}
            with self.post(version, "tools/call", arguments) as reply:
                return str(reply.read().decode())

        return self.threads.submit(call)

    def listen(self, version: str) -> tuple[Future[str], Callable[[], bool]]:
        """Open a listening stream; returns what it got once it ends, and whether it's open."""
        opened: list[int] = []

        def call() -> str:
            if version == _MODERN:
                wanted = {"notifications": {"toolsListChanged": True}}
                stream = self.post(version, "subscriptions/listen", wanted)
            else:
                headers = {"accept": "text/event-stream", **self.session}
                stream = self.client.stream("GET", "/mcp", headers=headers)
            with stream as reply:
                opened.append(reply.status_code)
                return str(reply.read().decode())

        return self.threads.submit(call), lambda: opened == [200]

    def stop(self) -> None:
        self.process.send_signal(signal.SIGTERM)


@pytest.fixture
def run(tmp_path: Path, pg_dsn: str, store: Any) -> Iterator[Callable[..., _Running]]:
    servers: list[_Running] = []

    def start(**env: str) -> _Running:
        servers.append(_Running(tmp_path, pg_dsn, **env))
        _until(servers[-1].answers, "the server starts", 60)
        return servers[-1]

    yield start
    for running in servers:
        running.process.kill()
        running.process.wait()
        running.threads.shutdown()
        running.client.close()


def _saved(store: Any) -> int:
    return len(store.get_knowledge(TEST_OWNER, tags=["slow"]))


@pytest.mark.parametrize(
    ("version", "env"),
    [
        (_MODERN, {}),
        (_MODERN, {"AWARENESS_MOUNT_PATH": "/secret"}),
        (_LEGACY, {}),
        (_LEGACY, {"AWARENESS_STATELESS_HTTP": "true"}),
    ],
)
def test_a_write_is_counted_and_finishes_when_the_server_stops(
    run: Callable[..., _Running], store: Any, version: str, env: dict[str, str]
) -> None:
    server = run(**env)
    if version == _LEGACY:
        server.start_session()
    assert server.count() == 0

    listens = "AWARENESS_STATELESS_HTTP" not in env  # there, the older versions have no stream
    if listens:
        stream, is_open = server.listen(version)
        _until(is_open, "the stream opens")
        assert server.count() == 0

    call = server.call_slow(version)
    _until(lambda: server.count() == 1, "the call is counted")

    server.stop()
    if listens:
        stream.result(10)  # ended properly: a cut-off reply raises
    time.sleep(1.5)  # sse-starlette would cut the reply within 0.5 s
    assert server.process.poll() is None and not call.done()
    assert _saved(store) == 0

    server.go.touch()
    reply = call.result(10)
    data = reply.partition("data: ")[2] if "data: " in reply else reply
    assert '"status":"ok"' in json.loads(data)["result"]["content"][0]["text"].replace(" ", "")
    server.process.wait(10)
    assert _saved(store) == 1
    assert "Traceback" not in server.log.read_text()


@pytest.mark.parametrize("version", [_MODERN, _LEGACY])
def test_a_listening_stream_does_not_hold_up_a_stop(
    run: Callable[..., _Running], version: str
) -> None:
    server = run()
    if version == _LEGACY:
        server.start_session()
    stream, is_open = server.listen(version)
    _until(is_open, "the stream opens")
    server.stop()
    server.process.wait(5)
    stream.result(5)
    assert "without completing response" not in server.log.read_text()


def test_a_call_whose_client_leaves_is_no_longer_counted(run: Callable[..., _Running]) -> None:
    server = run()
    arguments = {"name": "slow_remember", "arguments": {"description": "never saved"}}
    with (
        pytest.raises(httpx2.TimeoutException),
        server.post(_MODERN, "tools/call", arguments, timeout=1) as reply,
    ):
        reply.read()
    _until(lambda: server.count() == 0, "the call comes off the count")


def test_a_tool_that_outlasts_its_client_is_counted_and_finishes(
    run: Callable[..., _Running], store: Any
) -> None:
    server = run()
    server.start_session()
    arguments = {"name": "slow_remember", "arguments": {"description": "client left"}}
    with (
        pytest.raises(httpx2.TimeoutException),
        server.post(_LEGACY, "tools/call", arguments, timeout=1) as reply,
    ):
        reply.read()
    time.sleep(0.5)  # the server has seen the client leave
    assert server.count() == 1

    server.stop()
    time.sleep(1.5)
    assert server.process.poll() is None
    server.go.touch()
    server.process.wait(10)
    assert _saved(store) == 1
    assert "Finishing 1 call(s) first" in server.log.read_text()


@pytest.mark.parametrize("client_left", [False, True])
def test_a_second_ctrl_c_does_not_wait_for_a_call(
    run: Callable[..., _Running], client_left: bool
) -> None:
    server = run()
    server.start_session()
    if client_left:
        arguments = {"name": "slow_remember", "arguments": {"description": "client left"}}
        with (
            pytest.raises(httpx2.TimeoutException),
            server.post(_LEGACY, "tools/call", arguments, timeout=1) as reply,
        ):
            reply.read()
    else:
        server.call_slow(_LEGACY)
    _until(lambda: server.count() == 1, "the call is counted")

    server.process.send_signal(signal.SIGINT)
    time.sleep(1)
    assert server.process.poll() is None
    server.process.send_signal(signal.SIGINT)
    server.process.wait(10)


def _scope(method: str = "POST", path: str = "/mcp", **headers: str) -> dict[str, Any]:
    raw = [(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()]
    return {"type": "http", "method": method, "path": path, "headers": raw}


async def _nothing(*_: Any) -> Any:
    raise AssertionError("not used")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mount", "scope", "counted"),
    [
        ("", _scope(), 1),
        ("", _scope(mcp_method="tools/call"), 1),
        ("", _scope("GET", "/api/v1/entries"), 1),
        ("", _scope("GET", "/"), 1),
        ("", _scope("GET", "/health"), 0),
        ("", _scope("GET", "/livez"), 0),
        ("", _scope("GET"), 0),
        ("", _scope(mcp_method="subscriptions/listen"), 0),
        ("", _scope(path="/api/v1/entries", mcp_method="subscriptions/listen"), 1),
        ("/s/", _scope("GET", "/s/health"), 0),
        ("/s/", _scope("GET", "/s/mcp"), 0),
        ("/s/", _scope("GET", "/health"), 1),
        ("", {"type": "lifespan"}, 0),
    ],
)
async def test_what_is_counted(mount: str, scope: dict[str, Any], counted: int) -> None:
    seen: list[int] = []

    async def app(*_: Any) -> None:
        seen.append(calls.count)

    calls = CallsInProgress(app, mount)
    await calls(scope, _nothing, _nothing)
    assert (seen, calls.count) == ([counted], 0)


@pytest.mark.anyio
async def test_a_failed_call_comes_off_the_count() -> None:
    async def app(*_: Any) -> None:
        raise ValueError

    calls = CallsInProgress(app)
    with pytest.raises(ValueError):
        await calls(_scope(), _nothing, _nothing)
    assert calls.count == 0


@pytest.mark.anyio
async def test_a_stream_opened_while_stopping_ends_at_once() -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        got.append(await receive())

    got: list[Any] = []
    calls = CallsInProgress(app)
    calls.end_streams()
    await calls(_scope("GET"), _nothing, _nothing)
    assert got == [{"type": "http.disconnect"}]
