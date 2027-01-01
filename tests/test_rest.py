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

"""The REST API, through the server's own wiring: the sign-in check, then the API."""

from __future__ import annotations

import hashlib
import json
import random
import re
from collections.abc import AsyncIterator, Callable
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx2
import psycopg
import pytest
from starlette.responses import PlainTextResponse

from mcp_awareness import rest
from mcp_awareness import server as server_mod
from mcp_awareness.middleware import SecretPathMiddleware
from mcp_awareness.postgres_store import PostgresStore
from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

from .conftest import TEST_OWNER

pytestmark = pytest.mark.anyio
URL = "https://awareness.example.com"
# The copies that api_docs/THIRD_PARTY.txt describes, unchanged.
FILES = {
    "redoc.standalone.js": "dcaf76612bc4a3fbcc923a8966dee2f6146a5f32e5ce1b6f02dd60cbbf89500b",
    "swagger-ui-bundle.js": "b164c5a22535e40dae08c00271674a67e437ec195098c55fcedf8ffac7ac3c88",
    "swagger-ui.css": "7eb9f5a125e4bc9b3f0b71869b66d1a3d7c501f972f53d44ef91c2ae6c5bda5e",
}


def _notice(name: str) -> Entry:
    return Entry(
        id=make_id(),
        type=EntryType.NOTE,
        source="test",
        tags=[],
        created=now_utc(),
        expires=None,
        data={"description": name},
    )


@pytest.fixture
def key(store: PostgresStore) -> Any:
    """A key of the agent "backup-job"."""
    _, agent = store.add_agent(TEST_OWNER, "backup-job", "script")
    assert agent is not None
    _, _, made = store.make_agent_key(TEST_OWNER, agent["id"], 30, lambda row: None, _notice)
    yield made
    with store._pool.connection() as conn:
        conn.execute("DELETE FROM agent_keys")
        conn.execute("DELETE FROM agents")
        conn.execute("DELETE FROM one_time_codes")


@pytest.fixture
def connect(
    store: PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., httpx2.AsyncClient]:
    def make(token: str = "", mount: str = "", **settings: Any) -> httpx2.AsyncClient:
        values = {"AUTH_REQUIRED": True, "REST_ENABLED": True, "JWT_SECRET": "s" * 40}
        values |= {"OAUTH_ISSUER": "", "MOUNT_PATH": mount, "store": store, **settings}
        for name, value in values.items():
            monkeypatch.setattr(server_mod, name, value)
        app: Any = server_mod._wrap_with_rest(PlainTextResponse("mcp"))
        if mount:
            app = SecretPathMiddleware(app, mount, server_mod._health_check)
        transport = httpx2.ASGITransport(app=server_mod._wrap_with_auth(app))
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return httpx2.AsyncClient(transport=transport, base_url=URL, headers=headers)

    return make


@pytest.fixture
async def api(connect: Any, key: str) -> AsyncIterator[httpx2.AsyncClient]:
    async with connect(key) as client:
        yield client


def _code(reply: Any, status: int) -> str:
    assert reply.status_code == status, reply.text
    body = reply.json()
    assert body["status"] == "error" and body["error"]["message"]
    return str(body["error"]["code"])


