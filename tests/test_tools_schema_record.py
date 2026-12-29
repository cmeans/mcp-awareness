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

"""Integration tests for schema/record MCP tool handlers.

Uses testcontainers Postgres + direct tool-function calls via the server's
_owner_id / store accessors (both monkeypatched for tests).
"""

from __future__ import annotations

import asyncio
import json
import threading
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from mcp_awareness import bounded_check
from mcp_awareness.schema import EntryType

TEST_OWNER = "test-owner"


@pytest.fixture
def configured_server(store, monkeypatch):
    """Wire the MCPServer server-module helpers to the testcontainers store and owner."""
    import mcp_awareness.server as srv

    monkeypatch.setattr(srv, "store", store)
    monkeypatch.setattr(srv, "_owner_id", lambda: TEST_OWNER)
    yield srv


def _parse_tool_error(excinfo):
    """Parse the structured JSON envelope from a ToolError."""
    return json.loads(str(excinfo.value))


@pytest.mark.anyio
async def test_register_schema_happy_path(configured_server):
    from mcp_awareness.tools import register_schema

    response = await register_schema(
        source="test",
        tags=["schema"],
        description="test schema",
        family="schema:test-thing",
        version="1.0.0",
        schema={"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
    )
    body = json.loads(response)
    assert body["status"] == "ok"
    assert body["logical_key"] == "schema:test-thing:1.0.0"
    assert "id" in body


@pytest.mark.anyio
async def test_register_schema_rejects_invalid_schema(configured_server):
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import register_schema

    with pytest.raises(ToolError) as excinfo:
        await register_schema(
            source="test",
            tags=[],
            description="bad schema",
            family="schema:bad",
            version="1.0.0",
            schema={"type": "strng"},  # typo — not a valid JSON Schema type
        )
    err = _parse_tool_error(excinfo)["error"]
    assert err["code"] == "invalid_schema"


@pytest.mark.anyio
async def test_register_schema_rejects_duplicate_family_version(configured_server):
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import register_schema

    await register_schema(
        source="test",
        tags=[],
        description="v1",
        family="schema:dup",
        version="1.0.0",
        schema={"type": "object"},
    )
    with pytest.raises(ToolError) as excinfo:
        await register_schema(
            source="test",
            tags=[],
            description="v1 again",
            family="schema:dup",
            version="1.0.0",
            schema={"type": "object"},
        )
    err = _parse_tool_error(excinfo)["error"]
    assert err["code"] == "schema_already_exists"
    # Structured extras — callers can locate the existing entry without parsing
    # the human-readable message. Matches design-doc error-code table.
    assert err["logical_key"] == "schema:dup:1.0.0"
    assert err["existing_id"]  # non-empty; first-register's entry id


@pytest.mark.anyio
async def test_register_schema_reraises_non_unique_exception(configured_server, monkeypatch):
    """register_schema re-raises generic exceptions that are not unique violations."""
    import mcp_awareness.server as srv
    from mcp_awareness.tools import register_schema

    original_add = srv.store.add

    def _fake_add(owner_id, entry):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(srv.store, "add", _fake_add)

    with pytest.raises(RuntimeError, match="connection refused"):
        await register_schema(
            source="test",
            tags=[],
            description="non-unique exception test",
            family="schema:reraise",
            version="1.0.0",
            schema={"type": "object"},
        )

    monkeypatch.setattr(srv.store, "add", original_add)


@pytest.mark.anyio
async def test_create_record_validate_raises_unexpected_error(configured_server, monkeypatch):
    """create_record reports validation_error if the check raises unexpectedly."""
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import create_record, register_schema

    await register_schema(
        source="test",
        tags=[],
        description="s",
        family="schema:except",
        version="1.0.0",
        schema={"type": "object"},
    )

    monkeypatch.setattr(
        bounded_check,
        "check_record_content",
        AsyncMock(side_effect=RuntimeError("internal jsonschema error")),
    )

    with pytest.raises(ToolError) as excinfo:
        await create_record(
            source="test",
            tags=[],
            description="error case",
            logical_key="except-rec",
            schema_ref="schema:except",
            schema_version="1.0.0",
            content={},
        )
    err = json.loads(str(excinfo.value))["error"]
    assert err["code"] == "validation_error"
    assert "internal jsonschema error" in err["message"]


@pytest.mark.anyio
async def test_register_schema_rejects_empty_family(configured_server):
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import register_schema

    with pytest.raises(ToolError) as excinfo:
        await register_schema(
            source="test",
            tags=[],
            description="bad",
            family="",
            version="1.0.0",
            schema={"type": "object"},
        )
    err = _parse_tool_error(excinfo)["error"]
    assert err["code"] == "invalid_parameter"


@pytest.mark.anyio
async def test_register_schema_rejects_empty_version(configured_server):
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import register_schema

    with pytest.raises(ToolError) as excinfo:
        await register_schema(
            source="test",
            tags=[],
            description="bad",
            family="schema:test",
            version="",
            schema={"type": "object"},
        )
    err = _parse_tool_error(excinfo)["error"]
    assert err["code"] == "invalid_parameter"


@pytest.mark.anyio
async def test_create_record_happy_path(configured_server):
    from mcp_awareness.tools import create_record, register_schema

    await register_schema(
        source="test",
        tags=[],
        description="s",
        family="schema:thing",
        version="1.0.0",
        schema={"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
    )
    response = await create_record(
        source="test",
        tags=[],
        description="a thing",
        logical_key="thing-one",
        schema_ref="schema:thing",
        schema_version="1.0.0",
        content={"name": "widget"},
    )
    body = json.loads(response)
    assert body["status"] == "ok"
    assert body["action"] == "created"
    assert "id" in body


@pytest.mark.anyio
async def test_create_record_rejects_unknown_schema(configured_server):
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import create_record

    with pytest.raises(ToolError) as excinfo:
        await create_record(
            source="test",
            tags=[],
            description="orphan",
            logical_key="thing-one",
            schema_ref="schema:does-not-exist",
            schema_version="1.0.0",
            content={"name": "widget"},
        )
    err = json.loads(str(excinfo.value))["error"]
    assert err["code"] == "schema_not_found"
    assert err["searched_owners"] == [TEST_OWNER, "_system"]


@pytest.mark.anyio
async def test_create_record_surfaces_validation_errors(configured_server):
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import create_record, register_schema

    await register_schema(
        source="test",
        tags=[],
        description="s",
        family="schema:person",
        version="1.0.0",
        schema={
            "type": "object",
            "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
            "required": ["name"],
        },
    )
    with pytest.raises(ToolError) as excinfo:
        await create_record(
            source="test",
            tags=[],
            description="bad person",
            logical_key="p1",
            schema_ref="schema:person",
            schema_version="1.0.0",
            content={"age": "thirty"},
        )
    err = json.loads(str(excinfo.value))["error"]
    assert err["code"] == "validation_failed"
    validators = {ve["validator"] for ve in err["validation_errors"]}
    assert "required" in validators
    assert "type" in validators


@pytest.mark.anyio
async def test_create_record_upsert_on_same_logical_key(configured_server):
    from mcp_awareness.tools import create_record, register_schema

    await register_schema(
        source="test",
        tags=[],
        description="s",
        family="schema:thing",
        version="1.0.0",
        schema={"type": "object"},
    )
    r1 = json.loads(
        await create_record(
            source="test",
            tags=[],
            description="v1",
            logical_key="thing-one",
            schema_ref="schema:thing",
            schema_version="1.0.0",
            content={"v": 1},
        )
    )
    assert r1["action"] == "created"
    r2 = json.loads(
        await create_record(
            source="test",
            tags=[],
            description="v2",
            logical_key="thing-one",
            schema_ref="schema:thing",
            schema_version="1.0.0",
            content={"v": 2},
        )
    )
    assert r2["action"] == "updated"
    assert r2["id"] == r1["id"]


@pytest.mark.anyio
async def test_create_record_uses_system_schema_fallback(configured_server, store):
    """A record can reference a schema owned by _system, not the caller."""
    from mcp_awareness.schema import Entry, make_id, now_utc
    from mcp_awareness.tools import create_record

    # Seed _system schema directly via store (not via tool — tool writes caller's owner)
    store.add(
        "_system",
        Entry(
            id=make_id(),
            type=EntryType.SCHEMA,
            source="system",
            tags=["system"],
            created=now_utc(),
            expires=None,
            data={
                "family": "schema:system-thing",
                "version": "1.0.0",
                "schema": {"type": "object"},
                "description": "system-seeded",
                "learned_from": "cli-bootstrap",
            },
            logical_key="schema:system-thing:1.0.0",
        ),
    )

    response = await create_record(
        source="test",
        tags=[],
        description="mine",
        logical_key="mine-1",
        schema_ref="schema:system-thing",
        schema_version="1.0.0",
        content={"any": "thing"},
    )
    body = json.loads(response)
    assert body["status"] == "ok"
    assert body["action"] == "created"


@pytest.mark.anyio
async def test_update_entry_rejects_schema_update(configured_server):
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import register_schema, update_entry

    resp = json.loads(
        await register_schema(
            source="test",
            tags=[],
            description="s",
            family="schema:thing",
            version="1.0.0",
            schema={"type": "object"},
        )
    )
    with pytest.raises(ToolError) as excinfo:
        await update_entry(entry_id=resp["id"], description="new desc")
    err = json.loads(str(excinfo.value))["error"]
    assert err["code"] == "schema_immutable"


@pytest.mark.anyio
async def test_update_entry_record_content_revalidates_valid(configured_server):
    from mcp_awareness.tools import create_record, register_schema, update_entry

    await register_schema(
        source="test",
        tags=[],
        description="s",
        family="schema:thing",
        version="1.0.0",
        schema={"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
    )
    r = json.loads(
        await create_record(
            source="test",
            tags=[],
            description="r",
            logical_key="r1",
            schema_ref="schema:thing",
            schema_version="1.0.0",
            content={"name": "good"},
        )
    )
    # Valid content update — passes re-validation
    await update_entry(entry_id=r["id"], content={"name": "still-good"})
    # Content shape must remain native JSON (dict), not a JSON-encoded string —
    # matches the create path so downstream consumers see a stable wire shape.
    stored = configured_server.store.get_entry_by_id(TEST_OWNER, r["id"])
    assert stored is not None
    assert stored.data["content"] == {"name": "still-good"}
    assert isinstance(stored.data["content"], dict)


@pytest.mark.anyio
async def test_update_entry_record_preserves_primitive_content_shape(configured_server):
    """Primitive (int/array) record content must also keep native JSON shape after update."""
    from mcp_awareness.tools import create_record, register_schema, update_entry

    await register_schema(
        source="test",
        tags=[],
        description="s",
        family="schema:counter",
        version="1.0.0",
        schema={"type": "integer"},
    )
    r = json.loads(
        await create_record(
            source="test",
            tags=[],
            description="c",
            logical_key="c1",
            schema_ref="schema:counter",
            schema_version="1.0.0",
            content=42,
        )
    )
    await update_entry(entry_id=r["id"], content=99)
    stored = configured_server.store.get_entry_by_id(TEST_OWNER, r["id"])
    assert stored is not None
    assert stored.data["content"] == 99
    assert isinstance(stored.data["content"], int)


async def _record(schema: dict, content: object) -> str:
    """Register a schema and create a record with it. Returns the record's id."""
    from mcp_awareness.tools import create_record, register_schema

    await register_schema(
        source="test", tags=[], description="s", family="schema:x", version="1.0.0", schema=schema
    )
    created = await create_record(
        source="test",
        tags=[],
        description="r",
        logical_key="r1",
        schema_ref="schema:x",
        schema_version="1.0.0",
        content=content,
    )
    return json.loads(created)["id"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "text", ["plain words", "", "42", "null", "NaN", "1e400", '"quoted"', '{"a": 1}']
)
async def test_update_entry_record_takes_text(configured_server, text):
    """A record whose schema wants text can be updated with any text (#461)."""
    from mcp_awareness.tools import update_entry

    record_id = await _record({"type": "string"}, "before")
    await update_entry(entry_id=record_id, content=text)
    stored = configured_server.store.get_entry_by_id(TEST_OWNER, record_id)
    assert stored.data["content"] == text


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("schema", "before", "text", "after"),
    [
        ({"type": "object"}, {"a": 0}, '{"a": 1}', {"a": 1}),
        ({"type": "number"}, 1, "2.5", 2.5),
        ({"enum": ["on", "off"]}, "on", '"off"', "off"),
        ({}, 1, "42", "42"),  # any type fits, so the text stays text, as in create_record
    ],
    ids=["object", "number", "enum", "any"],
)
async def test_update_entry_record_json_as_text(configured_server, schema, before, text, after):
    """Text the schema doesn't take is read as JSON."""
    from mcp_awareness.tools import update_entry

    record_id = await _record(schema, before)
    await update_entry(entry_id=record_id, content=text)
    stored = configured_server.store.get_entry_by_id(TEST_OWNER, record_id)
    assert stored.data["content"] == after


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("schema", "before", "text", "reason"),
    [
        ({"type": "string", "pattern": "^[0-9]{5}$"}, "12345", "1234", "does not match"),
        ({"type": "number", "maximum": 10}, 1, "42", "maximum"),
    ],
)
async def test_update_entry_record_error_names_the_problem(
    configured_server, schema, before, text, reason
):
    """The error is about the value, not about how the text was read."""
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import update_entry

    record_id = await _record(schema, before)
    with pytest.raises(ToolError) as excinfo:
        await update_entry(entry_id=record_id, content=text)
    errors = json.loads(str(excinfo.value))["error"]["validation_errors"]
    assert [reason in e["message"] for e in errors] == [True]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("schema", "before", "text"),
    [
        ({"type": "object"}, {"a": 0}, "not json"),
        ({"type": "object"}, {"a": 0}, '{"a": '),
        ({"type": "object"}, {"a": 0}, "[" * 200_000),
        ({"type": "number"}, 1, "NaN"),
        ({"type": "number"}, 1, "1e400"),
    ],
    ids=["words", "cut-off", "too-deep", "nan", "infinite"],
)
async def test_update_entry_record_text_that_does_not_fit(configured_server, schema, before, text):
    """Text that isn't JSON gets the usual validation error, not an unstructured one (#461)."""
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import update_entry

    record_id = await _record(schema, before)
    with pytest.raises(ToolError) as excinfo:
        await update_entry(entry_id=record_id, content=text)
    err = json.loads(str(excinfo.value))["error"]
    assert err["code"] == "validation_failed"
    stored = configured_server.store.get_entry_by_id(TEST_OWNER, record_id)
    assert stored.data["content"] == before


