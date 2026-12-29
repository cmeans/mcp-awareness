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
from jsonschema.exceptions import SchemaError
from jsonschema.validators import SPECIFICATIONS
from referencing import Resource
from referencing.exceptions import (
    InvalidAnchor,
    NoSuchAnchor,
    PointerToNowhere,
    Unresolvable,
)
from referencing.jsonschema import DRAFT202012


def compose_schema_logical_key(family: str, version: str) -> str:
    """Derive the canonical logical_key for a schema entry.

    Single source of truth for the family+version → logical_key format.
    Used by register_schema on write and by resolve_schema on lookup.
    """
    return f"{family}:{version}"


def validate_schema_body(schema: Any) -> None:
    """Validate a schema body against the JSON Schema Draft 2020-12 meta-schema.

    Every $ref and $dynamicRef must also point to a schema inside this one, or to
    a standard meta-schema (drafts 3 to 2020-12).

    Raises jsonschema.exceptions.SchemaError on invalid schema. Callers at
    the MCP boundary translate this into a structured 'invalid_schema' error
    response; direct callers (CLI) format to stderr.
    """
    Draft202012Validator.check_schema(schema)
    root = DRAFT202012.create_resource(schema)
    uri = root.id() or ""
    registry = SPECIFICATIONS.with_resource(uri, root)
    # Index the anchors and embedded $ids once: otherwise each lookup of one
    # goes through the whole schema again. A part written for an older draft can make
    # that fail; pointers such as "#/$defs/x" still resolve without it.
    try:
        registry = registry.crawl()
    except (MemoryError, SystemError):  # says nothing about the schema
        raise
    except Exception:
        pass
    _check_references(root, registry.resolver(uri))


def _check_references(resource: Resource[Any], resolver: Any) -> None:
    """Raise SchemaError for the first reference in resource that isn't to a schema.

    Follows the schema's own structure, so a "$ref" inside plain data, such as a
    const or a property of that name, isn't taken for a reference.
    """
    contents = resource.contents
    if not isinstance(contents, dict):
        return
    for keyword in ("$ref", "$dynamicRef"):
        if keyword not in contents:
            continue
        try:
            target = resolver.lookup(contents[keyword]).contents
        except (MemoryError, SystemError):  # says nothing about the schema
            raise
        except Exception:  # referencing also lets ValueError, AttributeError, ... out
            target = None
        if not isinstance(target, (dict, bool)):
            raise SchemaError(_missing_reference(f"{keyword} {contents[keyword]!r}"))
    # Always 2020-12's structure, which is what check_schema has checked, even
    # where a part names an older draft in its own $schema.
    for sub_contents in DRAFT202012.subresources_of(contents):
        sub = DRAFT202012.create_resource(sub_contents)
        try:
            sub_resolver = resolver.in_subresource(sub)
        except ValueError:
            raise SchemaError(f"$id {sub.id()!r} isn't a valid address.") from None
        _check_references(sub, sub_resolver)


def _missing_reference(reference: str) -> str:
    return (
        f"{reference} doesn't point to a schema inside this one. A schema must contain"
        " everything it refers to: put the definition under $defs and refer to it as"
        " '#/$defs/<name>'."
    )


def _reference_text(e: Unresolvable) -> str:
    """The reference as the schema wrote it, as far as the error says."""
    cause = e.__cause__ or e
    if isinstance(cause, (NoSuchAnchor, InvalidAnchor)):
        return f"#{cause.anchor}"
    if isinstance(cause, PointerToNowhere):
        return f"#{cause.ref}"
    return str(e.ref)


class SchemaReferenceError(Exception):
    """Raised when a stored schema refers to something it doesn't contain.

    register_schema refuses such a schema, but older versions stored it. Callers
    at the MCP boundary translate this into a structured invalid_schema error.
    """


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

    Raises SchemaReferenceError if the schema refers to something it doesn't contain.
    """
    # SPECIFICATIONS holds the standard meta-schemas, so a schema can refer to them.
    validator = Draft202012Validator(schema_body, registry=SPECIFICATIONS)
    try:
        all_errors = sorted(validator.iter_errors(content), key=lambda e: e.path)
    except Unresolvable as e:
        raise SchemaReferenceError(
            _missing_reference(f"The reference {_reference_text(e)!r}")
        ) from None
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


class SchemaDeletedError(Exception):
    """Raised when a record's schema was deleted after its content was validated.

    Callers at the MCP boundary translate this into a structured
    schema_not_found error response.
    """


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


class SchemaVersionChangedError(Exception):
    """Raised when a record moved to another version of its schema before an update was saved.

    The new content was checked against the version it had. Callers at the MCP
    boundary translate this into a structured conflict error response.
    """

    def __init__(self, entry_id: str, schema_ref: str, schema_version: str):
        self.entry_id = entry_id
        self.schema_ref = schema_ref
        self.schema_version = schema_version
        super().__init__(f"Record {entry_id} now uses schema {schema_ref}:{schema_version}")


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