async def test_every_call(api: httpx2.AsyncClient, store: PostgresStore) -> None:
    about = {"source": "nas", "tags": ["nas"]}
    alert = {"alert_id": "disk", "level": "warning", "alert_type": "threshold"}
    posts: list[tuple[str, dict[str, Any], str]] = [
        ("status", {"metrics": {"cpu": 5}}, "status"),
        ("alerts", {**alert, "message": "Disk is 91% full"}, "alert"),
        ("notes", {"description": "Größe: 4 TB", "content": {"bays": 4}}, "note"),
        ("context", {"description": "Rebuilding", "expires_days": 2}, "context"),
        ("reminders", {"goal": "Replace the disk"}, "intention"),
    ]
    linked: list[str] = []
    for address, body, kind in posts:
        links = {"related_ids": linked} if kind in ("note", "context", "intention") else {}
        reply = await api.post(f"/api/v1/{address}", json={**about, **body, **links})
        assert (reply.status_code, reply.json()["status"]) == (200, "ok"), reply.text
        assert reply.headers["cache-control"] == "no-store"
        entry = store.get_entry_by_id(TEST_OWNER, reply.json()["id"])
        assert entry is not None and entry.type == kind
        assert entry.created_by == {"id": "backup-job", "basis": "key"}
        if kind in ("note", "context", "intention"):
            assert entry.data["related_ids"] == linked
            linked = [entry.id]
            assert entry.data["learned_from"] == "rest-api"

    listed = (await api.get("/api/v1/alerts", params={"source": "nas", "limit": 5})).json()
    assert [entry["data"]["message"] for entry in listed["entries"]] == ["Disk is 91% full"]
    due = {**about, "goal": "Change the filter", "deliver_at": "2026-01-15T09:00:00-06:00"}
    assert (await api.post("/api/v1/reminders", json=due)).status_code == 200
    briefing = (await api.get("/api/v1/briefing")).json()
    assert briefing["attention_needed"] is True
    assert [one["goal"] for one in briefing["fired_intentions"]] == ["Change the filter"]

    resolved = {**about, **alert, "message": "Fine again", "resolved": True}
    assert (await api.post("/api/v1/alerts", json=resolved)).json()["action"] == "resolved"
    assert (await api.get("/api/v1/alerts")).json()["entries"] == []

    # Counted like an agent's calls.
    server_mod._tool_call_pool.submit(lambda: None).result(timeout=10)
    counts = store.get_caller_counts(TEST_OWNER, now_utc() - timedelta(days=1))
    assert [(row["caller"], row["calls"]) for row in counts] == [("backup-job", 10)]


async def test_what_is_refused(api: httpx2.AsyncClient, store: PostgresStore) -> None:
    note = {"source": "s", "tags": [], "description": "d"}
    path = "/api/v1/notes"
    assert _code(await api.post(path, json={**note, "tag": ["x"]}), 400) == "invalid_parameter"
    assert _code(await api.post(path, json={"source": "s"}), 400) == "invalid_parameter"
    bad = await api.post(
        "/api/v1/reminders", json={"source": "s", "tags": [], "goal": "g", "urgency": "x"}
    )
    assert _code(bad, 400) == "invalid_parameter"
    assert _code(await api.get("/api/v1/alerts?since=yesterday"), 400) == "invalid_parameter"
    for body in ("", "{", "[" * 100_000):
        json_type = {"Content-Type": "application/json; charset=utf-8"}
        assert _code(await api.post(path, content=body, headers=json_type), 400) == "invalid_json"
    assert _code(await api.post(path, json=[note]), 400) == "invalid_json"
    for twice in ('"description": "e"', '"content": {"a": 1, "a": 2}'):
        body = json.dumps(note)[:-1] + f", {twice}}}"
        reply = await api.post(path, content=body, headers=json_type)
        assert _code(reply, 400) == "invalid_parameter" and "once" in reply.text
    form = await api.post(path, content=json.dumps(note), headers={"Content-Type": "text/plain"})
    assert _code(form, 415) == "unsupported_media_type"
    big = {**note, "content": "x" * rest._BODY_MAX_BYTES}
    assert _code(await api.post(path, json=big), 413) == "too_large"
    assert _code(await api.get("/api/v1/agents"), 404) == "not_found"
    wrong = await api.delete("/api/v1/alerts")
    assert _code(wrong, 405) == "method_not_allowed" and wrong.headers["allow"] == "GET, POST"
    assert store.get_knowledge(TEST_OWNER, source="s") == []


async def test_a_tools_own_error(api: httpx2.AsyncClient, store: PostgresStore) -> None:
    """It arrives as the tool wrote it, with a fitting status."""
    reply = await api.get("/api/v1/alerts?since=yesterday")
    assert _code(reply, 400) == "invalid_parameter"
    assert reply.json()["error"]["param"] == "since"
    about = {"source": "s", "tags": [], "description": "d", "logical_key": "taken"}
    intention = _notice("x")
    intention.type, intention.logical_key, intention.source = EntryType.INTENTION, "taken", "s"
    store.add(TEST_OWNER, intention)
    clash = await api.post("/api/v1/notes", json=about)
    assert _code(clash, 409) == "type_mismatch"


