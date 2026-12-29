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

"""Tests for src/mcp_awareness/validation.py."""

from __future__ import annotations

import time

import jsonschema
import pytest
from jsonschema import Draft202012Validator

from mcp_awareness.validation import (
    SchemaInUseError,
    SchemaReferenceError,
    compose_schema_logical_key,
    resolve_schema,
    validate_record_content,
    validate_schema_body,
)

_PERSON_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "age": {"type": "integer", "minimum": 0},
    },
    "required": ["name"],
}


def test_compose_schema_logical_key_basic():
    assert (
        compose_schema_logical_key("schema:edge-manifest", "1.0.0") == "schema:edge-manifest:1.0.0"
    )


def test_compose_schema_logical_key_no_prefix():
    assert compose_schema_logical_key("tag-taxonomy", "0.1.0") == "tag-taxonomy:0.1.0"


def test_validate_schema_body_accepts_valid_object_schema():
    schema = {
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "required": ["name"],
    }
    validate_schema_body(schema)  # must not raise


def test_validate_schema_body_rejects_bad_type():
    schema = {"type": "strng"}  # typo: 'strng' is not a valid JSON Schema type
    with pytest.raises(jsonschema.exceptions.SchemaError):
        validate_schema_body(schema)


def test_validate_schema_body_accepts_empty_object():
    # Empty schema matches anything — valid per spec
    validate_schema_body({})


def test_validate_schema_body_rejects_non_dict():
    # Schemas must be objects; bare arrays fail meta-schema
    with pytest.raises(jsonschema.exceptions.SchemaError):
        validate_schema_body([{"type": "string"}])  # type: ignore[arg-type]


def test_validate_record_content_valid_returns_empty_list():
    assert validate_record_content(_PERSON_SCHEMA, {"name": "Alice", "age": 30}) == []


def test_validate_record_content_surfaces_missing_required():
    errors = validate_record_content(_PERSON_SCHEMA, {"age": 30})
    assert len(errors) == 1
    assert errors[0]["validator"] == "required"
    assert "name" in errors[0]["message"]


def test_validate_record_content_surfaces_all_errors():
    # Missing 'name' AND age is wrong type
    errors = validate_record_content(_PERSON_SCHEMA, {"age": "thirty"})
    assert len(errors) == 2
    validators = {e["validator"] for e in errors}
    assert validators == {"required", "type"}


def test_validate_record_content_is_sorted_by_path():
    schema = {
        "type": "object",
        "properties": {
            "a": {"type": "integer"},
            "b": {"type": "integer"},
            "c": {"type": "integer"},
        },
    }
    errors = validate_record_content(schema, {"a": "x", "b": "y", "c": "z"})
    paths = [e["path"] for e in errors]
    assert paths == sorted(paths)


def test_validate_record_content_accepts_primitive_schema():
    schema = {"type": "integer"}
    assert validate_record_content(schema, 42) == []
    errors = validate_record_content(schema, "abc")
    assert len(errors) == 1
    assert errors[0]["validator"] == "type"


def test_validate_record_content_array_schema_with_index_paths():
    schema = {"type": "array", "items": {"type": "integer"}}
    errors = validate_record_content(schema, [1, "two", 3, "four"])
    assert len(errors) == 2
    # Array indices should appear in paths
    paths = [e["path"] for e in errors]
    assert any("1" in p for p in paths)
    assert any("3" in p for p in paths)


def test_validate_record_content_truncates_at_50():
    schema = {
        "type": "array",
        "items": {"type": "integer"},
    }
    # 60 wrong-type items — all fail
    result = validate_record_content(schema, ["x"] * 60)
    assert isinstance(result, list)
    # Truncation is carried via a special sentinel entry at the end
    assert len(result) == 51  # 50 errors + 1 truncation marker
    assert result[-1]["truncated"] is True
    assert result[-1]["total_errors"] == 60


