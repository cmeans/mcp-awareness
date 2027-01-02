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

"""R3: migration-safety tests for row-level security.

Walks the Alembic migration path (N-1 → head) with two-tenant data seeded at
N-1, and asserts that tenant isolation still holds at head. This catches the
class of bugs where a future migration regresses an RLS policy, weakens a
`WITH CHECK` clause, renames `app.current_user`, adds a new owner-scoped
table without `ENABLE ROW LEVEL SECURITY`, or similar — failures no scanner
would catch at authoring time.

The most recent head migration today (`n9i0j1k2l3m4` — `_system`-schema
carve-out) is exactly the class of change this test protects against
regression for: it modifies an RLS policy. See `rls-harness-scope-2026-04-22`
(awareness id `1ec4e615`) for the full scope this PR closes.

Scope note: these tests use raw SQL (not PostgresStore) for seeding so that
the migration path is exercised against the real DB schema rather than
filtered through the application layer. PostgresStore at HEAD already gets
cross-tenant coverage in `test_rls.py`.

The helpers `RLS_TEST_ROLE`, `_provision_rls_role`, `_set_rls_ctx` mirror
those in `test_rls.py` by design — factoring them into a shared helper
module is a follow-up refactor (see tracking #359 body and CHANGELOG
wording about "reused fixture"). Duplication is intentional in this PR to
keep scope single-concern per CONTRIBUTING.md.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from mcp_awareness.postgres_store import PostgresStore

RLS_TEST_ROLE = "rls_test_role"
_RLS_TABLES = ("entries", "reads", "actions", "embeddings", "tool_calls")
_RLS_SEQUENCES = (
    "reads_id_seq",
    "actions_id_seq",
    "embeddings_id_seq",
    "tool_calls_id_seq",
)

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _provision_rls_role(conn: psycopg.Connection) -> None:
    """Idempotently create rls_test_role and grant the privileges every RLS
    test needs. Mirrors the helper in test_rls.py, but skips tool_calls and
    its sequence when the database is at a revision before o0j1k2l3m4n5."""
    with conn.cursor() as cur:
        cur.execute(
            "DO $$ BEGIN "
            f"IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='{RLS_TEST_ROLE}') THEN "
            f"  CREATE ROLE {RLS_TEST_ROLE} NOSUPERUSER NOBYPASSRLS NOINHERIT; "
            "END IF; END $$"
        )
        cur.execute(f"GRANT USAGE ON SCHEMA public TO {RLS_TEST_ROLE}")
        skip = set() if _has_tool_calls(cur) else {"tool_calls", "tool_calls_id_seq"}
        for table in _RLS_TABLES:
            if table not in skip:
                cur.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO {RLS_TEST_ROLE}")
        for seq in _RLS_SEQUENCES:
            if seq not in skip:
                cur.execute(f"GRANT USAGE, SELECT ON SEQUENCE {seq} TO {RLS_TEST_ROLE}")
        # From q2l3m4n5o6p7 on, changing an entry adds a row here.
        cur.execute("SELECT to_regclass('public.entry_events') IS NOT NULL")
        if cur.fetchone() == (True,):
            cur.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON entry_events TO {RLS_TEST_ROLE}")


def _has_tool_calls(cur: psycopg.Cursor[Any]) -> bool:
    cur.execute("SELECT to_regclass('public.tool_calls') IS NOT NULL")
    row = cur.fetchone()
    return bool(row and row[0])


def _set_rls_ctx(cur: psycopg.Cursor[Any], owner_id: str) -> None:
    """Switch the session to rls_test_role and set app.current_user."""
    cur.execute(f"SET LOCAL ROLE {RLS_TEST_ROLE}")
    cur.execute("SELECT set_config('app.current_user', %s, true)", (owner_id,))


def _alembic_config_for(dsn: str) -> Config:
    """Build an Alembic Config pointing at the repo's alembic.ini, with
    AWARENESS_DATABASE_URL set to the target DSN."""
    cfg = Config(str(_REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_REPO_ROOT / "alembic"))
    os.environ["AWARENESS_DATABASE_URL"] = dsn
    return cfg


def _upgrade_to(dsn: str, revision: str) -> None:
    cfg = _alembic_config_for(dsn)
    command.upgrade(cfg, revision)


def _head_and_n_minus_1() -> tuple[str, str]:
    cfg = _alembic_config_for("postgresql://unused/unused")  # DSN not read for walk
    sd = ScriptDirectory.from_config(cfg)
    revs = list(sd.walk_revisions())
    assert len(revs) >= 2, "need at least 2 migrations for migration-safety test"
    return revs[0].revision, revs[1].revision


@pytest.fixture
def migration_test_dsn(pg_container) -> str:
    """Create a dedicated database inside the shared pg_container, yield its
    DSN, drop it on cleanup.

    Isolating each migration-safety test into its own database means we can
    walk the migration path from scratch without touching any other test's
    data. Cost: ~0.5s overhead per test for CREATE/DROP DATABASE, which is
    an order of magnitude cheaper than standing up a second container.
    """
    superuser_url = pg_container.get_connection_url().replace(
        "postgresql+psycopg2://", "postgresql://"
    )
    test_db_name = f"rls_migration_test_{uuid.uuid4().hex[:12]}"

    # CREATE DATABASE must run outside a transaction
    with psycopg.connect(superuser_url, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(f'CREATE DATABASE "{test_db_name}"')

    parsed = urlparse(superuser_url)
    test_url = urlunparse(parsed._replace(path=f"/{test_db_name}"))

    yield test_url

    # Cleanup — terminate any hanging connections, then drop
    with psycopg.connect(superuser_url, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = %s AND pid <> pg_backend_pid()",
            (test_db_name,),
        )
        cur.execute(f'DROP DATABASE IF EXISTS "{test_db_name}"')


class TestRLSMigrationSafety:
    """R3: apply migrations N-1 → head with two-tenant data in flight,
    assert isolation holds across the boundary."""

    def test_owner_isolation_preserved_across_head_migration(self, migration_test_dsn: str) -> None:
        """alice's entry inserted at N-1 remains invisible to bob at head.

        The canonical tenant-isolation guarantee, verified on both sides of
        the migration boundary. If a future head migration weakens or
        removes the `owner_isolation` policy on `entries`, this test fails
        at the post-migration assertion rather than in production."""
        head_rev, n_minus_1 = _head_and_n_minus_1()

        _upgrade_to(migration_test_dsn, n_minus_1)

        # Provision the non-superuser test role and grants once migrations
        # through N-1 have created the target tables/sequences.
        with psycopg.connect(migration_test_dsn, autocommit=True) as conn:
            _provision_rls_role(conn)

        alice_entry_id = uuid.uuid4().hex

        # Seed alice's entry under the RLS role so the policy enforces
        # owner_id=alice on INSERT (matches production write path).
        with psycopg.connect(migration_test_dsn) as conn, conn.cursor() as cur:
            _set_rls_ctx(cur, "alice")
            cur.execute(
                "INSERT INTO entries "
                "(id, type, source, owner_id, tags, created, data, language) "
                "VALUES (%s, 'note', 'alice-src', 'alice', '[]'::jsonb, NOW(), "
                "%s::jsonb, 'simple')",
                (alice_entry_id, '{"description":"secret at N-1"}'),
            )
            conn.commit()

        # Pre-migration assertions
        self._assert_owner_sees_entry(migration_test_dsn, "alice", alice_entry_id, expected_count=1)
        self._assert_owner_sees_entry(migration_test_dsn, "bob", alice_entry_id, expected_count=0)

        # Apply the head migration
        _upgrade_to(migration_test_dsn, head_rev)

        # Post-migration assertions — invariant must hold
        self._assert_owner_sees_entry(
            migration_test_dsn,
            "alice",
            alice_entry_id,
            expected_count=1,
            hint="alice lost her entry across the head migration",
        )
        self._assert_owner_sees_entry(
            migration_test_dsn,
            "bob",
            alice_entry_id,
            expected_count=0,
            hint="bob can see alice's entry after the head migration — RLS regressed",
        )

    # NOTE: A companion test for the `_system`-schema carve-out migration
    # (`n9i0j1k2l3m4`) specifically — verifying that `_system`-owned schema
    # entries become visible to other owners after the migration applies —
    # was prototyped during R3 development but hit an unresolved interaction
    # between FORCE RLS, BYPASSRLS, and the `owner_insert` policy under
    # Postgres 17 that made the `_system`-row-seed path intractable inside
    # the test. Filed as a follow-up; the test above still protects against
    # the primary invariant (cross-tenant isolation holds across any
    # migration) which is the scope R3 promises.

    @staticmethod
    def _assert_owner_sees_entry(
        dsn: str,
        owner_id: str,
        entry_id: str,
        expected_count: int,
        hint: str = "",
    ) -> None:
        """SELECT COUNT(*) for entry_id as owner_id under the RLS test role."""
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            _set_rls_ctx(cur, owner_id)
            cur.execute("SELECT COUNT(*) FROM entries WHERE id = %s", (entry_id,))
            row = cur.fetchone()
            assert row is not None
            actual = row[0]
        msg = hint or (f"{owner_id} sees {actual} copies of {entry_id}, expected {expected_count}")
        assert actual == expected_count, msg


class TestToolCallsMigration:
    """The tool_calls migration (#473) upgrades with RLS and downgrades cleanly."""

    _REVISION = "o0j1k2l3m4n5"
    _PREVIOUS = "n9i0j1k2l3m4"

    @staticmethod
    def _table_exists(dsn: str) -> bool:
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.tool_calls') IS NOT NULL")
            row = cur.fetchone()
            assert row is not None
            return bool(row[0])

    def test_upgrade_and_downgrade(self, migration_test_dsn: str) -> None:
        _upgrade_to(migration_test_dsn, self._REVISION)
        assert self._table_exists(migration_test_dsn)

        with psycopg.connect(migration_test_dsn) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                "WHERE relname = 'tool_calls'"
            )
            assert cur.fetchone() == (True, True)
            cur.execute("SELECT policyname FROM pg_policies WHERE tablename = 'tool_calls'")
            assert {r[0] for r in cur.fetchall()} == {"owner_isolation", "owner_insert"}
            cur.execute("SELECT indexname FROM pg_indexes WHERE tablename = 'tool_calls'")
            assert "idx_tool_calls_owner_timestamp" in {r[0] for r in cur.fetchall()}

        # Under a non-superuser role, alice's call is hers alone.
        with psycopg.connect(migration_test_dsn, autocommit=True) as conn:
            _provision_rls_role(conn)
        with psycopg.connect(migration_test_dsn) as conn, conn.cursor() as cur:
            _set_rls_ctx(cur, "alice")
            cur.execute(
                "INSERT INTO tool_calls (owner_id, tool, mode) VALUES ('alice', 'search', 'list')"
            )
            conn.commit()
        for owner, expected in (("alice", 1), ("bob", 0)):
            with psycopg.connect(migration_test_dsn) as conn, conn.cursor() as cur:
                _set_rls_ctx(cur, owner)
                cur.execute("SELECT COUNT(*) FROM tool_calls")
                assert cur.fetchone() == (expected,)

        command.downgrade(_alembic_config_for(migration_test_dsn), self._PREVIOUS)
        assert not self._table_exists(migration_test_dsn)


