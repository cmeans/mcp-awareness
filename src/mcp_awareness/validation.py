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

"""Validation helpers for Schema and Record entry types.

Pure functions wrapping jsonschema Draft 2020-12 validation and schema
lookup with _system fallback. Kept out of the store layer so the Store
protocol stays swappable (no jsonschema import in store.py).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from mcp_awareness.schema import Entry

from jsonschema import Draft202012Validator, ValidationError


def compose_schema_logical_key(family: str, version: str) -> str:
    """Derive the canonical logical_key for a schema entry.

    Single source of truth for the family+version → logical_key format.
    Used by register_schema on write and by resolve_schema on lookup.
    """
    return f"{family}:{version}"


def validate_schema_body(schema: Any) -> None:
    """Validate a schema body against the JSON Schema Draft 2020-12 meta-schema.

    Raises jsonschema.exceptions.SchemaError on invalid schema. Callers at
    the MCP boundary translate this into a structured 'invalid_schema' error
    response; direct callers (CLI) format to stderr.
    """
    Draft202012Validator.check_schema(schema)


_MAX_VALIDATION_ERRORS = 50


def _flatten_error(err: ValidationError) -> dict[str, Any]:
    """Flatten a jsonschema ValidationError to a structured dict for the error envelope."""
    return {
        "path": err.json_path,
        "message": err.message,
        "validator": err.validator,
        "schema_path": "/" + "/".join(str(p) for p in err.schema_path),
    }


def validate_record_content(schema_body: dict[str, Any], content: Any) -> list[dict[str, Any]]:
    """Validate content against a schema body. Returns list of structured errors.

    Empty list means valid. List truncated at _MAX_VALIDATION_ERRORS; when
    truncated, final entry is {'truncated': True, 'total_errors': <n>}.
    """
    validator = Draft202012Validator(schema_body)
    all_errors = sorted(validator.iter_errors(content), key=lambda e: e.path)
    if len(all_errors) <= _MAX_VALIDATION_ERRORS:
        return [_flatten_error(e) for e in all_errors]
    kept = [_flatten_error(e) for e in all_errors[:_MAX_VALIDATION_ERRORS]]
    kept.append({"truncated": True, "total_errors": len(all_errors)})
    return kept


class _SchemaFinder(Protocol):
    """Minimal protocol for resolve_schema's store dependency."""

    def find_schema(self, owner_id: str, logical_key: str) -> Entry | None: ...


def resolve_schema(store: _SchemaFinder, owner_id: str, family: str, version: str) -> Entry | None:
    """Resolve a schema by family + version, preferring caller-owned.

    Delegates to Store.find_schema (which handles the _system fallback at
    the SQL level). Returns the schema Entry or None.
    """
    return store.find_schema(owner_id, compose_schema_logical_key(family, version))


class SchemaInUseError(Exception):
    """Raised when a schema cannot be deleted because records reference it.

    Callers at the MCP boundary translate this into a structured schema_in_use
    error response with the referencing_records list and total_count.
    """

    def __init__(self, total_count: int, referencing_records: list[str]):
        self.total_count = total_count
        self.referencing_records = referencing_records
        super().__init__(f"Cannot delete schema: {total_count} record(s) still reference it")


class SchemaRefMismatchError(Exception):
    """Raised when an upsert would move a record to a different schema family.

    A record's schema_ref is fixed once it is created; only its schema_version
    can change. Callers at the MCP boundary translate this into a structured
    schema_ref_mismatch error response.
    """

    def __init__(self, entry_id: str, schema_ref: str, requested_schema_ref: str):
        self.entry_id = entry_id
        self.schema_ref = schema_ref
        self.requested_schema_ref = requested_schema_ref
        super().__init__(
            f"Record {entry_id} uses schema {schema_ref}; it can't change to {requested_schema_ref}"
        )


class EntryTypeMismatchError(Exception):
    """Raised when an upsert by logical_key would overwrite an entry of another type.

    An entry's type is fixed once it is created: remember can't write into a
    record that shares its source and logical_key, and create_record can't
    write into a note. Callers at the MCP boundary translate this into a
    structured type_mismatch error response.
    """

    def __init__(self, entry_id: str, entry_type: str, requested_type: str):
        self.entry_id = entry_id
        self.entry_type = entry_type
        self.requested_type = requested_type
        super().__init__(
            f"Entry {entry_id} is a {entry_type}; an upsert can't change it to a {requested_type}"
        )


class _RefCounter(Protocol):
    """Minimal protocol for assert_schema_deletable's store dependency."""

    def count_records_referencing(
        self, owner_id: str, schema_logical_key: str
    ) -> tuple[int, list[str]]: ...


def assert_schema_deletable(store: _RefCounter, owner_id: str, schema_logical_key: str) -> None:
    """Raise SchemaInUseError if any non-deleted records reference this schema."""
    count, ids = store.count_records_referencing(owner_id, schema_logical_key)
    if count > 0:
        raise SchemaInUseError(total_count=count, referencing_records=ids)