class _StubStore:
    """Minimal Store-like stub for validation unit tests.

    Records calls to find_schema and returns pre-configured results keyed by
    (owner_id, logical_key). Only needs to implement find_schema; other Store
    methods are never called by resolve_schema.
    """

    def __init__(self):
        self._results: dict[tuple[str, str], object] = {}
        self.calls: list[tuple[str, str]] = []

    def set(self, owner_id: str, logical_key: str, result):
        self._results[(owner_id, logical_key)] = result

    def find_schema(self, owner_id, logical_key):
        self.calls.append((owner_id, logical_key))
        return self._results.get((owner_id, logical_key))


def test_resolve_schema_delegates_to_find_schema():
    stub = _StubStore()
    sentinel = object()
    stub.set("alice", "s:test:1.0.0", sentinel)
    result = resolve_schema(stub, "alice", "s:test", "1.0.0")
    assert result is sentinel


def test_resolve_schema_returns_none_when_missing():
    stub = _StubStore()
    assert resolve_schema(stub, "alice", "s:nope", "1.0.0") is None


def test_resolve_schema_composes_logical_key_correctly():
    """Confirms family+version are composed via compose_schema_logical_key."""
    stub = _StubStore()
    resolve_schema(stub, "alice", "schema:edge-manifest", "2.3.4")
    assert stub.calls == [("alice", "schema:edge-manifest:2.3.4")]


def test_schema_in_use_error_has_readable_message():
    err = SchemaInUseError(total_count=5, referencing_records=["a", "b"])
    assert "5" in str(err)


_OUTSIDE = "https://schemas.example/other.json"

SELF_CONTAINED = {
    "defs": {"$defs": {"a": {"type": "string"}}, "$ref": "#/$defs/a"},
    "anchor": {"$defs": {"a": {"$anchor": "foo", "type": "string"}}, "$ref": "#foo"},
    "embedded $id": {
        "$id": "https://schemas.example/root",
        "$defs": {"a": {"$id": "/sub", "type": "string"}},
        "$ref": "/sub",
    },
    "recursive": {"type": ["object", "string"], "additionalProperties": {"$ref": "#"}},
    "dynamic": {
        "$dynamicAnchor": "node",
        "type": ["object", "string"],
        "additionalProperties": {"$dynamicRef": "#node"},
    },
    "property named $ref": {"properties": {"$ref": {"type": "string"}}},
    "$ref in plain data": {"examples": [{"$ref": _OUTSIDE}]},
    "boolean": True,
    "nested embedded $ids": {
        "$id": "https://schemas.example/root",
        "$defs": {
            "a": {
                "$id": "/sub/",
                "$defs": {"x": {"$anchor": "q", "type": "string"}},
                "$ref": "#q",
            }
        },
        "$ref": "/sub/",
    },
    "part in draft-07": {
        "properties": {
            "a": {
                "$schema": "http://json-schema.org/draft-07/schema#",
                "dependencies": {"x": {"type": "object"}, "y": ["z"]},
            }
        }
    },
    "part in draft-03": {
        "properties": {
            "a": {
                "$schema": "http://json-schema.org/draft-03/schema#",
                "extends": {"type": "string"},
            }
        }
    },
}

NOT_SELF_CONTAINED = {
    "outside": {"$ref": _OUTSIDE},
    "relative to $id": {"$id": "https://schemas.example/root", "$ref": "other.json"},
    "$dynamicRef": {"$dynamicRef": f"{_OUTSIDE}#node"},
    "in $defs": {"$defs": {"a": {"$ref": _OUTSIDE}}, "$ref": "#/$defs/a"},
    "under not": {"not": {"$ref": _OUTSIDE}},
    "nothing there": {"$ref": "#/$defs/missing"},
    "no such anchor": {"$ref": "#nope"},
}

# Refused at registration, but a record check fails on them in other ways.
UNUSABLE = {
    "malformed": {"$ref": "http://[x"},
    "malformed, with $id": {"$id": "https://schemas.example/root", "$ref": "http://[x"},
    "not an index": {"allOf": [{}], "$ref": "#/allOf/x"},
    "into a number": {"minProperties": 1, "$ref": "#/minProperties/x"},
    "a list, not a schema": {"required": ["a"], "$ref": "#/required"},
}