class TestAgentKeysMigration:
    """The agents and agent_keys migration (#421) upgrades with RLS and downgrades cleanly."""

    _REVISION = "p1k2l3m4n5o6"
    _PREVIOUS = "o0j1k2l3m4n5"

    def test_upgrade_and_downgrade(self, migration_test_dsn: str) -> None:
        _upgrade_to(migration_test_dsn, self._REVISION)
        with psycopg.connect(migration_test_dsn, autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                "WHERE relname IN ('agents', 'agent_keys')"
            )
            assert cur.fetchall() == [(True, True)] * 2
            cur.execute("SELECT policyname FROM pg_policies WHERE tablename = 'agent_keys'")
            assert {r[0] for r in cur.fetchall()} == {
                "owner_isolation",
                "owner_insert",
                "key_lookup",
            }
            _provision_rls_role(conn)
            cur.execute(f"GRANT SELECT, INSERT, UPDATE ON agent_keys TO {RLS_TEST_ROLE}")
            cur.execute(f"GRANT SELECT, INSERT, UPDATE ON agents TO {RLS_TEST_ROLE}")
            cur.execute(f"GRANT SELECT ON users TO {RLS_TEST_ROLE}")

        # Under a non-superuser role, alice's key is hers alone.
        insert = (
            "INSERT INTO agent_keys (id, key_hash, owner_id, agent_id, expires) "
            "VALUES (%s, %s, 'alice', 'a1', now() + interval '1 day')"
        )
        with psycopg.connect(migration_test_dsn) as conn, conn.cursor() as cur:
            _set_rls_ctx(cur, "alice")
            cur.execute(
                "INSERT INTO agents (id, owner_id, name, kind) "
                "VALUES ('a1', 'alice', 'dev', 'ai-agent')"
            )
            cur.execute(insert, ("k1", "hash1"))
            cur.execute(insert, ("k2", "hash2"))
        for owner, expected in (("alice", 2), ("bob", 0)):
            with psycopg.connect(migration_test_dsn) as conn, conn.cursor() as cur:
                _set_rls_ctx(cur, owner)
                cur.execute("SELECT COUNT(*) FROM agent_keys")
                assert cur.fetchone() == (expected,)
                cur.execute("SELECT COUNT(*) FROM agents")
                assert cur.fetchone() == (expected // 2,)
        with (
            psycopg.connect(migration_test_dsn) as conn,
            conn.cursor() as cur,
            pytest.raises(psycopg.errors.InsufficientPrivilege),
        ):
            _set_rls_ctx(cur, "bob")
            cur.execute(insert, ("k3", "hash3"))

        self._check_lookup(migration_test_dsn)

        command.downgrade(_alembic_config_for(migration_test_dsn), self._PREVIOUS)
        with psycopg.connect(migration_test_dsn) as conn:
            row = conn.execute(
                "SELECT to_regclass('public.agent_keys'), to_regclass('public.agents')"
            ).fetchone()
        assert row == (None, None)

    @staticmethod
    def _check_lookup(dsn: str) -> None:
        """A key's hash opens its own row and no other, and nothing stays open after."""
        role_dsn = psycopg.conninfo.make_conninfo(dsn, options=f"-c role={RLS_TEST_ROLE}")
        with ConnectionPool(role_dsn, min_size=1, max_size=1) as pool:
            store = object.__new__(PostgresStore)  # Only its queries: no table setup.
            store._pool = pool
            assert store.get_key_owner("unknown") is None
            # Last, so that a setting left behind would show this row below.
            assert store.get_key_owner("hash1") == ("alice", "dev")
            with pool.connection() as conn:
                assert conn.execute("SELECT COUNT(*) FROM agent_keys").fetchone() == (0,)
            with pool.connection() as conn:
                conn.execute("SELECT set_config('app.key_hash', 'hash1', true)")
                assert conn.execute("SELECT id FROM agent_keys").fetchall() == [("k1",)]
                assert conn.execute("UPDATE agent_keys SET expires = now()").rowcount == 0
        with psycopg.connect(dsn) as conn:
            used = conn.execute("SELECT id FROM agent_keys WHERE last_used IS NOT NULL").fetchall()
        assert used == [("k1",)]


class TestEntryWritersMigration:
    """The migration that records who changed entries (#421)."""

    _REVISION = "q2l3m4n5o6p7"
    _PREVIOUS = "p1k2l3m4n5o6"
    _INSERT = (
        "INSERT INTO entries (id, owner_id, type, source, created) "
        "VALUES (%s, 'alice', 'note', 's', now())"
    )

    def test_upgrade_and_downgrade(self, migration_test_dsn: str) -> None:
        dsn = migration_test_dsn
        _upgrade_to(dsn, self._PREVIOUS)
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute(self._INSERT, ("old",))
        _upgrade_to(dsn, self._REVISION)
        with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
            _provision_rls_role(conn)
            cur.execute(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                "WHERE relname = 'entry_events'"
            )
            assert cur.fetchone() == (True, True)

        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            _set_rls_ctx(cur, "alice")
            cur.execute("""SELECT set_config('app.caller', '{"id": "dev"}', true)""")
            cur.execute(self._INSERT, ("new",))
            cur.execute("UPDATE entries SET source = 'x', updated = now()")
            cur.execute("SELECT id, created_by->>'id', updated_by->>'id' FROM entries ORDER BY id")
            assert cur.fetchall() == [("new", "dev", "dev"), ("old", None, "dev")]
            # Rows can be added and read, not changed.
            cur.execute("UPDATE entry_events SET caller = NULL")
            assert cur.rowcount == 0
        for owner, expected in (("alice", 3), ("bob", 0)):
            with psycopg.connect(dsn) as conn, conn.cursor() as cur:
                _set_rls_ctx(cur, owner)
                cur.execute("SELECT COUNT(*) FROM entry_events WHERE caller->>'id' = 'dev'")
                assert cur.fetchone() == (expected,)
        # Only the owner can delete them, as `mcp-awareness-user delete` does.
        for owner, deleted in (("bob", 0), ("alice", 3)):
            with psycopg.connect(dsn) as conn, conn.cursor() as cur:
                _set_rls_ctx(cur, owner)
                cur.execute("DELETE FROM entry_events")
                assert cur.rowcount == deleted

        command.downgrade(_alembic_config_for(dsn), self._PREVIOUS)
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.entry_events')")
            assert cur.fetchone() == (None,)
            cur.execute(self._INSERT, ("after",))  # no trigger left behind

    def test_same_as_a_new_database(self, migration_test_dsn: str, pg_dsn: str) -> None:
        """create_tables.sql and the migration make the same columns, triggers and functions."""
        _upgrade_to(migration_test_dsn, self._REVISION)
        PostgresStore(pg_dsn)

        def shape(dsn: str) -> list[object]:
            with psycopg.connect(dsn) as conn:
                return [
                    conn.execute(query).fetchall()
                    for query in (
                        "SELECT column_name, data_type, is_nullable FROM information_schema.columns"
                        " WHERE table_name = 'entry_events' OR column_name IN"
                        " ('created_by', 'updated_by') ORDER BY table_name, column_name",
                        "SELECT tgname, pg_get_triggerdef(oid) FROM pg_trigger"
                        " WHERE tgname LIKE 'entries_record%' ORDER BY 1",
                        "SELECT proname, regexp_replace(prosrc, '\\s+', ' ', 'g') FROM pg_proc"
                        " WHERE proname LIKE 'record_entry%' ORDER BY 1",
                    )
                ]

        assert shape(migration_test_dsn) == shape(pg_dsn)


class TestApprovalRequestsMigration:
    """The approval_requests migration."""

    _REVISION = "r3m4n5o6p7q8"
    _PREVIOUS = "q2l3m4n5o6p7"

    def test_upgrade_and_downgrade(self, migration_test_dsn: str) -> None:
        dsn = migration_test_dsn
        _upgrade_to(dsn, self._REVISION)
        with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
            _provision_rls_role(conn)
            cur.execute(
                f"GRANT SELECT, INSERT, UPDATE, DELETE ON approval_requests TO {RLS_TEST_ROLE}"
            )
            cur.execute(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                "WHERE relname = 'approval_requests'"
            )
            assert cur.fetchone() == (True, True)

        def as_owner(owner: str, query: str) -> int:
            with psycopg.connect(dsn) as conn, conn.cursor() as cur:
                _set_rls_ctx(cur, owner)
                cur.execute(query)
                return cur.rowcount

        insert = (
            "INSERT INTO approval_requests (id, owner_id, number, action, expires) "
            "VALUES ('r1', 'alice', 1, 'test', now() + interval '1 day')"
        )
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            as_owner("bob", insert)
        # A row can't be added already approved, or handed to someone else.
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            as_owner(
                "alice",
                "INSERT INTO approval_requests (id, owner_id, number, action, expires, state) "
                "VALUES ('r2', 'alice', 2, 'test', now() + interval '1 day', 'approved')",
            )
        assert as_owner("alice", insert) == 1
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            as_owner("alice", "UPDATE approval_requests SET owner_id = 'bob'")
        decline = "UPDATE approval_requests SET state = 'declined'"
        assert as_owner("bob", "SELECT id FROM approval_requests") == 0
        assert as_owner("bob", decline) == 0
        assert as_owner("alice", decline) == 1
        # An answer can't be changed.
        assert as_owner("alice", "UPDATE approval_requests SET state = 'approved'") == 0
        assert as_owner("bob", "DELETE FROM approval_requests") == 0
        assert as_owner("alice", "DELETE FROM approval_requests") == 1

        command.downgrade(_alembic_config_for(dsn), self._PREVIOUS)
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.approval_requests')")
            assert cur.fetchone() == (None,)

    def test_same_as_a_new_database(self, migration_test_dsn: str, pg_dsn: str) -> None:
        """create_tables.sql and the migration make the same table."""
        _upgrade_to(migration_test_dsn, self._REVISION)
        PostgresStore(pg_dsn)

        def shape(dsn: str) -> list[object]:
            with psycopg.connect(dsn) as conn:
                return [
                    conn.execute(query).fetchall()
                    for query in (
                        "SELECT column_name, data_type, is_nullable, column_default"
                        " FROM information_schema.columns"
                        " WHERE table_name = 'approval_requests' ORDER BY ordinal_position",
                        "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint"
                        " WHERE conrelid = 'approval_requests'::regclass ORDER BY 1",
                    )
                ]

        assert shape(migration_test_dsn) == shape(pg_dsn)


class TestSiteSessionsMigration:
    """The site_sessions migration."""

    _REVISION = "s4n5o6p7q8r9"
    _PREVIOUS = "r3m4n5o6p7q8"

    def test_upgrade_and_downgrade(self, migration_test_dsn: str) -> None:
        dsn = migration_test_dsn
        _upgrade_to(dsn, self._REVISION)
        with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
            _provision_rls_role(conn)
            # UPDATE too: a missing policy, not a missing grant, has to refuse it.
            cur.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON site_sessions TO {RLS_TEST_ROLE}")
            cur.execute(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                "WHERE relname = 'site_sessions'"
            )
            assert cur.fetchone() == (True, True)

        def run(query: str, owner: str = "", cookie: str = "") -> int:
            with psycopg.connect(dsn) as conn, conn.cursor() as cur:
                _set_rls_ctx(cur, owner)
                cur.execute("SELECT set_config('app.session_hash', %s, true)", (cookie,))
                cur.execute(query)
                return cur.rowcount

        insert = (
            "INSERT INTO site_sessions (token_hash, owner_id, expires) "
            "VALUES ('h1', 'alice', now() + interval '1 day'),"
            " ('h2', 'alice', now() + interval '1 day')"
        )
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            run(insert, "bob")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            run(insert, cookie="h1")
        assert run(insert, "alice") == 2
        see = "SELECT owner_id FROM site_sessions"
        assert [run(see, "alice"), run(see, "bob"), run(see)] == [2, 0, 0]
        assert [run(see, cookie="h1"), run(see, cookie="other")] == [1, 0]
        change = "UPDATE site_sessions SET expires = now() + interval '9 days'"
        assert [run(change, "alice"), run(change, cookie="h1")] == [0, 0]
        delete = "DELETE FROM site_sessions"
        assert [run(delete, "bob"), run(delete), run(delete, cookie="h1")] == [0, 0, 1]
        assert run(delete, "alice") == 1

        command.downgrade(_alembic_config_for(dsn), self._PREVIOUS)
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.site_sessions')")
            assert cur.fetchone() == (None,)


class TestOneTimeCodesMigration:
    """The one_time_codes migration."""

    _REVISION = "t5o6p7q8r9s0"
    _PREVIOUS = "s4n5o6p7q8r9"

    @staticmethod
    def _check_store(dsn: str) -> None:
        """The server's queries work in a role that RLS applies to, and leave nothing open."""
        with psycopg.connect(dsn) as conn:
            conn.execute(f"GRANT SELECT ON users TO {RLS_TEST_ROLE}")
            conn.execute("INSERT INTO users (id, display_name) VALUES ('alice', 'Alice')")
        role_dsn = psycopg.conninfo.make_conninfo(dsn, options=f"-c role={RLS_TEST_ROLE}")
        with ConnectionPool(
            role_dsn, min_size=1, max_size=1, kwargs={"row_factory": dict_row}
        ) as pool:
            store = object.__new__(PostgresStore)  # Only its queries: no table setup.
            store._pool = pool
            expires = datetime.now(UTC) + timedelta(days=1)
            store.create_site_session("alice", "h3", expires, expires)
            store.create_site_session("alice", "h4", expires, None)
            assert store.get_site_session("other") is None
            assert store.get_site_session("h3") == {
                "owner_id": "alice",
                "display_name": "Alice",
                "email": None,
                "authenticated": expires,
            }
            with pool.connection() as conn:
                assert conn.execute("SELECT * FROM site_sessions").fetchall() == []
            store.change_codes("alice", lambda row: row.update(secret="s", backup_codes=["b"]))
            assert store.get_codes_state("alice")["codes_set_up"] is True
            assert store.get_codes_state("bob")["codes_set_up"] is False
            asked = store.create_approval_request("alice", "test")
            assert asked is not None
            for owner, why in (("bob", "not_found"), ("alice", None)):
                refused, _ = store.approve_request(owner, asked["id"], lambda codes: None)
                assert (refused.code if refused else None) == why
            store.delete_site_session("h3")
            assert store.get_site_session("h3") is None
            assert store.get_site_session("h4") is not None

    def test_upgrade_and_downgrade(self, migration_test_dsn: str) -> None:
        dsn = migration_test_dsn
        _upgrade_to(dsn, self._REVISION)
        with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
            _provision_rls_role(conn)
            for table in ("site_sessions", "one_time_codes", "approval_requests"):
                cur.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO {RLS_TEST_ROLE}")
            cur.execute(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                "WHERE relname = 'one_time_codes'"
            )
            assert cur.fetchone() == (True, True)

        def run(query: str, owner: str = "") -> int:
            with psycopg.connect(dsn) as conn, conn.cursor() as cur:
                _set_rls_ctx(cur, owner)
                cur.execute(query)
                return cur.rowcount

        insert = "INSERT INTO one_time_codes (owner_id) VALUES ('carol')"
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            run(insert, "bob")
        assert run(insert, "carol") == 1
        for query in (
            "SELECT 1 FROM one_time_codes",
            "UPDATE one_time_codes SET wrong_tries = 0",
            "DELETE FROM one_time_codes",
        ):
            assert [run(query, "bob"), run(query), run(query, "carol")] == [0, 0, 1]
        self._check_store(dsn)

        command.downgrade(_alembic_config_for(dsn), self._PREVIOUS)
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.one_time_codes')")
            assert cur.fetchone() == (None,)

    def test_same_as_a_new_database(self, migration_test_dsn: str, pg_dsn: str) -> None:
        """create_tables.sql and the migration make the same table."""
        _upgrade_to(migration_test_dsn, self._REVISION)
        PostgresStore(pg_dsn)

        def shape(dsn: str) -> list[object]:
            with psycopg.connect(dsn) as conn:
                return [
                    conn.execute(query).fetchall()
                    for query in (
                        "SELECT table_name, column_name, data_type, is_nullable, column_default"
                        " FROM information_schema.columns"
                        " WHERE table_name IN ('site_sessions', 'one_time_codes')"
                        " ORDER BY table_name, ordinal_position",
                        "SELECT indexdef FROM pg_indexes"
                        " WHERE tablename IN ('site_sessions', 'one_time_codes') ORDER BY 1",
                    )
                ]

        assert shape(migration_test_dsn) == shape(pg_dsn)


def test_reply_sizes_migration(migration_test_dsn: str) -> None:
    """The release before can record calls with the column there, and without it again."""
    dsn = migration_test_dsn
    _upgrade_to(dsn, "t5o6p7q8r9s0")
    old = "INSERT INTO tool_calls (owner_id, tool, mode, platform) VALUES ('a', 't', NULL, NULL)"
    with psycopg.connect(dsn) as conn:
        conn.execute(old)
    _upgrade_to(dsn, "u6p7q8r9s0t1")
    with psycopg.connect(dsn) as conn:
        conn.execute(old)
        conn.execute("UPDATE tool_calls SET reply_characters = 5 WHERE id = 2")
        sizes = conn.execute("SELECT reply_characters FROM tool_calls ORDER BY id").fetchall()
        assert sizes == [(None,), (5,)]
    command.downgrade(_alembic_config_for(dsn), "t5o6p7q8r9s0")
    with psycopg.connect(dsn) as conn:
        conn.execute(old)
        assert conn.execute("SELECT count(*) FROM tool_calls").fetchone() == (3,)


class TestReadTotalsMigration:
    """The migration that keeps totals of an entry's reads (#599)."""

    _REVISION = "0022_keep_read_totals"
    _PREVIOUS = "u6p7q8r9s0t1"
    _READ = "INSERT INTO reads (owner_id, entry_id, timestamp) VALUES (%s, 'e', %s)"
    _TOTALS = (
        "SELECT owner_id, read_count, last_read::date::text FROM read_totals ORDER BY owner_id"
    )

    def test_upgrade_and_downgrade(self, migration_test_dsn: str) -> None:
        dsn = migration_test_dsn
        _upgrade_to(dsn, self._PREVIOUS)
        with psycopg.connect(dsn) as conn:
            conn.execute(
                "INSERT INTO entries (id, owner_id, type, source, created)"
                " VALUES ('e', 'alice', 'note', 's', now())"
            )
            for owner, day in (
                ("alice", "2026-01-02"),
                ("alice", "2026-01-01"),
                ("bob", "2026-01-03"),
            ):
                conn.execute(self._READ, (owner, day))
        # As the role that owns the tables, when it isn't a superuser.
        with psycopg.connect(dsn, autocommit=True) as conn:
            _provision_rls_role(conn)
            conn.execute(f"GRANT CREATE ON SCHEMA public TO {RLS_TEST_ROLE}")
            for (table,) in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            ).fetchall():
                conn.execute(f'ALTER TABLE "{table}" OWNER TO {RLS_TEST_ROLE}')
        _upgrade_to(f"{dsn}?options=-c%20role%3D{RLS_TEST_ROLE}", self._REVISION)
        with psycopg.connect(dsn) as conn:
            assert conn.execute(self._TOTALS).fetchall() == [
                ("alice", 2, "2026-01-02"),
                ("bob", 1, "2026-01-03"),
            ]
            assert conn.execute(
                "SELECT bool_and(relrowsecurity AND relforcerowsecurity) FROM pg_class"
                " WHERE relname IN ('reads', 'read_totals')"
            ).fetchone() == (True,)

        # A read logged as the release before does it counts too, for that owner only.
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            _set_rls_ctx(cur, "alice")
            cur.execute(self._READ, ("alice", "2026-01-04"))
            cur.execute("DELETE FROM reads")
            cur.execute(self._TOTALS)
            assert cur.fetchall() == [("alice", 3, "2026-01-04")]

        command.downgrade(_alembic_config_for(dsn), self._PREVIOUS)
        with psycopg.connect(dsn) as conn:
            assert conn.execute("SELECT to_regclass('read_totals')").fetchone() == (None,)
            conn.execute(self._READ, ("alice", "2026-01-05"))  # no trigger left behind

    def test_server_started_before_the_migration(self, migration_test_dsn: str) -> None:
        """It counts the reads before it deletes old ones, and the migration keeps that."""
        dsn = migration_test_dsn
        _upgrade_to(dsn, self._PREVIOUS)
        with psycopg.connect(dsn) as conn:
            conn.execute(
                "INSERT INTO entries (id, owner_id, type, source, created)"
                " VALUES ('e', 'alice', 'note', 's', now())"
            )
            for day in ("2026-01-01", "2026-01-02"):
                conn.execute(self._READ, ("alice", day))
        store = PostgresStore(dsn)
        store._cleanup_reads()
        assert store.get_reads("alice") == []
        store._pool.close()
        _upgrade_to(dsn, self._REVISION)
        with psycopg.connect(dsn) as conn:
            assert conn.execute(self._TOTALS).fetchall() == [("alice", 2, "2026-01-02")]
            forced = "SELECT relname FROM pg_class WHERE relforcerowsecurity ORDER BY 1"
            assert {("reads",), ("read_totals",)} <= set(conn.execute(forced).fetchall())

    def test_the_release_before_cant_deadlock(self, migration_test_dsn: str) -> None:
        """It logs reads one by one, so two calls can do it in opposite orders."""
        dsn = migration_test_dsn
        _upgrade_to(dsn, self._REVISION)
        log = "INSERT INTO reads (owner_id, entry_id) VALUES ('alice', %s)"
        with psycopg.connect(dsn) as first, psycopg.connect(dsn) as second:
            for entry_id in ("a", "b"):
                first.execute(
                    "INSERT INTO entries (id, owner_id, type, source, created)"
                    " VALUES (%s, 'alice', 'note', 's', now())",
                    (entry_id,),
                )
            first.commit()
            first.execute(log, ("a",))
            second.execute("SET lock_timeout = '300ms'")
            second.commit()
            # It waits at its first read already, and holds nothing the other one needs.
            with pytest.raises(psycopg.errors.LockNotAvailable):
                second.execute(log, ("b",))
            second.rollback()
            first.execute(log, ("b",))

    def test_same_as_a_new_database(self, migration_test_dsn: str, pg_dsn: str) -> None:
        _upgrade_to(migration_test_dsn, self._REVISION)
        PostgresStore(pg_dsn)

        def shape(dsn: str) -> list[object]:
            with psycopg.connect(dsn) as conn:
                return [
                    conn.execute(query).fetchall()
                    for query in (
                        "SELECT column_name, data_type, is_nullable FROM information_schema.columns"
                        " WHERE table_name = 'read_totals' ORDER BY column_name",
                        "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
                        " WHERE conrelid = 'read_totals'::regclass AND contype <> 'n' ORDER BY 1",
                        "SELECT pg_get_triggerdef(oid) FROM pg_trigger"
                        " WHERE tgname = 'reads_count'",
                        "SELECT regexp_replace(prosrc, '\\s+', ' ', 'g') FROM pg_proc"
                        " WHERE proname = 'count_reads'",
                    )
                ]

        assert shape(migration_test_dsn) == shape(pg_dsn)