async def test_arguments_that_dont_fit(api: httpx2.AsyncClient) -> None:
    reply = await api.post("/api/v1/notes", json={"source": "s", "tags": "nas"})
    assert _code(reply, 400) == "invalid_parameter"
    message = reply.json()["error"]["message"]
    assert "tags: " in message and "description: Field required" in message
    twice = await api.post(
        "/api/v1/notes", json={"source": "s", "tags": [1, 1], "description": "d"}
    )
    assert twice.json()["error"]["message"].count("tags: ") == 1
    assert "remember" not in message and "pydantic" not in message


@pytest.mark.parametrize(
    ("address", "change"),
    [
        ("notes", {"source": "a\0b"}),
        ("notes", {"tags": ["\ud800"]}),
        ("notes", {"source": "\ud800"}),
        ("notes", {"logical_key": "\ud800"}),
        ("alerts", {"alert_id": "\ud800"}),
        ("notes", {"content": "a\0"}),
        ("status", {"metrics": {"a\0": 1}}),
        ("status", {"metrics": '{"x": NaN}'}),
        ("status", {"metrics": {"x": [float("nan")]}}),
        ("status", {"metrics": {"x": float("inf")}}),
        ("context", {"expires_days": 999_999_999}),
        ("notes", {"logical_key": random.Random(1).randbytes(20_000).hex()}),
    ],
)
async def test_what_cannot_be_saved(
    api: httpx2.AsyncClient, address: str, change: dict[str, Any]
) -> None:
    body = {"source": "s", "tags": [], **change}
    body |= {"metrics": {}} if address == "status" and "metrics" not in change else {}
    body |= {"description": "d"} if address in ("notes", "context") else {}
    if address == "alerts":
        body |= {"level": "warning", "alert_type": "threshold", "message": "m"}
    reply = await api.post(
        f"/api/v1/{address}",
        content=json.dumps(body),
        headers={"Content-Type": "application/json"},
    )
    assert _code(reply, 400) == "invalid_parameter"


async def test_odd_queries(api: httpx2.AsyncClient) -> None:
    for query in ("limit=5&limit=6", "source=%00", "offset=99999999999999999999", "x" * 9000):
        reply = await api.get(
            f"/api/v1/alerts?{query}=" if "=" not in query else f"/api/v1/alerts?{query}"
        )
        assert _code(reply, 400) == "invalid_parameter"
        assert len(reply.text) < 600
    for odd in ("briefing%0a", "a%0ab", "", "alerts/"):
        assert _code(await api.get(f"/api/v1/{odd}"), 404) == "not_found"


async def test_the_database_is_down(
    api: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: Any, **__: Any) -> None:
        raise psycopg.OperationalError("the connection is closed")

    for method in ("upsert_status", "add", "upsert_by_logical_key", "get_active_alerts"):
        monkeypatch.setattr(server_mod.store, method, fail)
    about = {"source": "s", "tags": []}
    note = {**about, "description": "d"}
    # Whether sending it again can't save it twice.
    for address, body, retryable in (
        ("status", {**about, "metrics": {}}, True),
        ("notes", {**note, "logical_key": "k"}, True),
        ("notes", note, False),
        ("context", note, False),
        ("reminders", {**about, "goal": "g"}, False),
    ):
        reply = await api.post(f"/api/v1/{address}", json=body)
        assert _code(reply, 503) == "unavailable"
        assert reply.json()["error"]["retryable"] is retryable, address
    reply = await api.get("/api/v1/alerts")
    assert (_code(reply, 503), reply.json()["error"]["retryable"]) == ("unavailable", True)


async def test_odd_text_in_structured_content(api: httpx2.AsyncClient) -> None:
    """Such as a program's output. It's saved as JSON text, over MCP too."""
    body = {"source": "s", "tags": [], "description": "d", "content": {"log": "a\0b\ud800"}}
    reply = await api.post(
        "/api/v1/notes",
        content=json.dumps(body),
        headers={"Content-Type": "application/json"},
    )
    assert reply.status_code == 200, reply.text


