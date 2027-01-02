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

"""Storage protocol for the awareness store.

Defines the Store protocol (interface) that all backends must satisfy.
The PostgresStore implementation lives in postgres_store.py.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal, NamedTuple, Protocol, TypeVar, runtime_checkable

from .codes import Refused
from .owners import Moved
from .schema import Entry, EntryType

T = TypeVar("T")

# How long soft-deleted entries remain recoverable before auto-purge
TRASH_RETENTION_DAYS = 30


class NotRestored(NamedTuple):
    """An entry that stays in the trash, and why.

    - logical_key_in_use: other_id is the entry that has its source and logical_key now.
    - replaced: other_id is the same alert, or the same preference, reported or set again.
    - schema_not_found: its schema, named by schema, was deleted; other_id is that one if
      it's in the trash.
    - suppression_ended: without its end date it would hide alerts for good."""

    entry_id: str
    reason: Literal["logical_key_in_use", "replaced", "schema_not_found", "suppression_ended"]
    other_id: str | None = None
    schema: str | None = None


class Restored(NamedTuple):
    """What restoring did: the IDs restored, those of them that lost an expiry date in
    the past, and the entries that stay in the trash."""

    ids: list[str]
    expiry_removed: list[str]
    not_restored: list[NotRestored]


class SearchHit(NamedTuple):
    """One search result. score is the fused RRF score, which only ranks hits;
    cosine is the raw similarity to 4 decimals, or None if the entry has no embedding;
    word_match is true if the full-text search found it (it has every word of the query)."""

    entry: Entry
    score: float
    cosine: float | None
    word_match: bool = False


class SearchResults(NamedTuple):
    """Search results, best first.

    best_cosine is the highest cosine among all the candidates the search ranked,
    including those past the limit; None if none has one. any_word_match is true if
    any candidate, past the limit included, is a word match."""

    hits: list[SearchHit]
    best_cosine: float | None = None
    any_word_match: bool = False


@runtime_checkable
class Store(Protocol):
    """Storage protocol — the contract that all backends must satisfy."""

    def add(self, owner_id: str, entry: Entry) -> Entry:
        """Store a new entry and return it."""
        ...

    def upsert_status(
        self, owner_id: str, source: str, tags: list[str], data: dict[str, Any]
    ) -> Entry:
        """Upsert a status entry for a source (one active status per source)."""
        ...

    def upsert_alert(
        self, owner_id: str, source: str, tags: list[str], alert_id: str, data: dict[str, Any]
    ) -> Entry:
        """Upsert an alert keyed by source + alert_id."""
        ...

    def get_alert(self, owner_id: str, source: str, alert_id: str) -> Entry | None:
        """The alert with this source and alert_id, open or resolved."""
        ...

    def upsert_preference(
        self, owner_id: str, key: str, scope: str, tags: list[str], data: dict[str, Any]
    ) -> Entry:
        """Upsert a preference keyed by key + scope."""
        ...

    def get_entries(
        self,
        owner_id: str,
        entry_type: EntryType | None = None,
        source: str | None = None,
        tags: list[str] | None = None,
        since: datetime | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> list[Entry]:
        """Query active entries with optional filters for type, source, tags, and time."""
        ...

    def get_sources(self, owner_id: str) -> list[str]:
        """Return all unique sources that have reported status."""
        ...

    def get_latest_status(self, owner_id: str, source: str) -> Entry | None:
        """Get the most recent active status entry for a source, or None."""
        ...

    def get_active_alerts(
        self,
        owner_id: str,
        source: str | None = None,
        since: datetime | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> list[Entry]:
        """Get non-expired alert entries, optionally filtered by source and time."""
        ...

    def get_active_suppressions(self, owner_id: str, source: str | None = None) -> list[Entry]:
        """Get non-expired suppression entries, optionally filtered by source."""
        ...

    def get_patterns(self, owner_id: str, source: str | None = None) -> list[Entry]:
        """Get all pattern entries, optionally filtered by source."""
        ...

    def get_all_statuses(self, owner_id: str) -> dict[str, Entry]:
        """Get latest status for every source. Returns {source: Entry}."""
        ...

    def get_all_active_alerts(self, owner_id: str) -> dict[str, list[Entry]]:
        """Get all non-resolved alerts grouped by source. Returns {source: [Entry]}."""
        ...

    def get_all_active_suppressions(self, owner_id: str) -> dict[str, list[Entry]]:
        """Get all active suppressions grouped by source.

        Includes global suppressions (empty source) under key ''.
        """
        ...

    def get_all_patterns(self, owner_id: str) -> dict[str, list[Entry]]:
        """Get all patterns grouped by source. Includes global (empty source) under key ''."""
        ...

    def count_active_suppressions(self, owner_id: str) -> int:
        """Return the count of non-expired suppression entries."""
        ...

    def get_knowledge(
        self,
        owner_id: str,
        tags: list[str] | None = None,
        include_history: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        source: str | None = None,
        entry_type: EntryType | None = None,
        learned_from: str | None = None,
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        language: str | None = None,
        limit: int | None = None,
        offset: int | None = None,
        include_expired: bool = False,
    ) -> list[Entry]:
        """Query knowledge entries (note, pattern, context, preference) with rich filtering.

        Expired entries are left out unless include_expired is set.
        """
        ...

    def get_entry_by_id(
        self, owner_id: str, entry_id: str, *, history: bool = True
    ) -> Entry | None:
        """Get a single active entry by ID, or None if not found or deleted.

        With its change history, unless *history* is false.
        """
        ...

    def get_entries_by_ids(self, owner_id: str, entry_ids: list[str]) -> list[Entry]:
        """Get multiple active entries by ID in a single query."""
        ...

    def get_entry_by_logical_key(
        self, owner_id: str, source: str, logical_key: str
    ) -> Entry | None:
        """Get the active entry with this source and logical_key."""
        ...

    def find_missing_ids(self, owner_id: str, entry_ids: list[str]) -> list[str]:
        """Return the IDs that are no entry of this owner. One in the trash is an entry."""
        ...

    def update_entry(
        self,
        owner_id: str,
        entry_id: str,
        updates: dict[str, Any],
        schema_version: str | None = None,
    ) -> Entry | None:
        """Update a note, pattern, context, preference, intention or record in place.

        Keeps the previous values in its history (None for a field that was absent).

        schema_version: for a record, the version its new content was validated
        against. Raises SchemaVersionChangedError if the record has moved since.
        """
        ...

    def upsert_by_logical_key(
        self,
        owner_id: str,
        source: str,
        logical_key: str,
        entry: Entry,
        schema_id: str | None = None,
    ) -> tuple[Entry, bool]:
        """Upsert by source + logical_key. Returns (entry, created).

        Changed fields are replaced and their old values kept in its
        history (None for a field the entry didn't have). For records, the
        schema_version is replaced like any other changed field; a different
        schema_ref raises SchemaRefMismatchError. An existing entry of another
        type raises EntryTypeMismatchError.

        schema_id: for a record, the schema entry its content was validated
        against. Raises SchemaDeletedError if it has been deleted since.
        """
        ...

    def get_stats(self, owner_id: str) -> dict[str, Any]:
        """Get entry counts by type, sources, total count, and schemas with record counts."""
        ...

    def get_tags(self, owner_id: str) -> list[dict[str, Any]]:
        """Get all tags in use with usage counts."""
        ...

    def soft_delete_schema(self, owner_id: str, entry_id: str, schema_logical_key: str) -> bool:
        """Soft-delete a schema that no record uses. Returns True if it was trashed.

        Raises SchemaInUseError if any live record references it. A record can't
        be written against the schema while this runs.
        """
        ...

    def soft_delete_by_id(self, owner_id: str, entry_id: str) -> bool:
        """Soft-delete a single entry. Returns True if an entry was trashed."""
        ...

    def soft_delete_by_tags(
        self,
        owner_id: str,
        tags: list[str],
        source: str | None = None,
        entry_type: EntryType | None = None,
    ) -> int:
        """Soft-delete all entries matching ALL given tags, and the source and type if given.

        Returns count trashed.
        """
        ...

    def soft_delete_by_source(
        self, owner_id: str, source: str, entry_type: EntryType | None = None
    ) -> int:
        """Soft-delete all entries for a source, optionally by type. Returns count trashed."""
        ...

    def get_deleted(
        self,
        owner_id: str,
        since: datetime | None = None,
        limit: int | None = None,
        offset: int | None = None,
        history: bool = False,
    ) -> list[Entry]:
        """Soft-deleted entries (the trash), ordered by deletion time.

        Without their change history, unless *history* is set.
        """
        ...

    def restore_by_id(self, owner_id: str, entry_id: str) -> Restored:
        """Restore a soft-deleted entry. All lists are empty if it isn't in the trash."""
        ...

    def restore_by_tags(self, owner_id: str, tags: list[str]) -> Restored:
        """Restore all soft-deleted entries matching ALL given tags."""
        ...

    # Read / action tracking

    def log_read(
        self,
        owner_id: str,
        entry_ids: list[str],
        tool_used: str,
        platform: str | None = None,
    ) -> None:
        """Record that entries were read. Fire-and-forget — failures are silent."""
        ...

    def get_key_owner(self, key_hash: str) -> tuple[str, str] | None:
        """The user a named key belongs to, or None if the key isn't active."""
        ...

    def log_tool_call(
        self,
        owner_id: str,
        tool: str,
        mode: str | None,
        platform: str | None = None,
        reply_characters: int | None = None,
    ) -> None:
        """Record one tool call. Fire-and-forget — failures are silent."""
        ...

    def get_tool_call_counts(self, owner_id: str, since: datetime) -> dict[str, dict[str, int]]:
        """Count an owner's tool calls since a time, per tool: list, full and other."""
        ...

    def get_caller_counts(self, owner_id: str, since: datetime) -> list[dict[str, Any]]:
        """Count an owner's tool calls since a time, per caller, most first."""
        ...

    def log_action(
        self,
        owner_id: str,
        entry_id: str,
        action: str,
        platform: str | None = None,
        detail: str | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Record an action taken on an entry. Returns the action record."""
        ...

    def get_reads(
        self,
        owner_id: str,
        entry_id: str | None = None,
        since: datetime | None = None,
        platform: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Query read-tracking records with optional filters."""
        ...

    def get_actions(
        self,
        owner_id: str,
        entry_id: str | None = None,
        since: datetime | None = None,
        platform: str | None = None,
        tags: list[str] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Query action records with optional filters."""
        ...

    def get_unread(
        self, owner_id: str, since: datetime | None = None, limit: int | None = None
    ) -> list[Entry]:
        """Get entries with zero reads, optionally created since a timestamp."""
        ...

    def get_activity(
        self,
        owner_id: str,
        since: datetime | None = None,
        platform: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Get a unified timeline of reads and actions, sorted by timestamp."""
        ...

    def get_read_counts(self, owner_id: str, entry_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Get read_count and last_read for a list of entry IDs."""
        ...

    # Intentions

    def get_intentions(
        self,
        owner_id: str,
        state: str | None = None,
        source: str | None = None,
        tags: list[str] | None = None,
        limit: int | None = None,
        entry_id: str | None = None,
        offset: int | None = None,
    ) -> list[Entry]:
        """Get intention entries, optionally filtered by state, source, tags, or ID."""
        ...

    def update_intention_state(
        self,
        owner_id: str,
        entry_id: str,
        new_state: str,
        reason: str | None = None,
        from_state: str | None = None,
    ) -> Entry | None:
        """Transition an intention to a new state. Recorded in its history.

        With from_state, does nothing (returns None) if it's no longer in that state.
        """
        ...

    def get_fired_intentions(self, owner_id: str) -> list[Entry]:
        """Get intentions whose deliver_at has passed and state is still pending."""
        ...

    # Embeddings / semantic search

    def upsert_embedding(
        self,
        owner_id: str,
        entry_id: str,
        model: str,
        dimensions: int,
        text_hash: str,
        embedding: list[float],
    ) -> None:
        """Store or update an embedding for an entry + model pair."""
        ...

    def get_entries_without_embeddings(
        self,
        owner_id: str,
        model: str,
        limit: int = 100,
    ) -> list[Entry]:
        """Find active entries that have no embedding for the given model."""
        ...

    def get_stale_embeddings(
        self,
        owner_id: str,
        model: str,
        limit: int = 100,
    ) -> list[Entry]:
        """Find entries whose text has changed since their embedding was generated."""
        ...

    def hybrid_search(
        self,
        owner_id: str,
        embedding: list[float] | None,
        model: str,
        query_text: str = "",
        query_language: str | None = None,
        entry_type: EntryType | None = None,
        source: str | None = None,
        tags: list[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 10,
        ids: list[str] | None = None,
        include_expired: bool = False,
    ) -> SearchResults:
        """Hybrid search: vector + FTS fused via RRF.

        embedding: None searches by words only, so no hit has a cosine.
        query_language: regconfig for query_text; None uses each entry's own language.
        ids: search only these entries.
        Returns up to limit hits, even when only one of the two branches finds them.
        """
        ...

    def semantic_search(
        self,
        owner_id: str,
        embedding: list[float],
        model: str,
        query_text: str = "",
        query_language: str | None = None,
        entry_type: EntryType | None = None,
        source: str | None = None,
        tags: list[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 10,
        ids: list[str] | None = None,
        include_expired: bool = False,
    ) -> list[tuple[Entry, float]]:
        """hybrid_search, as (entry, score) pairs."""
        ...

    def get_referencing_entries(self, owner_id: str, entry_id: str) -> list[Entry]:
        """Find entries whose data.related_ids contains the given entry_id."""
        ...

    def find_schema(self, owner_id: str, logical_key: str) -> Entry | None:
        """Look up a schema entry by logical_key, preferring caller-owned over _system.

        Returns the caller's own schema if present; falls back to the _system-owned
        version if one exists. Returns None if not found or soft-deleted.
        """
        ...

    def count_records_referencing(
        self, owner_id: str, schema_logical_key: str
    ) -> tuple[int, list[str]]:
        """Return (total_count, first_N_ids) of non-deleted records referencing a schema.

        The schema_logical_key is composed as f"{schema_ref}:{schema_version}".
        Caller uses total_count for the error payload and ids for the blocker list.
        """
        ...

    def create_approval_request(self, owner_id: str, action: str) -> dict[str, Any] | None:
        """Ask the user to approve an action. None if too many requests are waiting."""
        ...

    def get_approval_requests(
        self,
        owner_id: str,
        request_id: str | None = None,
        limit: int = 10,
        offset: int = 0,
        waiting: bool | None = None,
    ) -> list[dict[str, Any]]:
        """An owner's approval requests, newest first; only one if request_id is given,
        and only those still waiting, or no longer waiting, if *waiting* is."""
        ...

    def decide_approval_request(
        self, owner_id: str, request_id: str, state: Literal["declined", "canceled"]
    ) -> dict[str, Any] | None:
        """Decline or cancel a request. None if it isn't waiting any more, or doesn't exist.

        Only the user may decline: never call this with that from a tool.
        """
        ...

    def approve_request(
        self, owner_id: str, request_id: str, check: Callable[[dict[str, Any]], Refused | None]
    ) -> tuple[Refused | None, dict[str, Any] | None]:
        """Approve a request and do what it asks for, if *check* accepts the user's code.

        *check* gets the user's codes, as in change_codes. Returns why it wasn't approved
        (None if it was) and the request as it is now (None with a refused code). Never
        call this from a tool: only the user may approve.
        """
        ...

    def create_site_session(
        self, owner_id: str, token_hash: str, expires: datetime, authenticated: datetime | None
    ) -> None:
        """Sign a browser in, and delete the owner's sessions that have ended.

        *authenticated*: when the provider checked who it is, or None if that's not known.
        """
        ...

    def get_site_session(self, token_hash: str) -> dict[str, Any] | None:
        """Who is signed in with a cookie, or None.

        owner_id, display_name, email and authenticated (see create_site_session).
        """
        ...

    def delete_site_session(self, token_hash: str) -> None:
        """Sign a browser out."""
        ...

    def get_agents(self, owner_id: str) -> list[dict[str, Any]]:
        """A user's registered agents by name, each with its keys (never the keys themselves)."""
        ...

    def add_agent(
        self, owner_id: str, name: str, kind: str
    ) -> tuple[Refused | None, dict[str, Any] | None]:
        """Register an agent: (why not, the agent as in get_agents)."""
        ...

    def disable_agent(self, owner_id: str, agent_id: str) -> dict[str, Any] | None:
        """Turn an agent off, and so all its keys. Returns the agent; None if there isn't one."""
        ...

    def enable_agent(
        self,
        owner_id: str,
        agent_id: str,
        check: Callable[[dict[str, Any]], Refused | None],
        notice: Callable[[str], Entry],
    ) -> tuple[Refused | None, dict[str, Any] | None]:
        """Turn an agent on again if *check* accepts the user's code.

        *check* gets the user's codes, as in change_codes. It isn't asked if the agent is on
        already. *notice* gives the entry that tells the user, from the agent's name; it's saved
        with the change. Returns why not, and the agent. Never call this from a tool.
        """
        ...

    def make_agent_key(
        self,
        owner_id: str,
        agent_id: str,
        days: int,
        check: Callable[[dict[str, Any]], Refused | None],
        notice: Callable[[str], Entry],
    ) -> tuple[Refused | None, dict[str, Any] | None, str]:
        """Make a key if *check* accepts the user's code: (why not, the key's entry, the key).

        The entry is as in get_agents, plus the agent's name as "agent". The key isn't stored, so
        this is the only time it's seen. *notice* is as in enable_agent. Never call this from a
        tool.
        """
        ...

    def cancel_agent_key(self, owner_id: str, key_id: str) -> dict[str, Any] | None:
        """Cancel a key for good. Returns its entry; None if there's no such key."""
        ...

    def get_codes_state(self, owner_id: str) -> dict[str, Any]:
        """codes_set_up, and approvals_locked_until (or None)."""
        ...

    def change_codes(
        self, owner_id: str, work: Callable[[dict[str, Any]], T], notice: Entry | None = None
    ) -> T:
        """Run *work* on a user's codes with the row locked, and save what it changed."""
        ...

    def has_blank_entries(self) -> bool:
        """Whether anything has a blank owner."""
        ...

    def adopt_blank_entries(self, owner_id: str) -> Moved:
        """Give entries with a blank owner to this one."""
        ...

    def count_unclaimed_entries(self, owner_id: str) -> int:
        """How many entries an owner has whom nobody signs in as; 0 if somebody does."""
        ...

    def clear(self, owner_id: str) -> None:
        """Delete all of an owner's entries and everything recorded about them."""
        ...

    def ping(self, timeout: float) -> None:
        """Run a trivial query; raise if the database can't answer.

        Waits at most ``timeout`` seconds for a connection from the pool.
        """
        ...