@pytest.mark.parametrize("schema", SELF_CONTAINED.values(), ids=SELF_CONTAINED)
def test_self_contained_schema_is_accepted(schema):
    validate_schema_body(schema)
    assert validate_record_content(schema, "text") == []


def test_schema_can_refer_to_the_meta_schema():
    schema = {"$ref": "https://json-schema.org/draft/2020-12/schema"}
    validate_schema_body(schema)
    assert validate_record_content(schema, {"type": "string"}) == []
    assert validate_record_content(schema, {"type": "strng"}) != []


@pytest.mark.parametrize(
    "schema",
    [*NOT_SELF_CONTAINED.values(), *UNUSABLE.values()],
    ids=[*NOT_SELF_CONTAINED, *UNUSABLE],
)
def test_schema_that_refers_elsewhere_is_refused(schema):
    with pytest.raises(jsonschema.exceptions.SchemaError, match="must contain everything"):
        validate_schema_body(schema)


@pytest.mark.parametrize("schema", NOT_SELF_CONTAINED.values(), ids=NOT_SELF_CONTAINED)
def test_stored_schema_that_refers_elsewhere_is_reported(schema):
    """Versions before the check in register_schema stored such schemas."""
    with pytest.raises(SchemaReferenceError, match="must contain everything"):
        validate_record_content(schema, "text")


def test_reference_reached_only_through_an_unknown_keyword():
    """Registration can't see that it's a schema, so checking a record reports it."""
    schema = {"x-parts": {"a": {"$ref": _OUTSIDE}}, "$ref": "#/x-parts/a"}
    validate_schema_body(schema)
    with pytest.raises(SchemaReferenceError):
        validate_record_content(schema, "text")


def test_malformed_id_is_refused():
    schema = {"$id": "https://schemas.example/r", "properties": {"a": {"$id": "http://[x"}}}
    with pytest.raises(jsonschema.exceptions.SchemaError, match=r"\$id 'http://\[x'"):
        validate_schema_body(schema)


@pytest.mark.parametrize("ref", ["#nope", "#/$defs/missing", "#no/anchor", _OUTSIDE])
def test_stored_schema_error_names_the_reference(ref):
    with pytest.raises(SchemaReferenceError) as excinfo:
        validate_record_content({"$id": "https://schemas.example/root", "$ref": ref}, "text")
    assert f"The reference '{ref}' doesn't point" in str(excinfo.value)


def test_records_are_checked_against_the_bundled_schemas(monkeypatch):
    from jsonschema.validators import SPECIFICATIONS

    from mcp_awareness import validation

    registries = []
    original = validation.Draft202012Validator

    def _validator(schema, **kwargs):
        registries.append(kwargs.get("registry"))
        return original(schema, **kwargs)

    monkeypatch.setattr(validation, "Draft202012Validator", _validator)
    validate_record_content({"type": "string"}, "text")
    assert registries == [SPECIFICATIONS]


def test_many_anchors_are_checked_quickly():
    """The check goes through the schema once, not once per anchor (6 s for these)."""
    names = [f"a{i}" for i in range(1000)]
    schema = {
        "$defs": {n: {"$anchor": n, "type": "string"} for n in names},
        "properties": {n: {"$ref": f"#{n}"} for n in names},
    }
    start = time.monotonic()
    validate_schema_body(schema)
    assert time.monotonic() - start < 3


@pytest.mark.parametrize("error", [MemoryError, SystemError])
@pytest.mark.parametrize("step", ["Registry.crawl", "Resolver.lookup"])
def test_running_out_of_memory_is_not_an_invalid_schema(monkeypatch, step, error):
    def fail(*args):
        raise error

    # check_schema comes first and looks up references too.
    monkeypatch.setattr(Draft202012Validator, "check_schema", lambda schema: None)
    monkeypatch.setattr(f"referencing._core.{step}", fail)
    with pytest.raises(error):
        validate_schema_body({"$ref": "#/$defs/a", "$defs": {"a": {}}})