def test_entry_history_up_and_down(migration_test_dsn: str) -> None:
    """The table keeps users apart, and going back loses no old version, even for a role that
    isn't a superuser."""
    dsn = migration_test_dsn
    _upgrade_to(dsn, "0024_entry_history")
    role = f"migrator_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
        _provision_rls_role(conn)
        cur.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON entry_history TO {RLS_TEST_ROLE}")
        for owner in ("alice", "bob"):
            cur.execute(
                "INSERT INTO entries (id, owner_id, type, source, created, updated, data)"
                """ VALUES (%s, %s, 'note', 's', now(), now(), '{"changelog": [3]}')""",
                (owner, owner),
            )
            cur.execute(
                "INSERT INTO entry_history (owner_id, entry_id, change)"
                " VALUES (%s, %s, '1'), (%s, %s, '2')",
                (owner, owner, owner, owner),
            )
        cur.execute("SELECT COUNT(*) FROM entry_events")
        events = cur.fetchone()
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        _set_rls_ctx(cur, "alice")
        cur.execute("SELECT DISTINCT entry_id FROM entry_history")
        assert cur.fetchall() == [("alice",)]
        cur.execute("UPDATE entry_history SET change = '0'")
        assert cur.rowcount == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            cur.execute(
                "INSERT INTO entry_history (owner_id, entry_id, change) VALUES ('bob', 'bob', '4')"
            )

    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(f"CREATE ROLE {role} LOGIN PASSWORD 'x' NOSUPERUSER NOBYPASSRLS")
        cur.execute(f"GRANT USAGE, CREATE ON SCHEMA public TO {role}")
        cur.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        for (table,) in cur.fetchall():
            cur.execute(f'ALTER TABLE "{table}" OWNER TO {role}')
    url = urlparse(dsn)
    as_role = urlunparse(url._replace(netloc=f"{role}:x@{url.hostname}:{url.port}"))
    command.downgrade(_alembic_config_for(as_role), "0023_cleanup_lookup")

    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("SELECT id, data->'changelog' FROM entries ORDER BY id")
        assert cur.fetchall() == [("alice", [1, 2, 3]), ("bob", [1, 2, 3])]
        cur.execute("SELECT relforcerowsecurity FROM pg_class WHERE relname = 'entries'")
        assert cur.fetchone() == (True,)
        cur.execute("SELECT COUNT(*) FROM entry_events")
        assert cur.fetchone() == events  # not recorded as a change
        cur.execute(f"DROP OWNED BY {role} CASCADE")
        cur.execute(f"DROP ROLE {role}")