async def test_a_crash(
    api: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The log says what went wrong; the reply doesn't."""

    def fail(*_: Any, **__: Any) -> None:
        raise RuntimeError("password=hunter2")

    monkeypatch.setattr(server_mod.store, "upsert_status", fail)
    reply = await api.post("/api/v1/status", json={"source": "s", "tags": [], "metrics": {}})
    assert _code(reply, 500) == "internal_error"
    assert "hunter2" not in reply.text and "hunter2" in caplog.text


async def test_who_gets_in(connect: Any, key: str, store: PostgresStore) -> None:
    async with connect() as client:
        assert (await client.get("/api/v1/briefing")).status_code == 401
    async with connect("awareness_000000000000_nope") as client:
        assert (await client.get("/api/v1/briefing")).status_code == 401
    async with connect(key, mount="/secret/") as client:
        assert (await client.get("/api/v1/briefing")).status_code == 404
        assert (await client.get("/secret/api/v1/briefing")).status_code == 200
        assert (await client.get("/secret/mcp")).text == "mcp"
    async with connect(key, REST_ENABLED=False) as client:
        assert (await client.get("/api/v1/briefing")).text == "mcp"
    with pytest.raises(ValueError, match="AWARENESS_AUTH_REQUIRED"):
        connect(AUTH_REQUIRED=False)


async def test_a_caller_that_hangs_up() -> None:
    """Nothing runs, and nothing is sent to nobody."""
    replies: list[Any] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    async def send(message: Any) -> None:
        replies.append(message)

    async def call_tool(name: str, arguments: dict[str, Any]) -> None:
        raise AssertionError(name)

    app = rest.make_app(PlainTextResponse("mcp"), call_tool, server_mod._schema_of)
    headers = [(b"content-type", b"application/json")]
    scope = {"type": "http", "method": "POST", "path": "/api/v1/notes", "headers": headers}
    await app({**scope, "query_string": b""}, receive, send)
    assert replies == []


@pytest.mark.parametrize("mount", ["", "/secret"])
async def test_the_server_runs_with_the_api(
    connect: Any, key: str, monkeypatch: pytest.MonkeyPatch, mount: str
) -> None:
    """The app that the real server gets, not one put together here."""
    connect(key, mount)
    monkeypatch.setattr(server_mod, "TRANSPORT", "streamable-http")
    with patch("uvicorn.Config") as config, patch("anyio.run"):
        server_mod._run()
    transport = httpx2.ASGITransport(app=config.call_args.args[0])
    headers = {"Authorization": f"Bearer {key}"}
    async with httpx2.AsyncClient(transport=transport, base_url=URL, headers=headers) as client:
        assert (await client.get(f"{mount}/api/v1/briefing")).status_code == 200
        assert _code(await client.get(f"{mount}/api/v1/nope"), 404) == "not_found"


def test_every_address_has_a_tool() -> None:
    for methods in rest.ROUTES.values():
        for tool in methods.values():
            assert server_mod.mcp._tool_manager.get_tool(tool) is not None


async def test_reading_what_is_saved(api: httpx2.AsyncClient) -> None:
    for name, tags in (("one", ["a"]), ("two", ["a", "b"]), ("three", ["b"])):
        note = {"source": name, "tags": tags, "description": name}
        assert (await api.post("/api/v1/notes", json=note)).status_code == 200
    other = {"source": "s", "tags": [], "description": "four", "learned_from": "claude.ai"}
    assert (await api.post("/api/v1/notes", json=other)).status_code == 200

    async def found(query: str) -> list[str]:
        reply = await api.get(f"/api/v1/knowledge?{query}")
        assert reply.status_code == 200, reply.text
        assert set(reply.json()) == set(rest.Listed.model_fields)
        return [entry["source"] for entry in reply.json()["entries"]]

    # Whoever saved them: what a POST adds by itself would be a filter here. "test" is the
    # notice about the key.
    assert await found("") == ["s", "three", "two", "one", "test"]
    assert await found("tags=a") == ["two", "one"]
    assert await found("tags=a&tags=b") == ["two"]
    assert await found("learned_from=claude.ai") == ["s"]
    assert await found("limit=1&offset=1&include_expired=true") == ["three"]
    assert _code(await api.get("/api/v1/knowledge?limit=1&limit=2"), 400) == "invalid_parameter"
    assert _code(await api.get("/api/v1/knowledge?tag=a"), 400) == "invalid_parameter"


async def test_reading_reminders(api: httpx2.AsyncClient) -> None:
    for goal, tags in (("milk", ["shop"]), ("call", [])):
        body = {"source": "s", "tags": tags, "goal": goal}
        assert (await api.post("/api/v1/reminders", json=body)).status_code == 200
    reply = (await api.get("/api/v1/reminders?state=pending&tags=shop")).json()
    assert [entry["data"]["goal"] for entry in reply["entries"]] == ["milk"]
    assert _code(await api.get("/api/v1/reminders?limit=x"), 400) == "invalid_parameter"


@pytest.mark.parametrize("mount", ["", "/secret"])
async def test_the_description_is_open_to_anyone(connect: Any, mount: str) -> None:
    async with connect(mount=mount) as client:
        for address in rest.PUBLIC_PATHS:
            reply = await client.get(mount + address)
            assert reply.status_code == 200, address
        description = (await client.get(f"{mount}/openapi.json")).json()
        assert description.get("servers") == ([{"url": mount}] if mount else None)
        for address in ("/mcp", "/api/v1/briefing", "/docs/", "/docs/x", "/api-docs/", "/openapi"):
            assert (await client.get(mount + address)).status_code == 401, address
        if mount:
            assert (await client.get("/docs")).status_code == 404
    async with connect(REST_ENABLED=False) as client:
        assert (await client.get("/docs")).status_code == 401


async def test_the_pages_load_nothing_from_elsewhere(connect: Any) -> None:
    async with connect() as client:
        for page in ("/docs", "/redoc"):
            reply = await client.get(page)
            policy = reply.headers["content-security-policy"]
            assert "default-src 'none'" in policy and "http" not in policy
            loaded = re.findall(r'(?:src|href|spec-url)="([^"]+)"', reply.text)
            assert loaded and all(f"/{file}" in rest.PUBLIC_PATHS for file in loaded)
        plain = await client.get("/api-docs/start.js", headers={"Accept-Encoding": "identity"})
        small = await client.get("/api-docs/start.js", headers={"Accept-Encoding": "gzip"})
        assert "content-encoding" not in plain.headers and plain.text == small.text
        assert small.headers["content-encoding"] == "gzip"
    for name, checksum in FILES.items():
        assert hashlib.sha256((rest._PAGES / name).read_bytes()).hexdigest() == checksum, name


def test_the_description_in_the_repo_is_current() -> None:
    file = Path(__file__).parent.parent / "docs" / "openapi.json"
    made = rest.described(server_mod._schema_of)
    assert file.read_text(encoding="utf-8") == made, (
        "The REST API's description changed. If that's meant, run:"
        " uv run python scripts/write-openapi.py"
    )
    # Every field that's explained is one that some tool has.
    used = {
        name
        for methods in rest.ROUTES.values()
        for tool in methods.values()
        for field in server_mod._schema_of(tool)["properties"]
        for name in (field, f"{tool}.{field}")
    }
    assert set(rest._FIELDS) <= used


async def test_the_examples_work(api: httpx2.AsyncClient) -> None:
    for address, methods in rest.ROUTES.items():
        if "POST" in methods:
            example = rest._CALLS[methods["POST"]][2]
            reply = await api.post(f"/api/v1/{address}", json=example)
            assert reply.status_code == 200, reply.text


async def test_mcp_sessions_work_next_to_the_api(
    connect: Any, key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The MCP endpoint has to be started, and nothing does that for a mounted app."""
    connect(key)
    monkeypatch.setattr(server_mod, "TRANSPORT", "streamable-http")
    with patch("uvicorn.Config") as config, patch("anyio.run"):
        server_mod._run()
    app = config.call_args.args[0]
    inside: Any = app
    while not hasattr(inside, "router"):
        inside = inside.app
    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json, text/event-stream",
    }
    hello = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    }
    transport = httpx2.ASGITransport(app=app)
    async with (
        inside.router.lifespan_context(inside),
        httpx2.AsyncClient(transport=transport, base_url=URL, headers=headers) as client,
    ):
        reply = await client.post("/mcp", json=hello)
        assert reply.status_code == 200, reply.text
        assert "mcp-awareness" in reply.text and reply.headers["mcp-session-id"]
        assert (await client.get("/api/v1/briefing")).status_code == 200
