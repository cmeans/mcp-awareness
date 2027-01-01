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

import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import psycopg
import pytest

from mcp_awareness.migrate import complete_if_made_by_server, main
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


@pytest.mark.parametrize("left", ["no version", "no rows", "stamped", "a policy"])
def test_finishes_what_is_missing(dsn: str, migrate: Callable[[], str], left: str) -> None:
    """After it stopped halfway, ``--downgrade base``, or ``--stamp``, the old advice.

    A migration in 0.18.0 then makes a policy, without turning row-level security on.
    """
    migrate()
    migrated = _describe(dsn)
    with psycopg.connect(dsn) as conn:
        if left == "no version":
            conn.execute("DROP TABLE alembic_version")
        elif left == "no rows":
            conn.execute("DELETE FROM alembic_version")
        if left != "a policy":
            conn.execute("DROP POLICY owner_isolation ON entries")
        conn.execute("DROP POLICY owner_insert ON entries")
        conn.execute("DROP POLICY cleanup_lookup ON entries")
        conn.execute("ALTER TABLE entries NO FORCE ROW LEVEL SECURITY")
        conn.execute("ALTER TABLE entries DISABLE ROW LEVEL SECURITY")
        conn.execute("DROP POLICY owner_insert ON actions")
    assert "The server made this database" in migrate()
    assert _describe(dsn) == migrated


def test_stamped_by_a_server_before_0_17(
    dsn: str, migrate: Callable[[], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The migrations add what it lacks, and only then it can be completed."""
    migrate()
    migrated = _describe(dsn)
    with monkeypatch.context() as patch:
        patch.setattr("sys.argv", ["mcp-awareness-migrate", "--downgrade", "j5e6f7g8h9i0"])
        main()
    with psycopg.connect(dsn) as conn:
        for table, policy in conn.execute("SELECT tablename, policyname FROM pg_policies"):
            conn.execute(f"DROP POLICY {policy} ON {table}")
        for (table,) in conn.execute("SELECT tablename FROM pg_tables WHERE rowsecurity"):
            conn.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
            conn.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    assert "The server made this database" in migrate()
    assert _describe(dsn) == migrated
    assert "The server made" not in migrate()


def test_an_address_as_sqlalchemy_writes_it(
    dsn: str, migrate: Callable[[], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _start_server(dsn)._pool.close()
    address = dsn.replace("postgresql://", "postgresql+psycopg://")
    monkeypatch.setenv("AWARENESS_DATABASE_URL", address)
    assert "The server made this database" in migrate()
    assert "The server made" not in migrate()


def test_two_at_once(dsn: str) -> None:
    _start_server(dsn)._pool.close()
    stamped = []

    def stamp() -> None:
        stamped.append(1)
        with psycopg.connect(dsn) as conn:
            conn.execute("CREATE TABLE alembic_version (version_num TEXT)")
            conn.execute("INSERT INTO alembic_version VALUES ('x')")

    with ThreadPoolExecutor(3) as pool:
        for done in [pool.submit(complete_if_made_by_server, dsn, stamp) for _ in range(3)]:
            done.result()
    assert stamped == [1]


def test_waits_without_holding_other_tables(dsn: str) -> None:
    """So it can't get into a deadlock with a running server."""
    _start_server(dsn)._pool.close()
    held = (
        "SELECT count(*) FROM pg_locks WHERE granted AND mode = 'AccessExclusiveLock'"
        " AND relation = ANY(ARRAY['reads', 'actions', 'embeddings']::regclass[])"
    )
    waiting = "SELECT 1 FROM pg_locks WHERE NOT granted AND relation = 'tool_calls'::regclass"
    with (
        psycopg.connect(dsn) as busy,
        psycopg.connect(dsn, autocommit=True) as watch,
        ThreadPoolExecutor(1) as pool,
    ):
        busy.execute("SELECT 1 FROM tool_calls")
        running = pool.submit(complete_if_made_by_server, dsn, lambda: None)
        for _ in range(200):
            if seen := watch.execute(waiting).fetchone():
                break
            time.sleep(0.05)
        holds = watch.execute(held).fetchone()
        busy.rollback()
        running.result(30)
    assert seen
    assert holds == (0,)


def test_entries_comes_last(dsn: str) -> None:
    """Row-level security on it says that the database is finished."""
    _start_server(dsn)._pool.close()
    unfinished = (
        "SELECT relname FROM pg_class WHERE relkind = 'r' AND NOT relrowsecurity"
        " AND relnamespace = 'public'::regnamespace AND relname <> ALL(%s)"
    )
    waiting = "SELECT 1 FROM pg_locks WHERE NOT granted AND relation = 'entries'::regclass"
    others = ["users", "oauth_clients"]
    with (
        psycopg.connect(dsn) as busy,
        psycopg.connect(dsn, autocommit=True) as watch,
        ThreadPoolExecutor(1) as pool,
    ):
        busy.execute("SELECT 1 FROM entries")
        running = pool.submit(complete_if_made_by_server, dsn, lambda: None)
        for _ in range(200):
            if seen := watch.execute(waiting).fetchone():
                break
            time.sleep(0.05)
        left = watch.execute(unfinished, (others,)).fetchall()
        busy.rollback()
        running.result(30)
    assert seen
    assert left == [("entries",)]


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
