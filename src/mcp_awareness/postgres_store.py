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

"""PostgreSQL storage backend for the awareness store.

Implements the Store protocol using psycopg (sync driver) with JSONB
for tags and data, GIN indexes for fast tag queries, and connection
pooling via psycopg_pool for concurrent request handling.

Requires: pip install psycopg[binary] psycopg_pool
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, TypeVar

import psycopg
from psycopg import sql as psql
from psycopg.rows import dict_row, tuple_row
from psycopg_pool import ConnectionPool

from . import agent_keys, approvals, caller
from .agent_keys import MAX_AGENTS
from .codes import Refused
from .language import SIMPLE
from .owners import Moved, adopt_blank, count_entries, default_owner, has_blank, signs_in
from .schema import Entry, EntryType, ensure_dt, ensure_dt_optional, make_id, now_utc, to_iso
from .store import NotRestored, Restored, SearchHit, SearchResults
from .validation import (
    EntryTypeMismatchError,
    SchemaDeletedError,
    SchemaInUseError,
    SchemaRefMismatchError,
    SchemaVersionChangedError,
    compose_schema_logical_key,
)

# Default owner for backward compatibility — used as column DEFAULT in DDL
# so inserts without explicit owner_id still work.
_DEFAULT_OWNER = default_owner()

# How long tool-call rows are kept before the background cleanup deletes them.
TOOL_CALL_RETENTION_DAYS = 90
# Single reads are kept this long. Their totals stay.
READ_RETENTION_DAYS = 7
# The same caller reading the same entry again within this time isn't logged.
READ_REPEAT = timedelta(hours=1)
# How many of a user's reads one cleanup deletes at most: this many batches, each in its own
# transaction.
_READ_CLEANUP_BATCHES = 10
_READ_CLEANUP_BATCH = 5000

logger = logging.getLogger(__name__)

T = TypeVar("T")

_SQL_DIR = Path(__file__).parent / "sql"
_sql_cache: dict[str, str] = {}


def _load_sql(name: str) -> str:
    """Load a SQL template from the sql/ directory, caching on first read."""
    if name not in _sql_cache:
        _sql_cache[name] = (_SQL_DIR / f"{name}.sql").read_text()
    return _sql_cache[name]


# How long soft-deleted entries remain recoverable before auto-purge
TRASH_RETENTION_DAYS = 30

# Fewest rows each branch of hybrid_search keeps before fusing them
_MIN_BRANCH_LIMIT = 50


def _restore_lock_key(owner_id: str) -> int:
    """The lock that a restore takes, and that saving an alert or a preference shares. It's
    one per owner, because one per entry could fill the lock table in a large restore."""
    return int(hashlib.sha256(f"restore:{owner_id}".encode()).hexdigest(), 16) % 2**63


def _schema_lock_key(schema_logical_key: str) -> int:
    """Advisory lock key for a schema version, the same in every process.

    Without the owner, since a record can use a shared _system schema.
    """
    return int(hashlib.sha256(f"schema:{schema_logical_key}".encode()).hexdigest(), 16) % (2**63)


def _reply_size(row: dict[str, Any]) -> dict[str, int]:
    size = row["reply_characters"]
    return {} if size is None else {"reply_characters": size}


def _differs(field: str, new: Any, old: Any) -> bool:
    """Whether a data field changes. No links and an empty list of them are the same."""
    if field == "related_ids":
        return bool((new or []) != (old or []))
    return bool(new != old)


class PostgresStore:
    def __init__(
        self,
        dsn: str,
        min_pool: int = 2,
        max_pool: int = 10,
        embedding_dimensions: int = 768,
    ) -> None:
        self.dsn = dsn
        self._embedding_dimensions = embedding_dimensions
        self._pool: ConnectionPool[psycopg.Connection[dict[str, Any]]] = ConnectionPool(
            dsn,
            min_size=min_pool,
            max_size=max_pool,
            kwargs={"row_factory": dict_row},
            open=True,
        )
        self._last_cleanup: float = 0.0
        self._cleanup_interval: float = 10.0
        self._cleanup_thread: threading.Thread | None = None
        self._valid_regconfigs: set[str] = set()
        self._create_tables()
        self._load_regconfigs()

    def _create_tables(self) -> None:
        ddl = psql.SQL(_load_sql("create_tables")).format(
            default_owner=psql.Literal(_DEFAULT_OWNER),
            embedding_dimensions=psql.SQL(str(self._embedding_dimensions)),
        )
        with self._pool.connection() as conn, conn.cursor() as cur:
            cur.execute(ddl)
        # Note: schema migrations are managed by Alembic (see alembic/ directory).
        # Run `alembic upgrade head` before starting the server on a new database.

    def _load_regconfigs(self) -> None:
        """Cache valid Postgres regconfig names from pg_ts_config."""
        try:
            with self._pool.connection() as conn, conn.cursor() as cur:
                cur.execute("SELECT cfgname FROM pg_ts_config")
                self._valid_regconfigs = {row["cfgname"] for row in cur.fetchall()}
            logger.debug("Loaded %d regconfigs from pg_ts_config", len(self._valid_regconfigs))
        except Exception:
            logger.warning("Failed to load regconfigs from pg_ts_config", exc_info=True)
            self._valid_regconfigs = {SIMPLE}

    def validate_regconfig(self, regconfig: str) -> str:
        """Validate a regconfig name against the cached pg_ts_config set.

        Returns the regconfig if valid, or ``'simple'`` if not. On a cache
        miss, reloads from pg_ts_config once (an extension may have been
        installed after startup) before falling back.
        """
        if regconfig in self._valid_regconfigs:
            return regconfig
        # Reload once in case an extension was installed after startup
        self._load_regconfigs()
        if regconfig in self._valid_regconfigs:
            return regconfig
        logger.warning("Regconfig %r not in pg_ts_config, falling back to %r", regconfig, SIMPLE)
        return SIMPLE

    # ------------------------------------------------------------------
    # RLS context helper
    # ------------------------------------------------------------------

    @staticmethod
    def _set_rls_context(cur: psycopg.Cursor[Any], owner_id: str) -> None:
        """Set the RLS context variable for the current transaction.

        Must be called inside a ``conn.transaction()`` block so that
        the setting scopes to the transaction and is automatically reset
        when the transaction ends. This keeps pool connections clean for
        the next user.

        Uses ``set_config()`` instead of ``SET LOCAL`` because SET does not
        support parameterized values (the identifier gets interpolated as-is).
        ``set_config(name, value, is_local)`` with ``true`` is equivalent to
        ``SET LOCAL``.

        Also sets who is making the request, for the triggers that record who changed
        an entry.
        """
        who = caller.current.get()
        cur.execute(
            "SELECT set_config('app.current_user', %s, true), set_config('app.caller', %s, true)",
            (owner_id, who.to_json() if who else ""),
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_entry(row: dict[str, Any]) -> Entry:
        tags = row["tags"]
        data = row["data"]
        # psycopg returns JSONB as Python objects already
        if isinstance(tags, str):
            tags = json.loads(tags)
        if isinstance(data, str):
            data = json.loads(data)
        return Entry(
            id=row["id"],
            type=EntryType(row["type"]),
            source=row["source"],
            tags=tags,
            created=ensure_dt(row["created"]),
            updated=ensure_dt_optional(row["updated"]),
            expires=ensure_dt_optional(row["expires"]),
            data=data,
            logical_key=row.get("logical_key"),
            language=row.get("language", SIMPLE),
            created_by=row.get("created_by"),
            updated_by=row.get("updated_by"),
        )

    def _insert_entry(self, cur: psycopg.Cursor[Any], owner_id: str, entry: Entry) -> None:
        entry.language = self.validate_regconfig(entry.language)
        cur.execute(
            _load_sql("insert_entry"),
            (
                entry.id,
                owner_id,
                entry.type.value if isinstance(entry.type, EntryType) else entry.type,
                entry.source,
                entry.created,  # datetime → TIMESTAMPTZ natively
                entry.updated,
                entry.expires,
                json.dumps(entry.tags),
                json.dumps(entry.data),
                entry.logical_key,
                entry.language,
            ),
        )

    def _cleanup_expired(self) -> None:
        """Schedule cleanup of expired entries on a background thread (debounced).

        Guards against thread accumulation: skips if a previous cleanup thread
        is still running.
        """
        now = time.monotonic()
        if now - self._last_cleanup < self._cleanup_interval:
            return
        if self._cleanup_thread is not None and self._cleanup_thread.is_alive():
            return
        self._last_cleanup = now
        self._cleanup_thread = threading.Thread(
            target=self._do_cleanup, name="awareness-pg-cleanup", daemon=True
        )
        self._cleanup_thread.start()

    @staticmethod
    def _see_every_owner(cur: psycopg.Cursor[Any]) -> None:
        """Let this transaction look up whose rows the cleanup should delete.

        Row-level security shows them through the ``cleanup_lookup`` policies, for reading.
        Deleting still takes ``_set_rls_context``, one owner at a time.
        """
        cur.execute("SELECT set_config('app.cleanup', 'on', true)")

    @caller.acting_as(caller.SERVER)
    def _do_cleanup(self) -> None:
        """Delete expired entries for owners who opted in to auto-cleanup.

        Only processes owners with an ``auto_cleanup=true`` preference.
        RLS-safe — each DELETE is scoped by owner_id, no row_security
        bypass needed.  Owners who haven't opted in keep all their data.
        """
        try:
            now = datetime.now(UTC)
            with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
                self._see_every_owner(cur)
                cur.execute(_load_sql("get_cleanup_opted_in_owners"))
                owners = [row["owner_id"] for row in cur.fetchall()]
            for owner_id in owners:
                with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
                    self._set_rls_context(cur, owner_id)
                    cur.execute(_load_sql("cleanup_expired"), (now, owner_id))
                    deleted = cur.rowcount
                    if deleted:
                        logger.info("Cleanup: removed %d expired entries for %s", deleted, owner_id)
        except Exception as exc:
            logger.error("Cleanup failed: %s: %s", type(exc).__name__, exc)
        self._cleanup_tool_calls()
        self._cleanup_reads()

    def _cleanup_reads(self) -> None:
        """Delete single reads older than the retention period, for every owner.

        The first time there can be millions, so each run deletes a limited number, in
        small batches. The next runs delete the rest.
        """
        try:
            cutoff = datetime.now(UTC) - timedelta(days=READ_RETENTION_DAYS)
            for _ in range(_READ_CLEANUP_BATCHES):
                with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
                    self._see_every_owner(cur)
                    cur.execute(_load_sql("get_read_owners_before"), (cutoff, _READ_CLEANUP_BATCH))
                    owners = [row["owner_id"] for row in cur.fetchall()]
                deleted = 0
                for owner_id in owners:
                    with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
                        self._set_rls_context(cur, owner_id)
                        cur.execute(
                            _load_sql("cleanup_reads"), (owner_id, cutoff, _READ_CLEANUP_BATCH)
                        )
                        deleted += cur.rowcount
                if not deleted:
                    return
        except Exception as exc:
            logger.error("Read cleanup failed: %s: %s", type(exc).__name__, exc)

    def _cleanup_tool_calls(self) -> None:
        """Delete tool-call rows older than the retention period, for every owner.

        Same shape as the entry cleanup: find the owners without an owner
        context, then delete per owner with the RLS context set and an
        ``owner_id`` filter in the SQL.
        """
        try:
            cutoff = datetime.now(UTC) - timedelta(days=TOOL_CALL_RETENTION_DAYS)
            with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
                self._see_every_owner(cur)
                cur.execute(_load_sql("get_tool_call_owners_before"), (cutoff,))
                owners = [row["owner_id"] for row in cur.fetchall()]
            for owner_id in owners:
                with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
                    self._set_rls_context(cur, owner_id)
                    cur.execute(_load_sql("cleanup_tool_calls"), (cutoff, owner_id))
        except Exception as exc:
            logger.error("Tool-call cleanup failed: %s: %s", type(exc).__name__, exc)

    _DEFAULT_WHERE: psql.SQL = psql.SQL("1=1")
    _DEFAULT_ORDER: psql.SQL = psql.SQL("COALESCE(updated, created) DESC")

    def _query_entries(
        self,
        owner_id: str,
        where: psql.Composable | None = None,
        params: tuple[Any, ...] = (),
        order_by: psql.Composable | None = None,
        limit: int | None = None,
        offset: int | None = None,
        history: bool = False,
    ) -> list[Entry]:
        """Entries without their change history, unless *history* is set."""
        if where is None:
            where = self._DEFAULT_WHERE
        if order_by is None:
            order_by = self._DEFAULT_ORDER
        limit_clause: psql.Composable = psql.SQL("")
        if limit is not None:
            limit_clause += psql.SQL(" LIMIT %s")
        if offset is not None:
            limit_clause += psql.SQL(" OFFSET %s")
        query = psql.SQL(_load_sql("query_entries")).format(
            data=psql.SQL(_load_sql("data_with_history") if history else "data - 'changelog'"),
            where=where,
            order_by=order_by,
            limit_clause=limit_clause,
        )
        query_params: list[Any] = [owner_id, *params]
        if limit is not None:
            query_params.append(limit)
        if offset is not None:
            query_params.append(offset)
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(query, tuple(query_params))
            return [self._row_to_entry(r) for r in cur.fetchall()]

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def add(self, owner_id: str, entry: Entry) -> Entry:
        self._cleanup_expired()
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            self._insert_entry(cur, owner_id, entry)
        return entry

    @staticmethod
    def _lock_status(cur: psycopg.Cursor[Any], owner_id: str, source: str) -> None:
        """Make other reports for this source wait until this transaction ends."""
        digest = hashlib.sha256(f"status:{owner_id}:{source}".encode()).hexdigest()
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (int(digest, 16) % 2**63,))

    def upsert_status(
        self, owner_id: str, source: str, tags: list[str], data: dict[str, Any]
    ) -> Entry:
        """Upsert a status entry for a source (one active status per source).

        Uses pg_advisory_xact_lock, as upsert_alert does: two reports at once
        would otherwise each add a status.
        """
        self._cleanup_expired()
        now = now_utc()
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            self._lock_status(cur, owner_id, source)
            cur.execute(
                _load_sql("upsert_status_delete"),
                (owner_id, EntryType.STATUS.value, source),
            )
            entry = Entry(
                id=make_id(),
                type=EntryType.STATUS,
                source=source,
                tags=tags,
                created=now,
                expires=None,
                data=data,
            )
            self._insert_entry(cur, owner_id, entry)
        return entry

    def upsert_alert(
        self, owner_id: str, source: str, tags: list[str], alert_id: str, data: dict[str, Any]
    ) -> Entry:
        """Upsert an alert by source + alert_id.

        Uses pg_advisory_xact_lock to serialize concurrent upserts for the same
        (owner_id, source, alert_id) key, then SELECT FOR UPDATE to safely lock
        any existing row before deciding whether to UPDATE or INSERT.
        """
        self._cleanup_expired()
        now = now_utc()
        # Derive a stable 64-bit advisory lock key from the logical upsert key.
        # hashlib gives a stable cross-process hash; mask to signed int64 range.
        lock_key = int(
            hashlib.sha256(f"alert:{owner_id}:{source}:{alert_id}".encode()).hexdigest(), 16
        ) % (2**63)
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            # Acquire advisory lock — serializes concurrent upserts for this key.
            # The first one: no restore brings back an older alert at the same moment.
            cur.execute(
                "SELECT pg_advisory_xact_lock_shared(%s), pg_advisory_xact_lock(%s)",
                (_restore_lock_key(owner_id), lock_key),
            )
            cur.execute(
                _load_sql("select_alert_for_update"),
                (owner_id, EntryType.ALERT.value, source, alert_id),
            )
            row = cur.fetchone()
            if row:
                e = self._row_to_entry(row)
                e.updated = now
                e.tags = tags
                e.data.update(data)
                cur.execute(
                    _load_sql("upsert_alert_update"),
                    (now, json.dumps(e.tags), json.dumps(e.data), e.id, owner_id),
                )
                return e
            entry = Entry(
                id=make_id(),
                type=EntryType.ALERT,
                source=source,
                tags=tags,
                created=now,
                expires=None,
                data=data,
            )
            self._insert_entry(cur, owner_id, entry)
        return entry

    def get_alert(self, owner_id: str, source: str, alert_id: str) -> Entry | None:
        """The alert with this source and alert_id, open or resolved."""
        found = self._query_entries(
            owner_id,
            psql.SQL("type = %s AND source = %s AND data->>'alert_id' = %s"),
            (EntryType.ALERT.value, source, alert_id),
            limit=1,
        )
        return found[0] if found else None

    def upsert_preference(
        self, owner_id: str, key: str, scope: str, tags: list[str], data: dict[str, Any]
    ) -> Entry:
        """Upsert a preference by key + scope.

        Uses pg_advisory_xact_lock to serialize concurrent upserts for the same
        (owner_id, key, scope) key, then SELECT FOR UPDATE to safely lock
        any existing row before deciding whether to UPDATE or INSERT.
        """
        self._cleanup_expired()
        now = now_utc()
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            # Advisory lock serializes concurrent upserts for the same key+scope
            lock_key = int(
                hashlib.sha256(f"pref:{owner_id}:{key}:{scope}".encode()).hexdigest(), 16
            ) % (2**63)
            # The first one: no restore brings back an older value at the same moment.
            cur.execute(
                "SELECT pg_advisory_xact_lock_shared(%s), pg_advisory_xact_lock(%s)",
                (_restore_lock_key(owner_id), lock_key),
            )
            cur.execute(
                _load_sql("select_preference_for_update"),
                (owner_id, EntryType.PREFERENCE.value, key, scope),
            )
            row = cur.fetchone()
            if row:
                e = self._row_to_entry(row)
                e.updated = now
                e.tags = tags
                e.data.update(data)
                cur.execute(
                    _load_sql("upsert_preference_update"),
                    (now, json.dumps(e.tags), json.dumps(e.data), e.id, owner_id),
                )
                return e
            entry = Entry(
                id=make_id(),
                type=EntryType.PREFERENCE,
                source=scope,
                tags=tags,
                created=now,
                expires=None,
                data=data,
            )
            self._insert_entry(cur, owner_id, entry)
        return entry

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
        clauses: list[psql.SQL] = []
        params: list[Any] = []
        if entry_type is not None:
            clauses.append(psql.SQL("type = %s"))
            params.append(entry_type.value)
        if source is not None:
            clauses.append(psql.SQL("source = %s"))
            params.append(source)
        if tags:
            for t in tags:
                clauses.append(psql.SQL("tags @> %s::jsonb"))
                params.append(json.dumps([t]))
        if since is not None:
            clauses.append(psql.SQL("COALESCE(updated, created) >= %s"))
            params.append(since)
        where = psql.SQL(" AND ").join(clauses) if clauses else psql.SQL("1=1")
        return self._query_entries(owner_id, where, tuple(params), limit=limit, offset=offset)

    def get_sources(self, owner_id: str) -> list[str]:
        """Get all unique sources that have reported status."""
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(
                _load_sql("get_sources"),
                (owner_id, EntryType.STATUS.value),
            )
            return [row["source"] for row in cur.fetchall()]

    def get_latest_status(self, owner_id: str, source: str) -> Entry | None:
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(
                _load_sql("get_latest_status"),
                (owner_id, EntryType.STATUS.value, source),
            )
            row = cur.fetchone()
        return self._row_to_entry(row) if row else None

    def get_active_alerts(
        self,
        owner_id: str,
        source: str | None = None,
        since: datetime | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> list[Entry]:
        clauses: list[psql.SQL] = [
            psql.SQL("type = %s"),
            psql.SQL("NOT (data @> '{\"resolved\": true}'::jsonb)"),
            psql.SQL("(expires IS NULL OR expires > NOW())"),
        ]
        params: list[Any] = [EntryType.ALERT.value]
        if source:
            clauses.append(psql.SQL("source = %s"))
            params.append(source)
        if since is not None:
            clauses.append(psql.SQL("COALESCE(updated, created) >= %s"))
            params.append(since)
        where = psql.SQL(" AND ").join(clauses)
        return self._query_entries(owner_id, where, tuple(params), limit=limit, offset=offset)

    def get_active_suppressions(self, owner_id: str, source: str | None = None) -> list[Entry]:
        clauses: list[psql.SQL] = [
            psql.SQL("type = %s"),
            psql.SQL("(expires IS NULL OR expires > NOW())"),
        ]
        params: list[Any] = [EntryType.SUPPRESSION.value]
        if source:
            clauses.append(psql.SQL("(source = %s OR source = '')"))
            params.append(source)
        where = psql.SQL(" AND ").join(clauses)
        return self._query_entries(owner_id, where, tuple(params))

    def get_patterns(self, owner_id: str, source: str | None = None) -> list[Entry]:
        if source:
            return self._query_entries(
                owner_id,
                psql.SQL("type = %s AND source = %s"),
                (EntryType.PATTERN.value, source),
            )
        return self._query_entries(owner_id, psql.SQL("type = %s"), (EntryType.PATTERN.value,))

    def get_all_statuses(self, owner_id: str) -> dict[str, Entry]:
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(
                _load_sql("get_all_statuses"),
                (owner_id, EntryType.STATUS.value),
            )
            return {row["source"]: self._row_to_entry(row) for row in cur.fetchall()}

    def get_all_active_alerts(self, owner_id: str) -> dict[str, list[Entry]]:
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(
                _load_sql("get_all_active_alerts"),
                (owner_id, EntryType.ALERT.value),
            )
            result: dict[str, list[Entry]] = defaultdict(list)
            for row in cur.fetchall():
                result[row["source"]].append(self._row_to_entry(row))
            return dict(result)

    def get_all_active_suppressions(self, owner_id: str) -> dict[str, list[Entry]]:
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(
                _load_sql("get_all_active_suppressions"),
                (owner_id, EntryType.SUPPRESSION.value),
            )
            result: dict[str, list[Entry]] = defaultdict(list)
            for row in cur.fetchall():
                result[row["source"]].append(self._row_to_entry(row))
            return dict(result)

    def get_all_patterns(self, owner_id: str) -> dict[str, list[Entry]]:
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(
                _load_sql("get_all_patterns"),
                (owner_id, EntryType.PATTERN.value),
            )
            result: dict[str, list[Entry]] = defaultdict(list)
            for row in cur.fetchall():
                result[row["source"]].append(self._row_to_entry(row))
            return dict(result)

    def count_active_suppressions(self, owner_id: str) -> int:
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(
                _load_sql("count_active_suppressions"),
                (owner_id, EntryType.SUPPRESSION.value),
            )
            row = cur.fetchone()
        return row["cnt"] if row else 0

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
        """Get knowledge entries (patterns, context, preferences, notes).

        Expired entries are left out unless include_expired is set.
        """
        if entry_type is not None:
            clauses: list[psql.Composable] = [psql.SQL("type = %s")]
            params: list[Any] = [entry_type.value]
        else:
            types = [
                EntryType.PATTERN.value,
                EntryType.CONTEXT.value,
                EntryType.PREFERENCE.value,
                EntryType.NOTE.value,
            ]
            placeholders = psql.SQL(",").join(psql.SQL("%s") for _ in types)
            clauses = [psql.SQL("type IN ({})").format(placeholders)]
            params = list(types)
        if source is not None:
            clauses.append(psql.SQL("source = %s"))
            params.append(source)
        if tags:
            for t in tags:
                clauses.append(psql.SQL("tags @> %s::jsonb"))
                params.append(json.dumps([t]))
        if since is not None:
            clauses.append(psql.SQL("COALESCE(updated, created) >= %s"))
            params.append(since)
        if until is not None:
            clauses.append(psql.SQL("COALESCE(updated, created) <= %s"))
            params.append(until)
        if learned_from is not None:
            clauses.append(psql.SQL("data->>'learned_from' = %s"))
            params.append(learned_from)
        if created_after is not None:
            clauses.append(psql.SQL("created >= %s"))
            params.append(created_after)
        if created_before is not None:
            clauses.append(psql.SQL("created <= %s"))
            params.append(created_before)
        if language is not None:
            clauses.append(psql.SQL("language = %s::regconfig"))
            params.append(language)
        if not include_expired:
            clauses.append(psql.SQL("(expires IS NULL OR expires > now())"))
        if include_history == "only":
            clauses.append(
                psql.SQL(
                    "(data->'changelog' <> '[]'::jsonb OR EXISTS (SELECT 1 FROM entry_history h"
                    " WHERE h.owner_id = entries.owner_id AND h.entry_id = entries.id))"
                )
            )
        return self._query_entries(
            owner_id,
            psql.SQL(" AND ").join(clauses),
            tuple(params),
            limit=limit,
            offset=offset,
            history=include_history in ("true", "only"),
        )

    def get_entry_by_id(
        self, owner_id: str, entry_id: str, *, history: bool = True
    ) -> Entry | None:
        """Get a single entry by ID (active only), with its change history unless told not to."""
        results = self._query_entries(owner_id, psql.SQL("id = %s"), (entry_id,), history=history)
        return results[0] if results else None

    def get_entries_by_ids(self, owner_id: str, entry_ids: list[str]) -> list[Entry]:
        """Get multiple entries by ID in a single query (active only)."""
        if not entry_ids:
            return []
        placeholders = psql.SQL(", ").join(psql.SQL("%s") for _ in entry_ids)
        return self._query_entries(
            owner_id, psql.SQL("id IN ({})").format(placeholders), tuple(entry_ids)
        )

    def get_entry_by_logical_key(
        self, owner_id: str, source: str, logical_key: str
    ) -> Entry | None:
        """Get the active entry with this source and logical_key."""
        found = self._query_entries(
            owner_id,
            psql.SQL("source = %s AND logical_key = %s"),
            (source, logical_key),
            limit=1,
        )
        return found[0] if found else None

    def find_missing_ids(self, owner_id: str, entry_ids: list[str]) -> list[str]:
        """Return the IDs that are no entry of this owner. One in the trash is an entry."""
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(_load_sql("find_existing_ids"), (owner_id, entry_ids))
            found = {row["id"] for row in cur.fetchall()}
        return [entry_id for entry_id in entry_ids if entry_id not in found]

    def _lock_entry(
        self, cur: psycopg.Cursor[dict[str, Any]], owner_id: str, entry_id: str
    ) -> Entry | None:
        """Read an entry that this transaction will write back, waiting for any other change.

        Without its change history: that's in its own table, where _add_history adds to it.
        """
        cur.execute(_load_sql("select_entry_for_update"), (owner_id, entry_id))
        row = cur.fetchone()
        return self._row_to_entry(row) if row else None

    @staticmethod
    def _add_history(
        cur: psycopg.Cursor[dict[str, Any]],
        owner_id: str,
        entry_id: str,
        now: datetime,
        changed: dict[str, Any],
    ) -> None:
        """Record an edit, before saving it: *changed* has the values from before."""
        change = json.dumps({"updated": to_iso(now), "changed": changed})
        cur.execute(
            _load_sql("add_entry_history"), (owner_id, entry_id, owner_id, entry_id, change)
        )

    def update_entry(
        self,
        owner_id: str,
        entry_id: str,
        updates: dict[str, Any],
        schema_version: str | None = None,
    ) -> Entry | None:
        """Update an entry in place, recording the previous values in its history.

        Rejects status, alert and suppression entries (returns None); the tool
        layer rejects schema entries before calling this. A field the entry
        didn't have is logged with a previous value of None.

        With schema_version, a record is written only if it still uses that version.
        """
        if "language" in updates:  # may need a connection of its own, so before taking one
            updates = {**updates, "language": self.validate_regconfig(updates["language"])}
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            entry = self._lock_entry(cur, owner_id, entry_id)
            if entry is None:
                return None
            immutable = {EntryType.STATUS, EntryType.ALERT, EntryType.SUPPRESSION}
            if entry.type in immutable:
                return None
            if schema_version is not None and entry.data["schema_version"] != schema_version:
                raise SchemaVersionChangedError(
                    entry.id, entry.data["schema_ref"], entry.data["schema_version"]
                )

            now = now_utc()
            changed: dict[str, Any] = {}
            for field in ("source", "tags", "language"):
                if field in updates and updates[field] != getattr(entry, field):
                    changed[field] = getattr(entry, field)
                    setattr(entry, field, updates[field])
            for field in ("description", "content", "content_type", "related_ids"):
                if field in updates and _differs(field, updates[field], entry.data.get(field)):
                    # Log the old value even when the field was absent (None), so a
                    # first-time value is still a change: it's written and logged.
                    changed[field] = entry.data.get(field)
                    entry.data[field] = updates[field]

            if not changed:
                return entry

            self._add_history(cur, owner_id, entry.id, now, changed)
            entry.updated = now
            cur.execute(
                _load_sql("update_entry"),
                (
                    now,
                    entry.source,
                    json.dumps(entry.tags),
                    json.dumps(entry.data),
                    entry.language,
                    entry.id,
                    owner_id,
                ),
            )
        self._cleanup_expired()
        return entry

    def upsert_by_logical_key(
        self,
        owner_id: str,
        source: str,
        logical_key: str,
        entry: Entry,
        schema_id: str | None = None,
    ) -> tuple[Entry, bool]:
        """Upsert by source + logical_key. Returns (entry, created).

        Uses a single connection for the entire operation: INSERT attempt,
        existing-row fetch, and conditional update all share one connection
        and transaction to avoid pool contention under concurrency.

        With schema_id, a record is written only if that schema is still live,
        and the schema can't be deleted until the write is done.
        """
        entry.language = self.validate_regconfig(entry.language)
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            if schema_id is not None:
                # Shared: records can be written side by side, but not during a delete.
                schema_key = compose_schema_logical_key(
                    entry.data["schema_ref"], entry.data["schema_version"]
                )
                cur.execute(
                    "SELECT pg_advisory_xact_lock_shared(%s)", (_schema_lock_key(schema_key),)
                )
                cur.execute(_load_sql("schema_is_live"), (schema_id, owner_id))
                if cur.fetchone() is None:
                    raise SchemaDeletedError(schema_key)
            # Attempt insert; on conflict, return inserted=false
            cur.execute(
                _load_sql("upsert_by_logical_key"),
                (
                    entry.id,
                    owner_id,
                    entry.type.value if isinstance(entry.type, EntryType) else entry.type,
                    entry.source,
                    entry.created,
                    entry.updated,
                    entry.expires,
                    json.dumps(entry.tags),
                    json.dumps(entry.data),
                    entry.logical_key,
                    entry.language,
                ),
            )
            row = cur.fetchone()
            assert row is not None
            inserted: bool = row["inserted"]

            if inserted:
                self._cleanup_expired()
                return (entry, True)

            # Existing entry — fetch within the same connection
            query_sql = psql.SQL(_load_sql("query_entries")).format(
                data=psql.SQL("data - 'changelog'"),
                where=psql.SQL("source = %s AND logical_key = %s"),
                order_by=psql.SQL("COALESCE(updated, created) DESC"),
                limit_clause=psql.SQL(""),
            )
            cur.execute(query_sql, (owner_id, source, logical_key))
            rows = cur.fetchall()
            old = self._row_to_entry(rows[0])

            # The key names one entry, of one type: a note can't overwrite a
            # record (bypassing its schema), nor a record a note.
            if entry.type != old.type:
                raise EntryTypeMismatchError(
                    old.id, EntryType(old.type).value, EntryType(entry.type).value
                )

            # Data fields an upsert replaces. A record also carries the schema
            # its content was validated against: the version may change (the
            # caller validated against the new one), the family may not.
            fields: tuple[str, ...] = ("description", "content", "content_type", "related_ids")
            if entry.type == EntryType.RECORD:
                if entry.data.get("schema_ref") != old.data.get("schema_ref"):
                    raise SchemaRefMismatchError(
                        old.id, old.data.get("schema_ref", ""), entry.data.get("schema_ref", "")
                    )
                fields += ("schema_version",)

            # Compute diff
            updates: dict[str, Any] = {}
            if entry.tags != old.tags:
                updates["tags"] = entry.tags
            for field in fields:
                new_val = entry.data.get(field)
                old_val = old.data.get(field)
                if new_val is not None and _differs(field, new_val, old_val):
                    updates[field] = new_val

            if not updates:
                return (old, False)

            # Apply updates inline (mirrors update_entry logic for knowledge types)
            now = now_utc()
            changed: dict[str, Any] = {}
            if "tags" in updates and updates["tags"] != old.tags:
                changed["tags"] = old.tags
                old.tags = updates["tags"]
            for field in fields:
                if field in updates and updates[field] != old.data.get(field):
                    # Log the old value even when the field was absent (None),
                    # as update_entry does, so adding it is written and logged.
                    changed[field] = old.data.get(field)
                    old.data[field] = updates[field]

            # Every field in updates differs from the stored value, so changed
            # is never empty here: the reply's "updated" always means a write.
            self._add_history(cur, owner_id, old.id, now, changed)
            old.updated = now
            cur.execute(
                _load_sql("update_entry"),
                (
                    now,
                    old.source,
                    json.dumps(old.tags),
                    json.dumps(old.data),
                    old.language,
                    old.id,
                    owner_id,
                ),
            )

            return (old, False)

    def get_stats(self, owner_id: str) -> dict[str, Any]:
        """Get entry counts by type, sources, total count, and schemas with record counts."""
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(_load_sql("get_stats_counts"), (owner_id,))
            counts = {row["type"]: row["cnt"] for row in cur.fetchall()}
            cur.execute(_load_sql("get_stats_sources"), (owner_id,))
            sources = [row["source"] for row in cur.fetchall()]
            cur.execute(_load_sql("get_stats_schemas"), (owner_id, owner_id))
            schemas = [
                {"family": row["family"], "version": row["version"], "record_count": row["cnt"]}
                for row in cur.fetchall()
            ]
        return {
            "entries": {t.value: counts.get(t.value, 0) for t in EntryType},
            "sources": sources,
            "total": sum(counts.values()),
            "schemas": schemas,
        }

    def get_tags(self, owner_id: str) -> list[dict[str, Any]]:
        """Get all tags in use with usage counts."""
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(_load_sql("get_tags"), (owner_id,))
            return [{"tag": row["value"], "count": row["cnt"]} for row in cur.fetchall()]

    # ------------------------------------------------------------------
    # Soft delete / trash
    # ------------------------------------------------------------------

    def soft_delete_by_id(self, owner_id: str, entry_id: str) -> bool:
        """Soft-delete a single entry. Returns True if an entry was trashed."""
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            return self._trash_one(cur, owner_id, entry_id)

    def soft_delete_schema(self, owner_id: str, entry_id: str, schema_logical_key: str) -> bool:
        """Soft-delete a schema, or raise SchemaInUseError if live records use it.

        Waits for records being written against the schema, so the count
        includes them; see upsert_by_logical_key.
        """
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_schema_lock_key(schema_logical_key),))
            count, ids = self._count_records(cur, owner_id, schema_logical_key)
            if count:
                raise SchemaInUseError(total_count=count, referencing_records=ids)
            return self._trash_one(cur, owner_id, entry_id)

    @staticmethod
    def _trash_one(cur: psycopg.Cursor[dict[str, Any]], owner_id: str, entry_id: str) -> bool:
        now = datetime.now(UTC)
        trash_expires = now + timedelta(days=TRASH_RETENTION_DAYS)
        cur.execute(_load_sql("soft_delete_by_id"), (now, trash_expires, owner_id, entry_id))
        return cur.rowcount > 0

    def soft_delete_by_tags(
        self,
        owner_id: str,
        tags: list[str],
        source: str | None = None,
        entry_type: EntryType | None = None,
    ) -> int:
        """Soft-delete all entries matching ALL given tags (AND logic).

        ``source`` and ``entry_type`` narrow it further. Returns the number of trashed entries.
        """
        if not tags:
            return 0
        now = datetime.now(UTC)
        trash_expires = now + timedelta(days=TRASH_RETENTION_DAYS)
        # AND: entry must contain every tag — use @> for each
        clauses = [psql.SQL("tags @> %s::jsonb") for _ in tags]
        params: list[Any] = [now, trash_expires, owner_id]
        params.extend(json.dumps([t]) for t in tags)
        if source is not None:
            clauses.append(psql.SQL("source = %s"))
            params.append(source)
        if entry_type is not None:
            clauses.append(psql.SQL("type = %s"))
            params.append(entry_type.value)
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(
                psql.SQL(_load_sql("soft_delete_by_tags")).format(
                    filters=psql.SQL(" AND ").join(clauses)
                ),
                tuple(params),
            )
            affected = cur.rowcount
        return affected

    def soft_delete_by_source(
        self,
        owner_id: str,
        source: str,
        entry_type: EntryType | None = None,
    ) -> int:
        """Soft-delete all entries for a source, optionally filtered by type."""
        now = datetime.now(UTC)
        trash_expires = now + timedelta(days=TRASH_RETENTION_DAYS)
        clauses: list[psql.SQL] = [
            psql.SQL("owner_id = %s"),
            psql.SQL("source = %s"),
            psql.SQL("deleted IS NULL"),
        ]
        params: list[Any] = [owner_id, source]
        if entry_type is not None:
            clauses.append(psql.SQL("type = %s"))
            params.append(entry_type.value)
        where = psql.SQL(" AND ").join(clauses)
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(
                psql.SQL(_load_sql("soft_delete_by_source")).format(where=where),
                (now, trash_expires, *params),
            )
            affected = cur.rowcount
        return affected

    def get_deleted(
        self,
        owner_id: str,
        since: datetime | None = None,
        limit: int | None = None,
        offset: int | None = None,
        history: bool = False,
    ) -> list[Entry]:
        """Soft-deleted entries (the trash), without their change history unless it's asked for."""
        clauses: list[psql.SQL] = [psql.SQL("owner_id = %s"), psql.SQL("deleted IS NOT NULL")]
        params: list[Any] = [owner_id]
        if since is not None:
            clauses.append(psql.SQL("deleted >= %s"))
            params.append(since)
        where = psql.SQL(" AND ").join(clauses)
        limit_clause: psql.Composable = psql.SQL("")
        if limit is not None:
            limit_clause += psql.SQL(" LIMIT %s")
            params.append(limit)
        if offset is not None:
            limit_clause += psql.SQL(" OFFSET %s")
            params.append(offset)
        query = psql.SQL(_load_sql("get_deleted")).format(
            data=psql.SQL(_load_sql("data_with_history") if history else "data - 'changelog'"),
            where=where,
            limit_clause=limit_clause,
        )
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(query, tuple(params))
            return [self._row_to_entry(r) for r in cur.fetchall()]

    def restore_by_id(self, owner_id: str, entry_id: str) -> Restored:
        """Restore a soft-deleted entry; see _restore."""
        return self._restore(owner_id, psql.SQL("id = %s"), [entry_id])

    def restore_by_tags(self, owner_id: str, tags: list[str]) -> Restored:
        """Restore all soft-deleted entries matching ALL given tags (AND logic); see _restore."""
        if not tags:
            return Restored([], [], [])
        which = psql.SQL(" AND ").join(psql.SQL("tags @> %s::jsonb") for _ in tags)
        return self._restore(owner_id, which, [json.dumps([t]) for t in tags])

    def _restore(self, owner_id: str, which: psql.Composable, params: list[str]) -> Restored:
        """Restore the entries that can come back, and say why the others can't.

        Each gets its expiry date back, unless that has passed.
        """
        attempt = 1
        while True:
            try:
                return self._try_restore(owner_id, which, params)
            except (psycopg.errors.UniqueViolation, psycopg.errors.DeadlockDetected):
                # Someone else just used a logical_key, or changed the same entries. Nothing
                # was restored; the next try sees what they did.
                if attempt == 3:
                    raise
                attempt += 1

    def _try_restore(self, owner_id: str, which: psql.Composable, params: list[str]) -> Restored:
        result = Restored([], [], [])
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            # Before anything else is locked: alerts and preferences saved from here on wait.
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_restore_lock_key(owner_id),))
            cur.execute(
                psql.SQL(_load_sql("entries_to_restore")).format(which=which), (owner_id, *params)
            )
            rows = []
            for row in cur.fetchall():
                if row["past_expiry"] and row["type"] == EntryType.SUPPRESSION:
                    result.not_restored.append(NotRestored(row["id"], "suppression_ended"))
                else:
                    rows.append(row)

            # Schemas first, because records need theirs.
            schemas = [row for row in rows if row["type"] == EntryType.SCHEMA]
            self._restore_rows(cur, owner_id, schemas, result)

            needs = {
                row["id"]: compose_schema_logical_key(row["schema_ref"], row["schema_version"])
                for row in rows
                if row["type"] == EntryType.RECORD and row["schema_ref"] and row["schema_version"]
            }
            missing: dict[str, str | None] = {}
            # Locked, so none is deleted meanwhile; see upsert_by_logical_key.
            for key in sorted(set(needs.values()), key=_schema_lock_key):
                cur.execute("SELECT pg_advisory_xact_lock_shared(%s)", (_schema_lock_key(key),))
                cur.execute(_load_sql("find_schema"), (key, owner_id, owner_id))
                if cur.fetchone() is None:
                    cur.execute(_load_sql("find_deleted_schema"), (owner_id, key))
                    deleted = cur.fetchone()
                    missing[key] = deleted["id"] if deleted else None
            others = []
            for row in rows:
                needed = needs.get(row["id"])
                if needed in missing:
                    result.not_restored.append(
                        NotRestored(row["id"], "schema_not_found", missing[needed], needed)
                    )
                elif row["type"] != EntryType.SCHEMA:
                    others.append(row)
            self._restore_rows(cur, owner_id, others, result)
        return result

    @staticmethod
    def _restore_rows(
        cur: psycopg.Cursor[dict[str, Any]],
        owner_id: str,
        rows: list[dict[str, Any]],
        result: Restored,
    ) -> None:
        """Restore these entries, except those whose place is taken, by a live one or by
        another of them."""
        if not rows:
            return
        cur.execute(_load_sql("find_replacements"), (owner_id, [row["id"] for row in rows]) * 3)
        replaced = {row["id"]: row["live_id"] for row in cur.fetchall()}
        places: dict[tuple[str, ...], str] = {}
        ids = []
        for row in rows:
            place: tuple[str, ...] | None = None
            if row["logical_key"] is not None:
                place = ("logical_key", row["source"], row["logical_key"])
            elif row["type"] == EntryType.ALERT and row["alert_id"]:
                place = ("alert", row["source"], row["alert_id"])
            elif row["type"] == EntryType.PREFERENCE and row["key"]:
                place = ("preference", row["key"], row["scope"])
            other = replaced.get(row["id"]) or (places.get(place) if place else None)
            if other:
                reason: Literal["logical_key_in_use", "replaced"] = (
                    "logical_key_in_use" if row["logical_key"] is not None else "replaced"
                )
                result.not_restored.append(NotRestored(row["id"], reason, other))
                continue
            if place:
                places[place] = row["id"]
            ids.append(row["id"])
        cur.execute(_load_sql("restore_entries"), (owner_id, ids))
        restored = {row["id"] for row in cur.fetchall()}
        result.ids.extend(entry_id for entry_id in ids if entry_id in restored)
        result.expiry_removed.extend(
            row["id"] for row in rows if row["past_expiry"] and row["id"] in restored
        )

    # ------------------------------------------------------------------
    # Read / action tracking
    # ------------------------------------------------------------------

    def log_read(
        self, owner_id: str, entry_ids: list[str], tool_used: str, platform: str | None = None
    ) -> None:
        """Log that entries were read. Fire-and-forget — failures are silent.

        ``platform`` is who read them, by default the caller the sign-in names. An entry
        the same one read in the last hour isn't logged again.
        """
        if not entry_ids:
            return
        who = caller.current.get()
        if platform is None and who:
            platform = who.id
        since = datetime.now(UTC) - READ_REPEAT
        try:
            with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
                self._set_rls_context(cur, owner_id)
                cur.execute(
                    _load_sql("log_read"),
                    (owner_id, platform, tool_used, entry_ids, owner_id, platform, since),
                )
        except Exception:
            logger.debug("log_read failed", exc_info=True)

    def get_key_owner(self, key_hash: str) -> tuple[str, str] | None:
        """The user a named key belongs to and its agent's name, or None if the key isn't active.

        That is, if it's unknown, revoked or expired, or its agent is disabled. Raises
        if the database can't say. Also records when the key was last used, at most
        every five minutes; failing to record it doesn't refuse the key.
        """
        with self._pool.connection() as conn:
            with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
                # The owner isn't known yet: this shows only the row with this hash.
                cur.execute("SELECT set_config('app.key_hash', %s, true)", (key_hash,))
                cur.execute(_load_sql("agent_key_owner"), (key_hash,))
                row = cur.fetchone()
                if row is None:
                    return None
                owner_id = str(row["owner_id"])
                self._set_rls_context(cur, owner_id)
                cur.execute(_load_sql("agent_enabled"), (row["agent_id"], owner_id))
                agent = cur.fetchone()
                if agent is None:
                    return None
            if row["stale"]:
                try:
                    with conn.transaction(), conn.cursor() as cur:
                        self._set_rls_context(cur, owner_id)
                        cur.execute(_load_sql("touch_agent_key"), (row["id"], owner_id))
                except Exception:
                    logger.debug("Recording a key's use failed", exc_info=True)
            return owner_id, str(agent["name"])

    def log_tool_call(
        self,
        owner_id: str,
        tool: str,
        mode: str | None,
        platform: str | None = None,
        reply_characters: int | None = None,
    ) -> None:
        """Record one tool call. Fire-and-forget — failures are silent.

        Waits at most a second for a connection, so a database outage can't
        hold up the queue of calls waiting to be written.
        """
        try:
            with self._pool.connection(timeout=1) as conn, conn.transaction(), conn.cursor() as cur:
                self._set_rls_context(cur, owner_id)
                values = (owner_id, tool, mode, platform, reply_characters)
                cur.execute(_load_sql("log_tool_call"), values)
        except Exception:
            logger.debug("log_tool_call failed", exc_info=True)

    def get_tool_call_counts(self, owner_id: str, since: datetime) -> dict[str, dict[str, int]]:
        """Count an owner's tool calls since a time, per tool: list, full and other.

        ``other`` counts calls to tools that have no ``mode`` parameter. ``reply_characters``
        is the size of all the replies, left out if none was recorded.
        """
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(_load_sql("get_tool_call_counts"), (owner_id, since))
            return {
                row["tool"]: {
                    "list": row["list_calls"],
                    "full": row["full_calls"],
                    "other": row["other_calls"],
                    **_reply_size(row),
                }
                for row in cur.fetchall()
            }

    def get_caller_counts(self, owner_id: str, since: datetime) -> list[dict[str, Any]]:
        """Count an owner's tool calls since a time, per caller, most first.

        ``caller`` is None for calls whose caller isn't known. ``reply_characters`` is as in
        get_tool_call_counts.
        """
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(_load_sql("get_caller_counts"), (owner_id, since))
            return [
                {"caller": row["caller"], "calls": row["calls"], **_reply_size(row)}
                for row in cur.fetchall()
            ]

    def log_action(
        self,
        owner_id: str,
        entry_id: str,
        action: str,
        platform: str | None = None,
        detail: str | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Log an action taken because of an entry. Returns the action record.

        Returns {"status": "error", ...} if the entry doesn't exist.
        """
        # Validate entry exists and copy tags if not provided
        entry = self.get_entry_by_id(owner_id, entry_id, history=False)
        if entry is None:
            return {"status": "error", "message": f"Entry not found: {entry_id}"}
        if tags is None:
            tags = entry.tags
        now = now_utc()
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(
                _load_sql("log_action"),
                (owner_id, entry_id, now, platform, action, detail, json.dumps(tags)),
            )
            row = cur.fetchone()
        return {
            "id": row["id"] if row else None,
            "entry_id": entry_id,
            "timestamp": to_iso(now),
            "platform": platform,
            "action": action,
            "detail": detail,
            "tags": tags,
        }

    def get_reads(
        self,
        owner_id: str,
        entry_id: str | None = None,
        since: datetime | None = None,
        platform: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Get read history, optionally filtered."""
        clauses: list[psql.SQL] = [psql.SQL("owner_id = %s")]
        params: list[Any] = [owner_id]
        if entry_id:
            clauses.append(psql.SQL("entry_id = %s"))
            params.append(entry_id)
        if since:
            clauses.append(psql.SQL("timestamp >= %s"))
            params.append(since)
        if platform:
            clauses.append(psql.SQL("platform = %s"))
            params.append(platform)
        where = psql.SQL(" AND ").join(clauses) if clauses else psql.SQL("1=1")
        limit_clause = psql.SQL("")
        if limit:
            limit_clause = psql.SQL(" LIMIT %s")
            params.append(int(limit))
        query = psql.SQL(_load_sql("get_reads")).format(where=where, limit_clause=limit_clause)
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(query, tuple(params))
            rows = cur.fetchall()
        return [
            {
                "id": r["id"],
                "entry_id": r["entry_id"],
                "timestamp": to_iso(r["timestamp"]),
                "platform": r["platform"],
                "tool_used": r["tool_used"],
            }
            for r in rows
        ]

    def get_actions(
        self,
        owner_id: str,
        entry_id: str | None = None,
        since: datetime | None = None,
        platform: str | None = None,
        tags: list[str] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Get action history, optionally filtered."""
        clauses: list[psql.SQL] = [psql.SQL("owner_id = %s")]
        params: list[Any] = [owner_id]
        if entry_id:
            clauses.append(psql.SQL("entry_id = %s"))
            params.append(entry_id)
        if since:
            clauses.append(psql.SQL("timestamp >= %s"))
            params.append(since)
        if platform:
            clauses.append(psql.SQL("platform = %s"))
            params.append(platform)
        if tags:
            for t in tags:
                clauses.append(psql.SQL("tags @> %s::jsonb"))
                params.append(json.dumps([t]))
        where = psql.SQL(" AND ").join(clauses) if clauses else psql.SQL("1=1")
        limit_clause = psql.SQL("")
        if limit:
            limit_clause = psql.SQL(" LIMIT %s")
            params.append(int(limit))
        query = psql.SQL(_load_sql("get_actions")).format(where=where, limit_clause=limit_clause)
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(query, tuple(params))
            rows = cur.fetchall()
        return [
            {
                "id": r["id"],
                "entry_id": r["entry_id"],
                "timestamp": to_iso(r["timestamp"]),
                "platform": r["platform"],
                "action": r["action"],
                "detail": r["detail"],
                "tags": r["tags"] if isinstance(r["tags"], list) else json.loads(r["tags"]),
            }
            for r in rows
        ]

    def get_unread(
        self, owner_id: str, since: datetime | None = None, limit: int | None = None
    ) -> list[Entry]:
        """Get entries with zero reads (optionally since a timestamp). Cleanup candidates."""
        since_clause = psql.SQL("")
        params: list[Any] = [owner_id]
        if since:
            since_clause = psql.SQL("AND t.last_read >= %s")
            params.append(since)
        limit_clause = psql.SQL("")
        if limit is not None:
            limit_clause = psql.SQL(" LIMIT %s")
            params.append(limit)
        query = psql.SQL(_load_sql("get_unread")).format(
            since_clause=since_clause, limit_clause=limit_clause
        )
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(query, params)
            return [self._row_to_entry(r) for r in cur.fetchall()]

    def get_activity(
        self,
        owner_id: str,
        since: datetime | None = None,
        platform: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Get combined read + action activity feed, chronologically."""
        clauses_r: list[psql.SQL] = [psql.SQL("owner_id = %s")]
        clauses_a: list[psql.SQL] = [psql.SQL("owner_id = %s")]
        params_r: list[Any] = [owner_id]
        params_a: list[Any] = [owner_id]
        if since:
            clauses_r.append(psql.SQL("timestamp >= %s"))
            clauses_a.append(psql.SQL("timestamp >= %s"))
            params_r.append(since)
            params_a.append(since)
        if platform:
            clauses_r.append(psql.SQL("platform = %s"))
            clauses_a.append(psql.SQL("platform = %s"))
            params_r.append(platform)
            params_a.append(platform)
        where_r = psql.SQL(" AND ").join(clauses_r) if clauses_r else psql.SQL("1=1")
        where_a = psql.SQL(" AND ").join(clauses_a) if clauses_a else psql.SQL("1=1")
        limit_clause = psql.SQL("")
        all_params = params_r + params_a
        if limit:
            limit_clause = psql.SQL("LIMIT %s")
            all_params.append(int(limit))
        query = psql.SQL(_load_sql("get_activity")).format(
            where_r=where_r, where_a=where_a, limit_clause=limit_clause
        )
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(query, tuple(all_params))
            rows = cur.fetchall()
        return [
            {
                "event_type": r["event_type"],
                "entry_id": r["entry_id"],
                "timestamp": to_iso(r["timestamp"]),
                "platform": r["platform"],
                "action": r["action"],
                "detail": r["detail"],
                "tags": r["tags"] if isinstance(r["tags"], list) else json.loads(r["tags"]),
            }
            for r in rows
        ]

    def get_read_counts(self, owner_id: str, entry_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Get read_count and last_read for a list of entry IDs. For list mode enrichment."""
        if not entry_ids:
            return {}
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(_load_sql("get_read_counts"), (owner_id, entry_ids))
            rows = cur.fetchall()
        result: dict[str, dict[str, Any]] = {}
        for r in rows:
            result[r["entry_id"]] = {
                "read_count": r["read_count"],
                "last_read": to_iso(r["last_read"]),
            }
        return result

    # ------------------------------------------------------------------
    # Intentions
    # ------------------------------------------------------------------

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
        clauses: list[psql.SQL] = [psql.SQL("type = %s")]
        params: list[Any] = [EntryType.INTENTION.value]
        if state:
            clauses.append(psql.SQL("data->>'state' = %s"))
            params.append(state)
        if source:
            clauses.append(psql.SQL("source = %s"))
            params.append(source)
        if tags:
            for t in tags:
                clauses.append(psql.SQL("tags @> %s::jsonb"))
                params.append(json.dumps([t]))
        if entry_id is not None:
            clauses.append(psql.SQL("id = %s"))
            params.append(entry_id)
        where = psql.SQL(" AND ").join(clauses)
        return self._query_entries(owner_id, where, tuple(params), limit=limit, offset=offset)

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
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            entry = self._lock_entry(cur, owner_id, entry_id)
            if entry is None or entry.type != EntryType.INTENTION:
                return None
            old_state = entry.data.get("state", "pending")
            if from_state is not None and old_state != from_state:
                return None
            old_reason = entry.data.get("state_reason")
            now = now_utc()
            # Update state
            entry.data["state"] = new_state
            if reason:
                entry.data["state_reason"] = reason
            # The values from before
            changed: dict[str, Any] = {"state": old_state}
            if old_reason is not None:
                changed["state_reason"] = old_reason
            self._add_history(cur, owner_id, entry.id, now, changed)
            entry.updated = now
            cur.execute(
                _load_sql("update_intention_state"),
                (now, json.dumps(entry.data), entry.id, owner_id),
            )
        return entry

    def get_fired_intentions(self, owner_id: str) -> list[Entry]:
        """Get intentions whose deliver_at has passed and state is still pending.

        These are ready to be surfaced to the user. The caller (collator or
        server tool) is responsible for transitioning them to 'fired'.
        """
        now = now_utc()
        return self._query_entries(
            owner_id,
            psql.SQL(
                "type = %s AND data->>'state' = %s"
                " AND data->>'deliver_at' IS NOT NULL"
                " AND (data->>'deliver_at')::timestamptz <= %s"
            ),
            (EntryType.INTENTION.value, "pending", now),
        )

    # ------------------------------------------------------------------
    # Embeddings / semantic search
    # ------------------------------------------------------------------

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
        vector_literal = "[" + ",".join(str(v) for v in embedding) + "]"
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(
                _load_sql("upsert_embedding"),
                (owner_id, entry_id, model, dimensions, text_hash, vector_literal),
            )

    def get_entries_without_embeddings(
        self,
        owner_id: str,
        model: str,
        limit: int = 100,
    ) -> list[Entry]:
        """Find active entries that have no embedding for the given model.

        Excludes suppression entries (short-lived, not worth embedding).
        """
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(
                _load_sql("get_entries_without_embeddings"),
                (model, owner_id, EntryType.SUPPRESSION.value, limit),
            )
            return [self._row_to_entry(r) for r in cur.fetchall()]

    def get_stale_embeddings(
        self,
        owner_id: str,
        model: str,
        limit: int = 100,
    ) -> list[Entry]:
        """Find entries whose embedding text_hash differs from their current content.

        Returns entries that have an embedding but whose text has changed since
        it was generated. The caller should re-embed these entries. Looks through
        all embedded entries, a page at a time, until it has found ``limit``.
        """
        from .embeddings import compose_embedding_text as _compose
        from .embeddings import text_hash as _hash

        page_size = 500
        last_id = ""
        stale: list[Entry] = []
        while True:
            with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
                self._set_rls_context(cur, owner_id)
                cur.execute(
                    _load_sql("get_stale_embeddings"),
                    (model, owner_id, last_id, page_size),
                )
                rows = cur.fetchall()
            for r in rows:
                entry = self._row_to_entry(r)
                if _hash(_compose(entry)) != r["emb_text_hash"]:
                    stale.append(entry)
                    if len(stale) == limit:
                        return stale
            if len(rows) < page_size:
                return stale
            last_id = rows[-1]["id"]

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
        """Hybrid search: vector + FTS fused via Reciprocal Rank Fusion.

        Hits are sorted by fused relevance (RRF score).
        embedding=None searches by words only: no hit has a cosine.
        query_language is a regconfig for parsing query_text; None parses it
        in each entry's own language.
        ids, if given, limits the search to those entries.
        Each branch keeps max(50, limit) rows, so limit hits can come back
        even when only one branch finds them.
        Either branch may return zero rows — the CTE degrades gracefully.
        """
        vector_literal = (
            None if embedding is None else "[" + ",".join(str(v) for v in embedding) + "]"
        )

        # Build WHERE clauses shared by both CTE branches
        clauses: list[psql.SQL] = [
            psql.SQL("e.owner_id = %s"),
            psql.SQL("e.deleted IS NULL"),
        ]
        filter_params: list[Any] = [owner_id]
        if entry_type is not None:
            clauses.append(psql.SQL("e.type = %s"))
            filter_params.append(entry_type.value)
        if source is not None:
            clauses.append(psql.SQL("e.source = %s"))
            filter_params.append(source)
        if tags:
            for t in tags:
                clauses.append(psql.SQL("e.tags @> %s::jsonb"))
                filter_params.append(json.dumps([t]))
        if since is not None:
            clauses.append(psql.SQL("COALESCE(e.updated, e.created) >= %s"))
            filter_params.append(since)
        if until is not None:
            clauses.append(psql.SQL("COALESCE(e.updated, e.created) <= %s"))
            filter_params.append(until)
        if ids is not None:
            clauses.append(psql.SQL("e.id = ANY(%s)"))
            filter_params.append(list(ids))
        if not include_expired:
            clauses.append(psql.SQL("(e.expires IS NULL OR e.expires > now())"))
        where = psql.SQL(" AND ").join(clauses)
        # At least the caller's limit, so one branch alone can fill it (#428), and
        # never fewer than 50.
        branch_limit = max(_MIN_BRANCH_LIMIT, limit)

        query = psql.SQL(_load_sql("semantic_search")).format(where=where)

        # Positional params match the SQL template after {where} expansion:
        #   1: query_vector (vector_hits distance)
        #   2: model (embeddings JOIN)
        #   3: query_vector (NULL check)
        #   4: [filter_params for vector_hits WHERE]
        #   5: branch_limit (vector_hits)
        #   6: query_language (plainto_tsquery regconfig)
        #   7: query_text (plainto_tsquery input)
        #   8: owner_id (languages to parse the query in)
        #   9: [filter_params for lexical_hits WHERE — duplicated]
        #   10: branch_limit (lexical_hits)
        #   11: query_vector (cosine of each hit)
        #   12: model
        #   13: limit
        ordered_params: list[Any] = [
            vector_literal,
            model,
            vector_literal,
            *filter_params,
            branch_limit,
            query_language,
            query_text,
            owner_id,
            *filter_params,
            branch_limit,
            vector_literal,
            model,
            limit,
        ]

        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(query, tuple(ordered_params))
            rows = cur.fetchall()
        return SearchResults(
            [
                SearchHit(
                    self._row_to_entry(r), float(r["similarity"]), r["cosine"], r["word_match"]
                )
                for r in rows
            ],
            rows[0]["best_cosine"] if rows else None,
            bool(rows and rows[0]["any_word_match"]),
        )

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
        """hybrid_search, as (entry, rrf_score) pairs."""
        results = self.hybrid_search(
            owner_id,
            embedding,
            model,
            query_text=query_text,
            query_language=query_language,
            entry_type=entry_type,
            source=source,
            tags=tags,
            since=since,
            until=until,
            limit=limit,
            ids=ids,
            include_expired=include_expired,
        )
        return [(hit.entry, hit.score) for hit in results.hits]

    def get_referencing_entries(self, owner_id: str, entry_id: str) -> list[Entry]:
        """Find active entries whose data.related_ids contains the given entry_id."""
        return self._query_entries(
            owner_id,
            psql.SQL("data->'related_ids' @> %s::jsonb"),
            (json.dumps([entry_id]),),
        )

    def find_schema(self, owner_id: str, logical_key: str) -> Entry | None:
        """Look up a schema, preferring caller-owned over _system-owned.

        Single query with CASE-based ORDER BY for predictable override
        semantics: caller's own version wins, _system is fallback.
        Soft-deleted entries are excluded.
        """
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(
                _load_sql("find_schema"),
                (logical_key, owner_id, owner_id),
            )
            row = cur.fetchone()
        return self._row_to_entry(row) if row else None

    def count_records_referencing(
        self, owner_id: str, schema_logical_key: str
    ) -> tuple[int, list[str]]:
        """Count and sample-id records referencing a schema version."""
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            return self._count_records(cur, owner_id, schema_logical_key)

    @staticmethod
    def _count_records(
        cur: psycopg.Cursor[dict[str, Any]], owner_id: str, schema_logical_key: str
    ) -> tuple[int, list[str]]:
        """Count records referencing a schema version, with the first few ids.

        Splits schema_logical_key on the last ':' to obtain schema_ref and version.
        schema_ref may itself contain ':' (e.g. "schema:edge-manifest:1.0.0").
        Matches data.schema_ref and data.schema_version in the record entries' JSONB.

        Invariant: schema_logical_key must be a `ref:version` composed by
        ``compose_schema_logical_key``. Empty ref or empty version would split
        into a non-matching query; empty version is blocked at register_schema,
        but we assert here as defense-in-depth since the store API is public.
        """
        ref, sep, version = schema_logical_key.rpartition(":")
        assert sep == ":", f"schema_logical_key must contain ':': {schema_logical_key!r}"
        assert ref, f"schema_logical_key has empty ref component: {schema_logical_key!r}"
        assert version, f"schema_logical_key has empty version component: {schema_logical_key!r}"
        cur.execute(_load_sql("count_records_referencing"), (owner_id, ref, version))
        count_row = cur.fetchone()
        count = int(count_row["cnt"]) if count_row else 0
        if count == 0:
            return (0, [])
        cur.execute(_load_sql("list_records_referencing_ids"), (owner_id, ref, version))
        return (count, [str(r["id"]) for r in cur.fetchall()])

    # ------------------------------------------------------------------
    # User operations (for OAuth auto-provisioning)
    # ------------------------------------------------------------------

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        """Look up a user by ID. Returns dict or None if not found."""
        with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(_load_sql("get_user"), (user_id,))
            return cur.fetchone()

    def has_blank_entries(self) -> bool:
        """Whether anything has a blank owner."""
        with (
            self._pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=tuple_row) as cur,
        ):
            return has_blank(cur)

    def adopt_blank_entries(self, owner_id: str) -> Moved:
        """Give entries with a blank owner to this one."""
        with (
            self._pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=tuple_row) as cur,
        ):
            return adopt_blank(cur, owner_id)

    def count_unclaimed_entries(self, owner_id: str) -> int:
        """How many entries an owner has whom nobody signs in as; 0 if somebody does."""
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            return 0 if signs_in(cur, owner_id) else count_entries(cur, owner_id)

    def create_user_if_not_exists(
        self,
        user_id: str,
        email: str | None = None,
        display_name: str | None = None,
        oauth_subject: str | None = None,
        oauth_issuer: str | None = None,
    ) -> None:
        """Auto-provision a user on first OAuth login. No-op if user exists."""
        from .helpers import canonical_email

        canon = canonical_email(email) if email else None
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute(
                _load_sql("create_user_auto"),
                (user_id, email, canon, display_name, oauth_subject, oauth_issuer),
            )

    def get_user_by_oauth(self, oauth_issuer: str, oauth_subject: str) -> dict[str, Any] | None:
        """Look up a user by OAuth identity. Returns dict or None."""
        with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(_load_sql("get_user_by_oauth"), (oauth_issuer, oauth_subject))
            return cur.fetchone()

    def link_oauth_identity(self, oauth_subject: str, oauth_issuer: str, email: str) -> str | None:
        """Link an OAuth identity to a pre-provisioned user matched by canonical email.

        Returns the user ID if linked, None if no matching user found.
        Only links if the user's oauth_subject is currently NULL (first-time link).
        Uses canonical_email for matching (handles Gmail dot/+tag variants).
        """
        from .helpers import canonical_email

        canon = canonical_email(email)
        with (
            self._pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            cur.execute(_load_sql("link_oauth_identity"), (oauth_subject, oauth_issuer, canon))
            row = cur.fetchone()
            return str(row["id"]) if row else None

    def link_oauth_identity_by_id(
        self, oauth_subject: str, oauth_issuer: str, user_id: str
    ) -> str | None:
        """Link an OAuth identity to the user with this id, if it has none yet.

        Returns the user ID if linked, None if there's no such user or it's linked already.
        """
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute(
                _load_sql("link_oauth_identity_by_id"), (oauth_subject, oauth_issuer, user_id)
            )
            return user_id if cur.fetchone() else None

    def update_user_profile(
        self,
        user_id: str,
        email: str | None = None,
        display_name: str | None = None,
    ) -> None:
        """Update user profile fields if currently null (enrich on login)."""
        from .helpers import canonical_email as canon_fn

        canon = canon_fn(email) if email else None
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute(
                _load_sql("update_user_profile"),
                (user_id, email, canon, display_name),
            )

    def ping(self, timeout: float) -> None:
        """Run a trivial query; raise if the database can't answer.

        Waits at most ``timeout`` seconds for a pooled connection, so an exhausted
        pool fails the check rather than queueing it.
        """
        with self._pool.connection(timeout=timeout) as conn, conn.cursor() as cur:
            cur.execute(_load_sql("ping"))
            cur.fetchone()

    # ------------------------------------------------------------------
    # Approval requests
    # ------------------------------------------------------------------

    def create_approval_request(self, owner_id: str, action: str) -> dict[str, Any] | None:
        """Ask the user to approve an action. None if too many requests are waiting."""
        lock = int(hashlib.sha256(f"approval:{owner_id}".encode()).hexdigest(), 16) % 2**63
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (lock,))
            cur.execute(
                _load_sql("insert_approval_request"),
                (
                    make_id(),
                    owner_id,
                    owner_id,
                    action,
                    now_utc() + approvals.REQUEST_LIFETIME,
                    owner_id,
                    approvals.MAX_WAITING,
                ),
            )
            return cur.fetchone()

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
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(
                _load_sql("get_approval_requests"),
                (owner_id, request_id, request_id, waiting, waiting, limit, offset),
            )
            return cur.fetchall()

    def decide_approval_request(
        self, owner_id: str, request_id: str, state: Literal["declined", "canceled"]
    ) -> dict[str, Any] | None:
        """Decline or cancel a request. None if it isn't waiting any more, or doesn't exist.

        Only the user may decline: never call this with that from a tool.
        """
        if state not in ("declined", "canceled"):
            raise ValueError("Approving takes a code: use approve_request")
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(_load_sql("decide_approval_request"), (state, owner_id, request_id))
            return cur.fetchone()

    def approve_request(
        self, owner_id: str, request_id: str, check: Callable[[dict[str, Any]], Refused | None]
    ) -> tuple[Refused | None, dict[str, Any] | None]:
        """Approve a request and do what it asks for, if *check* accepts the user's code.

        *check* gets the user's codes, as in change_codes. Returns why it wasn't approved
        (None if it was) and the request as it is now (None with a refused code). Never
        call this from a tool: only the user may approve.
        """
        look = (owner_id, request_id, request_id, None, None, 1, 0)
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            with self._locked_codes(cur, owner_id) as codes:
                # Looked at first, so that a code isn't used up on an answered request.
                cur.execute(_load_sql("get_approval_requests"), look)
                row = cur.fetchone()
                if row is None:
                    return Refused("not_found"), None
                if row["state"] != "waiting":
                    return Refused("not_waiting"), row
                if refused := check(codes):
                    return refused, None
            try:
                # A transaction of its own: if the action fails, the request goes on
                # waiting, but the code stays used up.
                with conn.transaction():
                    cur.execute(
                        _load_sql("decide_approval_request"), ("approved", owner_id, request_id)
                    )
                    approved = cur.fetchone()
                    if approved is not None:
                        approvals.ACTIONS[approved["action"]].run(cur, owner_id)
                        return None, approved
            except Exception:
                if conn.closed:
                    raise  # an outage, not the action: all is undone, the code's use too
                logger.exception("The approved action %r failed", row["action"])
                return Refused("action_failed"), row
            # Canceled in this very moment, or deleted with the user.
            cur.execute(_load_sql("get_approval_requests"), look)
            row = cur.fetchone()
            return Refused("not_waiting" if row else "not_found"), row

    def create_site_session(
        self, owner_id: str, token_hash: str, expires: datetime, authenticated: datetime | None
    ) -> None:
        """Sign a browser in, and delete the owner's sessions that have ended."""
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(_load_sql("delete_expired_site_sessions"), (owner_id,))
            cur.execute(
                _load_sql("insert_site_session"), (token_hash, owner_id, expires, authenticated)
            )

    def get_site_session(self, token_hash: str) -> dict[str, Any] | None:
        """Who is signed in with a cookie, or None."""
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            # The owner isn't known yet: this shows only the row with this hash.
            cur.execute("SELECT set_config('app.session_hash', %s, true)", (token_hash,))
            cur.execute(_load_sql("site_session_user"), (token_hash,))
            return cur.fetchone()

    def delete_site_session(self, token_hash: str) -> None:
        """Sign a browser out."""
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            cur.execute("SELECT set_config('app.session_hash', %s, true)", (token_hash,))
            cur.execute(_load_sql("delete_site_session"), (token_hash,))

    def get_agents(self, owner_id: str) -> list[dict[str, Any]]:
        """A user's registered agents by name, each with its keys (never the keys themselves)."""
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            return self._agents(cur, owner_id)

    def add_agent(
        self, owner_id: str, name: str, kind: str
    ) -> tuple[Refused | None, dict[str, Any] | None]:
        """Register an agent: (why not, the agent as in get_agents)."""
        lock = int(hashlib.sha256(f"agents:{owner_id}".encode()).hexdigest(), 16) % 2**63
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            # One at a time, so that two at once can't both be the last that fits.
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (lock,))
            agent_id = str(uuid.uuid4())
            values = (agent_id, owner_id, name, kind, owner_id, MAX_AGENTS)
            cur.execute(_load_sql("insert_agent"), values)
            if cur.fetchone():
                return None, self._agents(cur, owner_id, agent_id)[0]
            taken = any(agent["name"] == name for agent in self._agents(cur, owner_id))
            return Refused("name_taken" if taken else "too_many_agents"), None

    def disable_agent(self, owner_id: str, agent_id: str) -> dict[str, Any] | None:
        """Turn an agent off, and so all its keys. Returns the agent; None if there isn't one."""
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(_load_sql("switch_agent"), (True, owner_id, agent_id))
            return next(iter(self._agents(cur, owner_id, agent_id)), None)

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
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            with self._locked_codes(cur, owner_id) as codes:
                cur.execute(_load_sql("lock_agent"), (owner_id, agent_id))
                agent = cur.fetchone()
                if agent is None:
                    return Refused("not_found"), None
                off = agent["disabled"] is not None
                if off and (refused := check(codes)):
                    return refused, None
            if off:
                cur.execute(_load_sql("switch_agent"), (False, owner_id, agent_id))
                self._add_notice(cur, owner_id, notice(agent["name"]))
            return None, self._agents(cur, owner_id, agent_id)[0]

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
        key_id, key = agent_keys.new_key()
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            with self._locked_codes(cur, owner_id) as codes:
                # Looked at first, so that a code isn't used up on an agent that can't have a key.
                cur.execute(_load_sql("lock_agent"), (owner_id, agent_id))
                agent = cur.fetchone()
                if agent is None:
                    return Refused("not_found"), None, ""
                if agent["disabled"]:
                    return Refused("agent_off"), None, ""
                if refused := check(codes):
                    return refused, None, ""
            values = (key_id, agent_keys.key_hash(key), owner_id, agent_id, days)
            cur.execute(_load_sql("insert_agent_key"), values)
            self._add_notice(cur, owner_id, notice(agent["name"]))
            return None, self._agent_key(cur, owner_id, agent_id, key_id), key

    def cancel_agent_key(self, owner_id: str, key_id: str) -> dict[str, Any] | None:
        """Cancel a key for good. Returns its entry; None if there's no such key."""
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(_load_sql("revoke_agent_key"), (owner_id, key_id))
            row = cur.fetchone()
            return self._agent_key(cur, owner_id, row["agent_id"], key_id) if row else None

    def _add_notice(self, cur: psycopg.Cursor[Any], owner_id: str, notice: Entry) -> None:
        """Add an entry in the server's own name, in the caller's transaction.

        If this fails, let the transaction fail too: its caller setting isn't put back then.
        """
        with caller.acting_as(caller.SERVER):
            self._set_rls_context(cur, owner_id)
            self._insert_entry(cur, owner_id, notice)
        self._set_rls_context(cur, owner_id)

    @staticmethod
    def _agents(
        cur: psycopg.Cursor[Any], owner_id: str, agent_id: str | None = None
    ) -> list[dict[str, Any]]:
        """The user's agents with their keys, or only the one with this id."""
        cur.execute(_load_sql("list_agents"), (owner_id, owner_id, agent_id, agent_id))
        return cur.fetchall()

    def _agent_key(
        self, cur: psycopg.Cursor[Any], owner_id: str, agent_id: str, key_id: str
    ) -> dict[str, Any]:
        """One key's entry, with its agent's name."""
        (agent,) = self._agents(cur, owner_id, agent_id)
        (entry,) = (key for key in agent["keys"] if key["id"] == key_id)
        return {**entry, "agent": agent["name"]}

    def get_codes_state(self, owner_id: str) -> dict[str, Any]:
        """codes_set_up, and approvals_locked_until (or None)."""
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            cur.execute(_load_sql("one_time_codes_state"), (owner_id,))
            return cur.fetchone() or {"codes_set_up": False, "approvals_locked_until": None}

    def change_codes(
        self, owner_id: str, work: Callable[[dict[str, Any]], T], notice: Entry | None = None
    ) -> T:
        """Run *work* on a user's codes with the row locked, and save what it changed.

        If *work* isn't refused, *notice* is saved with it.
        """
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            with self._locked_codes(cur, owner_id) as row:
                result = work(row)
            if notice and not isinstance(result, Refused):
                self._add_notice(cur, owner_id, notice)
            return result

    @staticmethod
    @contextmanager
    def _locked_codes(cur: psycopg.Cursor[Any], owner_id: str) -> Iterator[dict[str, Any]]:
        """A user's codes, locked until the transaction ends. Changes to them are saved."""
        cur.execute(_load_sql("lock_one_time_codes"), (owner_id,))
        row = cur.fetchone()
        assert row is not None
        yield row
        cur.execute(
            _load_sql("update_one_time_codes"),
            (
                row["secret"],
                row["last_step"],
                json.dumps(row["backup_codes"]),
                row["pending_secret"],
                row["pending_expires"],
                row["wrong_tries"],
                row["locked_until"],
                owner_id,
            ),
        )

    def clear(self, owner_id: str) -> None:
        with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            self._set_rls_context(cur, owner_id)
            # First, because approving a request locks them before anything else.
            cur.execute(_load_sql("clear_one_time_codes"), (owner_id,))
            cur.execute(_load_sql("clear_reads"), (owner_id,))
            cur.execute(_load_sql("clear_read_totals"), (owner_id,))
            cur.execute(_load_sql("clear_tool_calls"), (owner_id,))
            cur.execute(_load_sql("clear_actions"), (owner_id,))
            cur.execute(_load_sql("clear_embeddings"), (owner_id,))
            cur.execute(_load_sql("clear_entries"), (owner_id,))
            cur.execute(_load_sql("clear_entry_events"), (owner_id,))
            cur.execute(_load_sql("clear_approval_requests"), (owner_id,))
            cur.execute(_load_sql("clear_site_sessions"), (owner_id,))