@pytest.mark.anyio
async def test_update_entry_record_content_rejects_invalid(configured_server):
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import create_record, register_schema, update_entry

    await register_schema(
        source="test",
        tags=[],
        description="s",
        family="schema:thing",
        version="1.0.0",
        schema={"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
    )
    r = json.loads(
        await create_record(
            source="test",
            tags=[],
            description="r",
            logical_key="r1",
            schema_ref="schema:thing",
            schema_version="1.0.0",
            content={"name": "good"},
        )
    )
    with pytest.raises(ToolError) as excinfo:
        await update_entry(entry_id=r["id"], content={"name": 123})
    err = json.loads(str(excinfo.value))["error"]
    assert err["code"] == "validation_failed"


@pytest.mark.anyio
async def test_update_entry_record_non_content_skips_revalidation(configured_server):
    from mcp_awareness.tools import create_record, register_schema, update_entry

    await register_schema(
        source="test",
        tags=[],
        description="s",
        family="schema:thing",
        version="1.0.0",
        schema={"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
    )
    r = json.loads(
        await create_record(
            source="test",
            tags=[],
            description="orig",
            logical_key="r1",
            schema_ref="schema:thing",
            schema_version="1.0.0",
            content={"name": "good"},
        )
    )
    # Description-only update skips re-validation
    await update_entry(entry_id=r["id"], description="updated desc")


@pytest.mark.anyio
async def test_delete_entry_schema_with_no_records_succeeds(configured_server):
    from mcp_awareness.tools import delete_entry, register_schema

    resp = json.loads(
        await register_schema(
            source="test",
            tags=[],
            description="s",
            family="schema:thing",
            version="1.0.0",
            schema={"type": "object"},
        )
    )
    # No records → soft-delete succeeds
    await delete_entry(entry_id=resp["id"])
    # Verify soft-deleted: find_schema returns None
    assert configured_server.store.find_schema(TEST_OWNER, "schema:thing:1.0.0") is None


@pytest.mark.anyio
async def test_delete_entry_schema_with_records_rejected(configured_server):
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import create_record, delete_entry, register_schema

    resp = json.loads(
        await register_schema(
            source="test",
            tags=[],
            description="s",
            family="schema:thing",
            version="1.0.0",
            schema={"type": "object"},
        )
    )
    await create_record(
        source="test",
        tags=[],
        description="r",
        logical_key="r1",
        schema_ref="schema:thing",
        schema_version="1.0.0",
        content={},
    )
    with pytest.raises(ToolError) as excinfo:
        await delete_entry(entry_id=resp["id"])
    err = json.loads(str(excinfo.value))["error"]
    assert err["code"] == "schema_in_use"
    assert len(err["referencing_records"]) == 1
    assert err["total_count"] == 1


@pytest.mark.anyio
async def test_delete_entry_schema_allowed_after_records_deleted(configured_server):
    from mcp_awareness.tools import create_record, delete_entry, register_schema

    schema_resp = json.loads(
        await register_schema(
            source="test",
            tags=[],
            description="s",
            family="schema:thing",
            version="1.0.0",
            schema={"type": "object"},
        )
    )
    record_resp = json.loads(
        await create_record(
            source="test",
            tags=[],
            description="r",
            logical_key="r1",
            schema_ref="schema:thing",
            schema_version="1.0.0",
            content={},
        )
    )
    # Soft-delete the record first
    await delete_entry(entry_id=record_resp["id"])
    # Now schema delete succeeds
    await delete_entry(entry_id=schema_resp["id"])


@pytest.mark.anyio
async def test_cross_owner_schema_invisible(configured_server, store, monkeypatch):
    """Owner A registers a schema; Owner B cannot resolve it."""
    from mcp.server.mcpserver.exceptions import ToolError

    import mcp_awareness.server as srv
    from mcp_awareness.tools import create_record, register_schema

    # Owner A (default TEST_OWNER) registers a schema
    await register_schema(
        source="test",
        tags=[],
        description="A's schema",
        family="schema:mine",
        version="1.0.0",
        schema={"type": "object"},
    )

    # Switch to Owner B by re-patching the _owner_id accessor
    monkeypatch.setattr(srv, "_owner_id", lambda: "other-owner")
    with pytest.raises(ToolError) as excinfo:
        await create_record(
            source="test",
            tags=[],
            description="B's attempt",
            logical_key="r-b",
            schema_ref="schema:mine",
            schema_version="1.0.0",
            content={},
        )
    err = json.loads(str(excinfo.value))["error"]
    assert err["code"] == "schema_not_found"


@pytest.mark.anyio
async def test_both_owners_see_system_schema(configured_server, store, monkeypatch):
    """Both A and B can use a _system schema."""
    import mcp_awareness.server as srv
    from mcp_awareness.schema import Entry, make_id, now_utc
    from mcp_awareness.tools import create_record

    # Seed _system schema directly
    store.add(
        "_system",
        Entry(
            id=make_id(),
            type=EntryType.SCHEMA,
            source="system",
            tags=["system"],
            created=now_utc(),
            expires=None,
            data={
                "family": "schema:shared",
                "version": "1.0.0",
                "schema": {"type": "object"},
                "description": "shared",
                "learned_from": "cli-bootstrap",
            },
            logical_key="schema:shared:1.0.0",
        ),
    )

    # A creates a record against _system schema
    a_resp = json.loads(
        await create_record(
            source="test",
            tags=[],
            description="A's record",
            logical_key="rec-a",
            schema_ref="schema:shared",
            schema_version="1.0.0",
            content={"who": "alice"},
        )
    )
    assert a_resp["status"] == "ok"

    # Switch to Owner B
    monkeypatch.setattr(srv, "_owner_id", lambda: "bob")
    b_resp = json.loads(
        await create_record(
            source="test",
            tags=[],
            description="B's record",
            logical_key="rec-b",
            schema_ref="schema:shared",
            schema_version="1.0.0",
            content={"who": "bob"},
        )
    )
    assert b_resp["status"] == "ok"


@pytest.mark.anyio
async def test_caller_schema_overrides_system(configured_server, store, monkeypatch):
    """When both _system and caller have the same logical_key, caller's version wins."""

    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.schema import Entry, make_id, now_utc
    from mcp_awareness.tools import create_record, register_schema

    # _system schema allows integer only
    store.add(
        "_system",
        Entry(
            id=make_id(),
            type=EntryType.SCHEMA,
            source="system",
            tags=["system"],
            created=now_utc(),
            expires=None,
            data={
                "family": "schema:override",
                "version": "1.0.0",
                "schema": {"type": "integer"},
                "description": "system strict",
                "learned_from": "cli-bootstrap",
            },
            logical_key="schema:override:1.0.0",
        ),
    )

    # Caller schema allows string only — overrides _system
    await register_schema(
        source="test",
        tags=[],
        description="caller's permissive",
        family="schema:override",
        version="1.0.0",
        schema={"type": "string"},
    )

    # Caller's record with a STRING should pass (caller's schema wins)
    resp = json.loads(
        await create_record(
            source="test",
            tags=[],
            description="caller-wins",
            logical_key="rec-override",
            schema_ref="schema:override",
            schema_version="1.0.0",
            content="string-value",
        )
    )
    assert resp["status"] == "ok"

    # Caller's record with an INTEGER should FAIL (caller's schema says string only)
    with pytest.raises(ToolError) as excinfo:
        await create_record(
            source="test",
            tags=[],
            description="wrong-type",
            logical_key="rec-override-2",
            schema_ref="schema:override",
            schema_version="1.0.0",
            content=42,
        )
    err = json.loads(str(excinfo.value))["error"]
    assert err["code"] == "validation_failed"


@pytest.mark.anyio
async def test_create_record_validation_truncation(configured_server, monkeypatch):
    """When the check returns a truncated list, create_record reports truncation."""
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import create_record, register_schema

    await register_schema(
        source="test",
        tags=[],
        description="s",
        family="schema:trunc",
        version="1.0.0",
        schema={"type": "object"},
    )

    fake_errors = [
        {"path": f"$.f{i}", "message": "err", "validator": "type", "schema_path": "/type"}
        for i in range(50)
    ] + [{"truncated": True, "total_errors": 99}]

    monkeypatch.setattr(bounded_check, "check_record_content", AsyncMock(return_value=fake_errors))

    with pytest.raises(ToolError) as excinfo:
        await create_record(
            source="test",
            tags=[],
            description="truncated errors test",
            logical_key="trunc-rec",
            schema_ref="schema:trunc",
            schema_version="1.0.0",
            content={},
        )
    err = json.loads(str(excinfo.value))["error"]
    assert err["code"] == "validation_failed"
    assert err["truncated"] is True
    assert err["total_errors"] == 99


@pytest.mark.anyio
async def test_update_entry_record_schema_gone(configured_server, store):
    """update_entry re-validation returns schema_not_found if schema was deleted."""
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import create_record, register_schema, update_entry

    schema_resp = json.loads(
        await register_schema(
            source="test",
            tags=[],
            description="s",
            family="schema:gone",
            version="1.0.0",
            schema={"type": "object", "properties": {"name": {"type": "string"}}},
        )
    )
    record_resp = json.loads(
        await create_record(
            source="test",
            tags=[],
            description="r",
            logical_key="r-gone",
            schema_ref="schema:gone",
            schema_version="1.0.0",
            content={"name": "ok"},
        )
    )

    # Soft-delete the schema directly via store (bypasses the referencing-records guard)
    store.soft_delete_by_id(TEST_OWNER, schema_resp["id"])

    # Now updating the record's content should fail with schema_not_found
    with pytest.raises(ToolError) as excinfo:
        await update_entry(entry_id=record_resp["id"], content={"name": "updated"})
    err = json.loads(str(excinfo.value))["error"]
    assert err["code"] == "schema_not_found"


@pytest.mark.anyio
async def test_update_entry_record_revalidation_truncation(configured_server, monkeypatch):
    """update_entry re-validation reports truncation when many errors are returned."""
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import create_record, register_schema, update_entry

    await register_schema(
        source="test",
        tags=[],
        description="s",
        family="schema:trunc2",
        version="1.0.0",
        schema={"type": "object"},
    )
    record_resp = json.loads(
        await create_record(
            source="test",
            tags=[],
            description="r",
            logical_key="r-trunc2",
            schema_ref="schema:trunc2",
            schema_version="1.0.0",
            content={},
        )
    )

    fake_errors = [
        {"path": f"$.f{i}", "message": "err", "validator": "type", "schema_path": "/type"}
        for i in range(50)
    ] + [{"truncated": True, "total_errors": 77}]

    monkeypatch.setattr(bounded_check, "check_record_content", AsyncMock(return_value=fake_errors))

    with pytest.raises(ToolError) as excinfo:
        await update_entry(entry_id=record_resp["id"], content={"bad": "data"})
    err = json.loads(str(excinfo.value))["error"]
    assert err["code"] == "validation_failed"
    assert err["truncated"] is True
    assert err["total_errors"] == 77


async def _register_two_versions(family: str = "schema:agent") -> tuple[str, str]:
    """Register family:0.1.0 (any object) and family:0.2.0 (requires `since`).

    Returns the two schema entry ids.
    """
    from mcp_awareness.tools import register_schema

    v1 = json.loads(
        await register_schema(
            source="test",
            tags=[],
            description="v1",
            family=family,
            version="0.1.0",
            schema={"type": "object"},
        )
    )
    v2 = json.loads(
        await register_schema(
            source="test",
            tags=[],
            description="v2",
            family=family,
            version="0.2.0",
            schema={
                "type": "object",
                "properties": {"since": {"type": "string", "pattern": "^[0-9]{4}-"}},
                "required": ["since"],
            },
        )
    )
    return v1["id"], v2["id"]


async def _upsert_agent(version: str, content: Any, description: str = "agent") -> dict[str, Any]:
    from mcp_awareness.tools import create_record

    return cast(
        dict[str, Any],
        json.loads(
            await create_record(
                source="test",
                tags=["agent"],
                description=description,
                logical_key="agent:test",
                schema_ref="schema:agent",
                schema_version=version,
                content=content,
            )
        ),
    )


@pytest.mark.anyio
async def test_create_record_upsert_stores_requested_schema_version(configured_server, store):
    """#422: an upsert naming a newer version stores that version and logs the change."""
    await _register_two_versions()
    r1 = await _upsert_agent("0.1.0", {"status": "idle"})
    r2 = await _upsert_agent("0.2.0", {"status": "busy", "since": "2026-11-13T00:00:00Z"})
    assert r2 == {"status": "ok", "id": r1["id"], "action": "updated"}

    saved = store.get_entry_by_id(TEST_OWNER, r1["id"])
    assert saved.data["schema_ref"] == "schema:agent"
    assert saved.data["schema_version"] == "0.2.0"
    assert saved.data["content"] == {"status": "busy", "since": "2026-11-13T00:00:00Z"}
    changed = saved.data["changelog"][-1]["changed"]
    assert changed["schema_version"] == "0.1.0"
    assert changed["content"] == {"status": "idle"}
    assert "schema_ref" not in changed


@pytest.mark.anyio
async def test_create_record_upsert_version_only_change_is_stored(configured_server, store):
    """Changing only the version (same content and description) still updates the record."""
    await _register_two_versions()
    content = {"since": "2026-11-13T00:00:00Z"}
    r1 = await _upsert_agent("0.1.0", content)
    r2 = await _upsert_agent("0.2.0", content)
    assert r2["action"] == "updated"

    saved = store.get_entry_by_id(TEST_OWNER, r1["id"])
    assert saved.data["schema_version"] == "0.2.0"
    assert saved.updated is not None
    assert saved.data["changelog"] == [
        {"updated": saved.data["changelog"][0]["updated"], "changed": {"schema_version": "0.1.0"}}
    ]


@pytest.mark.anyio
async def test_create_record_upsert_same_version_leaves_changelog_alone(configured_server, store):
    """Re-sending identical content and version is a no-op, as before."""
    await _register_two_versions()
    r1 = await _upsert_agent("0.1.0", {"status": "idle"})
    await _upsert_agent("0.1.0", {"status": "idle"})
    saved = store.get_entry_by_id(TEST_OWNER, r1["id"])
    assert saved.data["schema_version"] == "0.1.0"
    assert "changelog" not in saved.data


@pytest.mark.anyio
async def test_create_record_upsert_to_lower_version(configured_server, store):
    """Moving to a lower registered version is allowed when the content validates."""
    await _register_two_versions()
    r1 = await _upsert_agent("0.2.0", {"since": "2026-11-13T00:00:00Z"})
    await _upsert_agent("0.1.0", {"status": "idle"})
    saved = store.get_entry_by_id(TEST_OWNER, r1["id"])
    assert saved.data["schema_version"] == "0.1.0"
    assert saved.data["changelog"][-1]["changed"]["schema_version"] == "0.2.0"


@pytest.mark.anyio
async def test_create_record_upsert_invalid_for_new_version_keeps_old(configured_server, store):
    """Content that fails the requested version is rejected and the record is untouched."""
    from mcp.server.mcpserver.exceptions import ToolError

    await _register_two_versions()
    r1 = await _upsert_agent("0.1.0", {"status": "idle"})
    with pytest.raises(ToolError) as excinfo:
        await _upsert_agent("0.2.0", {"since": "soon"})
    assert _parse_tool_error(excinfo)["error"]["code"] == "validation_failed"
    saved = store.get_entry_by_id(TEST_OWNER, r1["id"])
    assert saved.data["schema_version"] == "0.1.0"
    assert saved.data["content"] == {"status": "idle"}


@pytest.mark.anyio
async def test_create_record_upsert_rejects_schema_ref_change(configured_server, store):
    """An upsert can't move a record to a different schema family."""
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import create_record, register_schema

    await _register_two_versions()
    await register_schema(
        source="test",
        tags=[],
        description="other",
        family="schema:other",
        version="0.1.0",
        schema={"type": "object"},
    )
    r1 = await _upsert_agent("0.1.0", {"status": "idle"})
    with pytest.raises(ToolError) as excinfo:
        await create_record(
            source="test",
            tags=["agent"],
            description="agent",
            logical_key="agent:test",
            schema_ref="schema:other",
            schema_version="0.1.0",
            content={"status": "busy"},
        )
    err = _parse_tool_error(excinfo)["error"]
    assert err["code"] == "schema_ref_mismatch"
    assert err["retryable"] is False
    assert err["entry_id"] == r1["id"]
    assert err["schema_ref"] == "schema:agent"
    assert err["requested_schema_ref"] == "schema:other"

    saved = store.get_entry_by_id(TEST_OWNER, r1["id"])
    assert saved.data["schema_ref"] == "schema:agent"
    assert saved.data["content"] == {"status": "idle"}
    assert "changelog" not in saved.data


@pytest.mark.anyio
async def test_old_schema_deletable_after_records_upgraded(configured_server):
    """After the only record moves to 0.2.0, 0.1.0 can be deleted and 0.2.0 can't."""
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import delete_entry

    v1_id, v2_id = await _register_two_versions()
    r1 = await _upsert_agent("0.1.0", {"status": "idle"})
    await _upsert_agent("0.2.0", {"since": "2026-11-13T00:00:00Z"})

    with pytest.raises(ToolError) as excinfo:
        await delete_entry(entry_id=v2_id)
    err = _parse_tool_error(excinfo)["error"]
    assert err["code"] == "schema_in_use"
    assert err["referencing_records"] == [r1["id"]]

    body = json.loads(await delete_entry(entry_id=v1_id))
    assert body["status"] == "acknowledged"
    assert configured_server.store.get_entry_by_id(TEST_OWNER, v1_id) is None


@pytest.mark.anyio
async def test_remember_upsert_adds_content_note_lacked(configured_server, store):
    """#502: content added by a later remember is saved, not just reported as updated."""
    from mcp_awareness.tools import remember

    r1 = json.loads(
        await remember(source="test", tags=[], description="d", logical_key="note:absent")
    )
    r2 = json.loads(
        await remember(
            source="test",
            tags=[],
            description="d",
            content="NEW CONTENT",
            logical_key="note:absent",
        )
    )
    assert r2 == {"status": "ok", "id": r1["id"], "action": "updated"}

    saved = store.get_entry_by_id(TEST_OWNER, r1["id"])
    assert saved.data["content"] == "NEW CONTENT"
    assert saved.data["content_type"] == "text/plain"
    assert saved.data["changelog"][-1]["changed"] == {"content": None, "content_type": None}


@pytest.mark.anyio
async def test_remember_onto_record_key_is_refused(configured_server, store):
    """#460: remember can't overwrite a record that shares its source and logical_key."""
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import remember

    await _register_two_versions()
    r1 = await _upsert_agent("0.1.0", {"status": "idle"})
    with pytest.raises(ToolError) as excinfo:
        await remember(
            source="test",
            tags=["agent"],
            description="agent",
            content="plain text",
            logical_key="agent:test",
        )
    err = _parse_tool_error(excinfo)["error"]
    assert err["code"] == "type_mismatch"
    assert err["retryable"] is False
    assert err["entry_id"] == r1["id"]
    assert err["entry_type"] == "record"
    assert err["requested_type"] == "note"
    assert "create_record" in err["message"]

    saved = store.get_entry_by_id(TEST_OWNER, r1["id"])
    assert saved.type == EntryType.RECORD
    assert saved.data["content"] == {"status": "idle"}
    assert "changelog" not in saved.data


@pytest.mark.anyio
async def test_create_record_onto_note_key_is_refused(configured_server, store):
    """#460: create_record can't overwrite a note that shares its source and logical_key."""
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import remember

    await _register_two_versions()
    n1 = json.loads(
        await remember(
            source="test",
            tags=["agent"],
            description="note",
            content="text",
            logical_key="agent:test",
        )
    )
    with pytest.raises(ToolError) as excinfo:
        await _upsert_agent("0.1.0", {"status": "idle"})
    err = _parse_tool_error(excinfo)["error"]
    assert err["code"] == "type_mismatch"
    assert err["retryable"] is False
    assert err["entry_id"] == n1["id"]
    assert err["entry_type"] == "note"
    assert err["requested_type"] == "record"
    assert "remember" in err["message"]

    saved = store.get_entry_by_id(TEST_OWNER, n1["id"])
    assert saved.type == EntryType.NOTE
    assert saved.data["content"] == "text"
    assert "schema_ref" not in saved.data
    assert "changelog" not in saved.data


@pytest.mark.anyio
async def test_remember_onto_schema_key_is_refused(configured_server, store):
    """#460: remember can't overwrite a schema's description through its logical_key."""
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import remember

    v1_id, _ = await _register_two_versions()
    with pytest.raises(ToolError) as excinfo:
        await remember(
            source="test", tags=[], description="hijack", logical_key="schema:agent:0.1.0"
        )
    err = _parse_tool_error(excinfo)["error"]
    assert err["code"] == "type_mismatch"
    assert err["entry_id"] == v1_id
    assert err["entry_type"] == "schema"
    assert err["requested_type"] == "note"
    assert err["message"].endswith("can't overwrite it; use a different logical_key")

    saved = store.get_entry_by_id(TEST_OWNER, v1_id)
    assert saved.type == EntryType.SCHEMA
    assert saved.data["description"] == "v1"


# ---------------------------------------------------------------------------
# Finding structured data (#304)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_get_stats_lists_schemas_with_record_counts(configured_server, store):
    from mcp_awareness.schema import Entry, make_id, now_utc
    from mcp_awareness.tools import create_record, delete_entry, get_stats

    assert json.loads(await get_stats())["schemas"] == []

    def add_schema(owner: str, family: str, version: str) -> None:
        store.add(
            owner,
            Entry(
                id=make_id(),
                type=EntryType.SCHEMA,
                source="s",
                tags=[],
                created=now_utc(),
                expires=None,
                data={"family": family, "version": version, "schema": {}},
                logical_key=f"{family}:{version}",
            ),
        )

    await _register_two_versions()  # schema:agent 0.1.0 and 0.2.0
    add_schema("_system", "schema:agent", "0.1.0")  # the owner has it too: listed once
    add_schema("_system", "schema:shared", "1")
    add_schema("someone-else", "schema:theirs", "1")
    ids = []
    try:
        for key in ("a", "b", "c"):
            reply = await create_record(
                source="test",
                tags=[],
                description="r",
                logical_key=key,
                schema_ref="schema:shared",
                schema_version="1",
                content={"name": "x"},
            )
            ids.append(json.loads(reply)["id"])
        await delete_entry(entry_id=ids[0])  # trashed records don't count
        stats = json.loads(await get_stats())
        # Another owner's records of a shared schema aren't counted, nor their schemas.
        theirs = store.get_stats("someone-else")["schemas"]
    finally:
        store.clear("someone-else")
    assert stats["schemas"] == [
        {"family": "schema:shared", "version": "1", "record_count": 2},
        {"family": "schema:agent", "version": "0.1.0", "record_count": 0},
        {"family": "schema:agent", "version": "0.2.0", "record_count": 0},
    ]
    assert theirs == [
        {"family": "schema:agent", "version": "0.1.0", "record_count": 0},
        {"family": "schema:shared", "version": "1", "record_count": 0},
        {"family": "schema:theirs", "version": "1", "record_count": 0},
    ]


@pytest.mark.anyio
async def test_get_stats_leaves_out_a_deleted_schema(configured_server):
    from mcp_awareness.tools import delete_entry, get_stats

    v1_id, _ = await _register_two_versions()
    await delete_entry(entry_id=v1_id)
    schemas = json.loads(await get_stats())["schemas"]
    assert [(s["family"], s["version"]) for s in schemas] == [("schema:agent", "0.2.0")]


@pytest.mark.anyio
async def test_get_stats_lists_records_whose_schema_is_gone(configured_server):
    """A bulk delete takes a schema that records still use; they stay findable."""
    from mcp_awareness.tools import create_record, delete_entry, get_stats

    await _register_two_versions()  # source "test"
    await create_record(
        source="records",
        tags=[],
        description="r",
        logical_key="r1",
        schema_ref="schema:agent",
        schema_version="0.1.0",
        content={},
    )
    await delete_entry(source="test", confirm=True)
    assert json.loads(await get_stats())["schemas"] == [
        {"family": "schema:agent", "version": "0.1.0", "record_count": 1}
    ]


def test_get_knowledge_describes_every_entry_type():
    """An agent only asks for the types the description names."""
    from mcp_awareness.tools import get_knowledge

    for entry_type in EntryType:
        assert f"'{entry_type.value}'" in (get_knowledge.__doc__ or "")


@pytest.mark.anyio
async def test_get_knowledge_returns_structured_data_only_when_asked(configured_server):
    """What the description says: without entry_type, four types; any other by name."""
    from mcp_awareness import tools

    await _register_two_versions()
    await tools.create_record(
        source="test",
        tags=[],
        description="r",
        logical_key="r1",
        schema_ref="schema:agent",
        schema_version="0.1.0",
        content={"name": "x"},
    )
    await tools.remember(source="test", tags=[], description="note")
    await tools.learn_pattern(source="test", tags=[], description="pattern")
    await tools.add_context(source="test", tags=[], description="context")
    await tools.set_preference(key="k", value="v")
    await tools.remind(goal="goal", source="test", tags=[])
    await tools.report_status(source="test", tags=[], metrics={})
    await tools.suppress_alert(source="test")
    await tools.report_alert(
        source="test",
        tags=[],
        alert_id="a",
        level="warning",
        alert_type="threshold",
        message="m",
    )

    async def types(**filters: Any) -> set[str]:
        reply = json.loads(await tools.get_knowledge(**filters))
        return {e["type"] for e in reply["entries"]}

    assert await types() == {"note", "pattern", "context", "preference"}
    for entry_type in EntryType:
        assert await types(entry_type=entry_type.value) == {entry_type.value}


# ------------------------------------------------------------------
# Deleting a schema while a record is written against it (#465)
# ------------------------------------------------------------------


async def _register_thing() -> str:
    from mcp_awareness.tools import register_schema

    created = await register_schema(
        source="test",
        tags=[],
        description="s",
        family="schema:thing",
        version="1.0.0",
        schema={"type": "object"},
    )
    return json.loads(created)["id"]


async def _create_thing() -> str:
    from mcp_awareness.tools import create_record

    return await create_record(
        source="test",
        tags=[],
        description="r",
        logical_key="r1",
        schema_ref="schema:thing",
        schema_version="1.0.0",
        content={},
    )


@pytest.mark.anyio
async def test_record_is_refused_if_its_schema_was_just_deleted(configured_server, monkeypatch):
    from mcp.server.mcpserver.exceptions import ToolError

    store = configured_server.store
    schema_id = await _register_thing()

    async def delete_after_validating(owner_id, schema_body, content):
        assert store.soft_delete_schema(TEST_OWNER, schema_id, "schema:thing:1.0.0")
        return []

    monkeypatch.setattr("mcp_awareness.bounded_check.check_record_content", delete_after_validating)
    with pytest.raises(ToolError) as excinfo:
        await _create_thing()
    error = json.loads(str(excinfo.value))["error"]
    assert (error["code"], error["retryable"]) == ("schema_not_found", True)
    assert store.get_entries(TEST_OWNER, entry_type=EntryType.RECORD) == []


@pytest.mark.anyio
async def test_record_waits_for_its_schema_being_deleted(configured_server, monkeypatch):
    """The save starts once the delete has counted the records, and is refused."""
    from mcp.server.mcpserver.exceptions import ToolError

    store = configured_server.store
    schema_id = await _register_thing()
    outcome: list[object] = []

    def save() -> None:
        try:
            outcome.append(asyncio.run(_create_thing()))
        except ToolError as exc:
            outcome.append(json.loads(str(exc))["error"]["code"])

    saving = threading.Thread(target=save)
    trash_one = store._trash_one

    def save_then_trash(*args):
        saving.start()
        saving.join(timeout=1)
        assert saving.is_alive(), "the record didn't wait for the delete"
        return trash_one(*args)

    monkeypatch.setattr(store, "_trash_one", save_then_trash)
    assert store.soft_delete_schema(TEST_OWNER, schema_id, "schema:thing:1.0.0")
    saving.join(timeout=10)
    assert outcome == ["schema_not_found"]
    assert store.get_entries(TEST_OWNER, entry_type=EntryType.RECORD) == []


@pytest.mark.anyio
async def test_schema_delete_waits_for_a_record_being_saved(configured_server, monkeypatch):
    """The delete starts once the record's schema check has passed, and is refused."""
    from mcp_awareness import postgres_store
    from mcp_awareness.validation import SchemaInUseError

    store = configured_server.store
    schema_id = await _register_thing()
    outcome: list[object] = []

    def delete() -> None:
        try:
            outcome.append(store.soft_delete_schema(TEST_OWNER, schema_id, "schema:thing:1.0.0"))
        except SchemaInUseError as exc:
            outcome.append(exc)

    deleting = threading.Thread(target=delete)
    load_sql = postgres_store._load_sql

    def load_and_delete(name: str) -> str:
        if name == "upsert_by_logical_key":  # the record's insert, after its schema check
            deleting.start()
            deleting.join(timeout=1)
            assert deleting.is_alive(), "the delete didn't wait for the record"
        return load_sql(name)

    monkeypatch.setattr(postgres_store, "_load_sql", load_and_delete)
    await _create_thing()
    deleting.join(timeout=10)
    assert [type(o) for o in outcome] == [SchemaInUseError]
    assert store.find_schema(TEST_OWNER, "schema:thing:1.0.0") is not None


@pytest.mark.anyio
async def test_records_are_saved_side_by_side(configured_server, monkeypatch):
    """Two records of one schema don't wait for each other."""
    store = configured_server.store
    await _register_thing()
    with store._pool.connection() as conn, conn.transaction():
        from mcp_awareness.postgres_store import _schema_lock_key

        conn.execute(
            "SELECT pg_advisory_xact_lock_shared(%s)", (_schema_lock_key("schema:thing:1.0.0"),)
        )
        saving = threading.Thread(target=lambda: asyncio.run(_create_thing()))
        saving.start()
        saving.join(timeout=10)
        assert not saving.is_alive()


_REFERS_ELSEWHERE = {"$ref": "https://schemas.example/other.json"}


@pytest.mark.anyio
async def test_register_schema_refuses_a_reference_to_elsewhere(configured_server, store):
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import register_schema

    with pytest.raises(ToolError) as excinfo:
        await register_schema(
            source="test",
            tags=[],
            description="refers elsewhere",
            family="thing",
            version="1",
            schema={"properties": {"a": _REFERS_ELSEWHERE}},
        )
    err = _parse_tool_error(excinfo)["error"]
    assert err["code"] == "invalid_schema"
    assert "schemas.example/other.json" in err["message"]
    assert "$defs" in err["message"]
    assert store.find_schema(TEST_OWNER, "thing:1") is None


@pytest.mark.anyio
@pytest.mark.parametrize("content", [{"a": 1}, '{"a": 1}'], ids=["object", "JSON as text"])
async def test_stored_schema_that_refers_elsewhere(configured_server, store, monkeypatch, content):
    """A schema stored by an older version gives a clear error, and nothing is saved."""
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import create_record, register_schema, update_entry

    async def register(version, schema):
        await register_schema(
            source="test",
            tags=[],
            description="thing",
            family="thing",
            version=version,
            schema=schema,
        )

    async def create(version):
        return await create_record(
            source="test",
            tags=[],
            description="a thing",
            logical_key="thing-one",
            schema_ref="thing",
            schema_version=version,
            content={"b": 1},
        )

    with monkeypatch.context() as m:
        m.setattr(bounded_check, "check_schema_body", AsyncMock())
        # A record without "a" doesn't reach the reference.
        await register("1", {"type": "object", "properties": {"a": _REFERS_ELSEWHERE}})
        await register("2", _REFERS_ELSEWHERE)
    entry_id = json.loads(await create("1"))["id"]

    with pytest.raises(ToolError) as excinfo:
        await create("2")
    err = _parse_tool_error(excinfo)["error"]
    assert (err["code"], err["schema_ref"], err["schema_version"]) == (
        "invalid_schema",
        "thing",
        "2",
    )

    with pytest.raises(ToolError) as excinfo:
        await update_entry(entry_id=entry_id, content=content)
    err = _parse_tool_error(excinfo)["error"]
    assert (err["code"], err["schema_ref"], err["schema_version"]) == (
        "invalid_schema",
        "thing",
        "1",
    )
    assert "Register a new version" in err["message"]
    assert store.get_entry_by_id(TEST_OWNER, entry_id).data["content"] == {"b": 1}


@pytest.mark.anyio
async def test_update_entry_reports_an_unexpected_validation_error(configured_server, monkeypatch):
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import create_record, register_schema, update_entry

    await register_schema(
        source="test", tags=[], description="any", family="any", version="1", schema={}
    )
    created = await create_record(
        source="test",
        tags=[],
        description="one",
        logical_key="one",
        schema_ref="any",
        schema_version="1",
        content={"b": 1},
    )

    monkeypatch.setattr(
        bounded_check, "check_record_content", AsyncMock(side_effect=RuntimeError("too deep"))
    )
    with pytest.raises(ToolError) as excinfo:
        await update_entry(entry_id=json.loads(created)["id"], content={"b": 2})
    assert _parse_tool_error(excinfo)["error"]["code"] == "validation_error"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("raised", "code", "retryable"),
    [
        (bounded_check.CheckLimitError("The check took too long."), "check_limit_exceeded", False),
        (bounded_check.ChecksBusyError("Busy."), "unavailable", True),
    ],
)
async def test_an_unfinished_check_saves_nothing(
    configured_server, monkeypatch, raised, code, retryable
):
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import register_schema, update_entry

    await _register_thing()
    record_id = json.loads(await _create_thing())["id"]
    before = configured_server.store.get_entry_by_id(TEST_OWNER, record_id)
    for name in ("check_record_content", "check_schema_body"):
        monkeypatch.setattr(bounded_check, name, AsyncMock(side_effect=raised))

    for call in (
        _create_thing(),
        update_entry(entry_id=record_id, content={"b": 2}),
        register_schema(
            source="test", tags=[], description="s", family="slow", version="1", schema={}
        ),
    ):
        with pytest.raises(ToolError) as excinfo:
            await call
        error = json.loads(str(excinfo.value))["error"]
        assert (error["code"], error["retryable"]) == (code, retryable)
    assert configured_server.store.get_entry_by_id(TEST_OWNER, record_id) == before
    assert configured_server.store.find_schema(TEST_OWNER, "slow:1") is None


@pytest.mark.anyio
async def test_update_is_refused_if_the_record_changed_version_during_the_check(
    configured_server, monkeypatch
):
    from mcp.server.mcpserver.exceptions import ToolError

    from mcp_awareness.tools import create_record, register_schema, update_entry

    await _register_thing()
    record_id = json.loads(await _create_thing())["id"]
    await register_schema(
        source="test",
        tags=[],
        description="s",
        family="schema:thing",
        version="2.0.0",
        schema={"required": ["new"]},
    )
    check = bounded_check.check_record_content

    async def move_during_the_check(owner_id, schema_body, content):
        monkeypatch.setattr(bounded_check, "check_record_content", check)
        await create_record(
            source="test",
            tags=[],
            description="r",
            logical_key="r1",
            schema_ref="schema:thing",
            schema_version="2.0.0",
            content={"new": 1},
        )
        return await check(owner_id, schema_body, content)

    monkeypatch.setattr(bounded_check, "check_record_content", move_during_the_check)
    with pytest.raises(ToolError) as excinfo:
        await update_entry(entry_id=record_id, content={"old": 1})
    error = json.loads(str(excinfo.value))["error"]
    assert (error["code"], error["retryable"]) == ("conflict", True)
    saved = configured_server.store.get_entry_by_id(TEST_OWNER, record_id)
    assert saved.data["content"] == {"new": 1}


@pytest.mark.anyio
async def test_register_schema_reports_a_check_that_failed(configured_server, monkeypatch):
    from mcp.server.mcpserver.exceptions import ToolError

    monkeypatch.setattr(
        bounded_check, "check_schema_body", AsyncMock(side_effect=RuntimeError("broken"))
    )
    with pytest.raises(ToolError) as excinfo:
        await _register_thing()
    assert _parse_tool_error(excinfo)["error"]["code"] == "validation_error"
