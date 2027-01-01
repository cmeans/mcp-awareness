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

"""mcp-awareness-migrate on a database whose tables the server made itself."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta

import psycopg
import pytest

from mcp_awareness.postgres_store import PostgresStore
from mcp_awareness.schema import Entry, EntryType, make_id, now_utc
from tests.test_rls_migration_safety import migration_test_dsn  # noqa: F401

# Everything a migration can make, apart from data.
DESCRIBE = {
    "columns": "SELECT table_name, column_name, data_type, is_nullable, column_default,"
    " generation_expression FROM information_schema.columns WHERE table_schema = 'public'",
    "indexes": "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public'",
    "constraints": "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid)"
    " FROM pg_constraint WHERE connamespace = 'public'::regnamespace",
    "policies": "SELECT tablename, policyname, permissive, roles::text, cmd, qual, with_check"
    " FROM pg_policies",
    "row-level security": "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class"
    " WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'",
    "triggers": "SELECT pg_get_triggerdef(oid) FROM pg_trigger WHERE NOT tgisinternal",
    "functions": "SELECT proname, regexp_replace(prosrc, '\\s+', ' ', 'g') FROM pg_proc"
    " WHERE pronamespace = 'public'::regnamespace"
    " AND prolang = (SELECT oid FROM pg_language WHERE lanname = 'plpgsql')",
    "users": "SELECT id, display_name FROM users",
    "version": "SELECT version_num FROM alembic_version",
}


@pytest.fixture
def dsn(migration_test_dsn: str, monkeypatch: pytest.MonkeyPatch) -> str:  # noqa: F811
    monkeypatch.setenv("AWARENESS_DATABASE_URL", migration_test_dsn)
    # The tables' default owner is set when postgres_store is loaded.
    from mcp_awareness import postgres_store

    monkeypatch.setattr(postgres_store, "_DEFAULT_OWNER", "pat")
    monkeypatch.setenv("AWARENESS_DEFAULT_OWNER", "pat")
    return migration_test_dsn


@pytest.fixture
def migrate(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Callable[[], str]:
    """Runs the command and returns what it printed."""
    from mcp_awareness.migrate import main

    monkeypatch.setattr("sys.argv", ["mcp-awareness-migrate"])

    def run() -> str:
        main()
        return capsys.readouterr().out

    return run


def _describe(dsn: str) -> dict[str, set[tuple[object, ...]]]:
    with psycopg.connect(dsn) as conn:
        return {what: set(conn.execute(query).fetchall()) for what, query in DESCRIBE.items()}


def _start_server(dsn: str) -> PostgresStore:
    return PostgresStore(dsn, min_pool=1, max_pool=2)


def _note() -> Entry:
    return Entry(
        id=make_id(),
        type=EntryType.NOTE,
        source="test",
        tags=[],
        created=now_utc(),
        expires=None,
        data={"description": "a note"},
    )


def test_ends_up_like_a_migrated_database(dsn: str, migrate: Callable[[], str]) -> None:
    """If this fails after a new migration: change create_tables.sql, or
    protect_server_made_database.sql for policies, in the same way."""
    migrate()
    migrated = _describe(dsn)
    with psycopg.connect(dsn) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")

    store = _start_server(dsn)
    note = store.add("alice", _note())
    store._pool.close()
    assert "The server made this database" in migrate()
    made = _describe(dsn)
    for what, expected in migrated.items():
        assert made[what] == expected, what

    # What was saved is still there, and only for its owner.
    store = _start_server(dsn)
    assert store.get_entry_by_id("alice", note.id)
    assert store.get_entry_by_id("bob", note.id) is None
    store._pool.close()

    # From now on it's an ordinary migrated database.
    assert "The server made" not in migrate()


def test_after_stopping_halfway(dsn: str, migrate: Callable[[], str]) -> None:
    from mcp_awareness.migrate import complete

    _start_server(dsn)._pool.close()
    complete(dsn)  # and then it stopped, before the version was written
    assert "Migrations complete" in migrate()


def test_made_by_a_server_before_0_22(dsn: str) -> None:
    """Starting a newer server adds the column, so get_stats works again."""
    store = _start_server(dsn)
    with store._pool.connection() as conn:
        conn.execute("ALTER TABLE tool_calls DROP COLUMN reply_characters")
    store._pool.close()
    store = _start_server(dsn)
    store.log_tool_call("alice", "get_stats", None)
    counts = store.get_tool_call_counts("alice", now_utc() - timedelta(minutes=1))
    assert counts["get_stats"]["other"] == 1
    store._pool.close()


def test_made_by_a_server_that_is_too_old(dsn: str, migrate: Callable[[], str]) -> None:
    with psycopg.connect(dsn) as conn:
        conn.execute("CREATE TABLE entries (id TEXT PRIMARY KEY, owner_id TEXT, type TEXT)")
    with pytest.raises(SystemExit, match=r"older than 0\.17\.0"):
        migrate()
    with psycopg.connect(dsn) as conn:
        tables = conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        assert tables.fetchall() == [("entries",)]
