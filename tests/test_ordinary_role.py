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

"""A database whose account isn't a superuser, as with managed databases.

The whole database is made by that account, through the real migrations, so row-level security
applies to everything here. The other tests mostly connect as a superuser, which skips it.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import time
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest

from mcp_awareness import postgres_store
from mcp_awareness.postgres_store import PostgresStore
from mcp_awareness.schema import Entry, EntryType, make_id, now_utc
from tests.test_rls_migration_safety import migration_test_dsn  # noqa: F401

ROOT = Path(__file__).parent.parent
ROLE = "ordinary_account"


@pytest.fixture
def dsn(migration_test_dsn: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:  # noqa: F811
    """A new database after the migrations, owned by an ordinary account."""
    with psycopg.connect(migration_test_dsn, autocommit=True) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        conn.execute(
            f"DO $$ BEGIN CREATE ROLE {ROLE} LOGIN PASSWORD 'x';"
            " EXCEPTION WHEN duplicate_object THEN NULL; END $$"
        )
        conn.execute(f"GRANT ALL ON SCHEMA public TO {ROLE}")
    ordinary = psycopg.conninfo.make_conninfo(migration_test_dsn, user=ROLE, password="x")
    monkeypatch.setenv("AWARENESS_DATABASE_URL", ordinary)
    monkeypatch.setenv("AWARENESS_DEFAULT_OWNER", "pat")
    # The first migrations read the default owner when they're loaded, so run them as the
    # image does: in a process of their own.
    subprocess.run(["mcp-awareness-migrate"], cwd=ROOT, check=True, capture_output=True)
    yield ordinary
    with psycopg.connect(migration_test_dsn, autocommit=True) as conn:
        conn.execute(f"DROP OWNED BY {ROLE} CASCADE")


@pytest.fixture
def store(dsn: str) -> Iterator[PostgresStore]:
    opened = PostgresStore(dsn)
    yield opened
    opened._pool.close()


def _rows(dsn: str, owner: str, query: str) -> list[tuple[Any, ...]]:
    with psycopg.connect(dsn) as conn:
        conn.execute("SELECT set_config('app.current_user', %s, true)", (owner,))
        return conn.execute(query).fetchall()


def _age(dsn: str, owner: str, table: str, days: int) -> None:
    with psycopg.connect(dsn) as conn:
        conn.execute("SELECT set_config('app.current_user', %s, true)", (owner,))
        conn.execute(f"UPDATE {table} SET timestamp = timestamp - interval '{days} days'")


def _note(**changes: Any) -> Entry:
    fields: dict[str, Any] = {
        "id": make_id(),
        "type": EntryType.NOTE,
        "source": "test",
        "tags": [],
        "created": now_utc(),
        "expires": None,
        "data": {"description": "a note"},
    }
    return Entry(**{**fields, **changes})


class TestCleanup:
    def test_old_tool_calls(self, store: PostgresStore, dsn: str) -> None:
        for owner in ("alice", "bob"):
            store.log_tool_call(owner, "get_stats", None)
            _age(dsn, owner, "tool_calls", 91)
            store.log_tool_call(owner, "get_tags", None)
        store._do_cleanup()
        for owner in ("alice", "bob"):
            assert _rows(dsn, owner, "SELECT tool FROM tool_calls") == [("get_tags",)]

    def test_old_reads(
        self, store: PostgresStore, dsn: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Also when they take several batches."""
        monkeypatch.setattr(postgres_store, "_READ_CLEANUP_BATCH", 1)
        for owner in ("alice", "bob"):
            old = [store.add(owner, _note()).id for _ in range(2)]
            store.log_read(owner, old, "get_knowledge")
            _age(dsn, owner, "reads", 8)
            store.log_read(owner, [store.add(owner, _note()).id], "get_knowledge")
        store._do_cleanup()
        for owner in ("alice", "bob"):
            assert _rows(dsn, owner, "SELECT count(*) FROM reads") == [(1,)]
            # What was read, and how often, stays.
            assert _rows(dsn, owner, "SELECT sum(read_count) FROM read_totals") == [(3,)]

    def test_expired_entries_of_those_who_asked_for_it(
        self, store: PostgresStore, dsn: str
    ) -> None:
        data = {"key": "auto_cleanup", "value": "true", "scope": "global"}
        store.upsert_preference("alice", "auto_cleanup", "global", [], data)
        for owner in ("alice", "bob"):
            store.add(owner, _note(expires=now_utc() - timedelta(days=1)))
            store.add(owner, _note())
        store._do_cleanup()
        notes = "SELECT count(*) FROM entries WHERE type = 'note'"
        assert _rows(dsn, "alice", notes) == [(1,)]
        assert _rows(dsn, "bob", notes) == [(2,)]


def test_the_cleanup_lets_no_later_request_see_more(store: PostgresStore) -> None:
    """Its connection goes back to the pool, where a request gets it."""
    with store._pool.connection() as conn:
        with conn.transaction(), conn.cursor() as cur:
            store._see_every_owner(cur)
            during = cur.execute("SELECT current_setting('app.cleanup', true) AS now").fetchone()
        after = conn.execute("SELECT current_setting('app.cleanup', true) AS now").fetchone()
    assert during == {"now": "on"}
    assert after == {"now": ""}


def test_what_the_cleanup_can_see(store: PostgresStore, dsn: str) -> None:
    """Whose rows there are, and the one preference. It can't change anything that way."""
    store.add("alice", _note())
    store.upsert_preference("alice", "other", "global", [], {"key": "other", "value": "true"})
    data = {"key": "auto_cleanup", "value": "true", "scope": "global"}
    store.upsert_preference("alice", "auto_cleanup", "global", [], data)
    store.log_tool_call("alice", "get_stats", None)
    with psycopg.connect(dsn) as conn:
        keys = "SELECT data->>'key' FROM entries"
        assert conn.execute(keys).fetchall() == []
        conn.execute("SELECT set_config('app.cleanup', 'on', true)")
        assert conn.execute(keys).fetchall() == [("auto_cleanup",)]
        assert conn.execute("SELECT owner_id FROM tool_calls").fetchall() == [("alice",)]
        for change in (
            "UPDATE entries SET source = 'x'",
            "DELETE FROM entries",
            "UPDATE tool_calls SET tool = 'x'",
            "DELETE FROM tool_calls",
            "DELETE FROM reads",
        ):
            assert conn.execute(change).rowcount == 0
        conn.commit()
        assert conn.execute(keys).fetchall() == []  # only for that transaction


class TestDemoData:
    def _seed(self, capsys: pytest.CaptureFixture[str]) -> str:
        spec = importlib.util.spec_from_file_location("seed_demo", ROOT / "seed_demo.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.main()
        return capsys.readouterr().out

    def test_new_database(self, dsn: str, capsys: pytest.CaptureFixture[str]) -> None:
        assert "Demo data loaded" in self._seed(capsys)
        count = "SELECT count(*) FROM entries"
        [(seeded,)] = _rows(dsn, "pat", count)
        assert seeded > 5
        assert "used before" in self._seed(capsys)
        assert _rows(dsn, "pat", count) == [(seeded,)]

    def test_default_owner_changed_since_the_migrations(
        self, dsn: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The table's own default is still the old one, which may even be blank."""
        monkeypatch.setenv("AWARENESS_DEFAULT_OWNER", "robin")
        assert "Demo data loaded" in self._seed(capsys)
        owners = "SELECT DISTINCT owner_id FROM entries"
        assert _rows(dsn, "robin", owners) == [("robin",)]
        assert _rows(dsn, "pat", owners) == []

    def test_database_with_someone_elses_entries(
        self, store: PostgresStore, dsn: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """This account can't see them without saying whose they are."""
        store.add("alice", _note())
        assert "used before" in self._seed(capsys)
        assert _rows(dsn, "pat", "SELECT count(*) FROM entries") == [(0,)]


@pytest.mark.parametrize("seeding_works", [True, False])
def test_the_image_starts_the_server(tmp_path: Path, seeding_works: bool) -> None:
    """Even if the demo data can't be added."""
    for name, code in {
        "mcp-awareness-migrate": "echo migrated",
        "python": f"echo seeding; exit {int(not seeding_works)}",
        "mcp-awareness": "echo serving",
    }.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{code}\n")
        (tmp_path / name).chmod(0o755)
    path = f"{tmp_path}:{os.environ['PATH']}"
    done = subprocess.run(
        ["sh", ROOT / "docker-entrypoint.sh"], env={"PATH": path}, capture_output=True, text=True
    )
    assert done.returncode == 0
    assert done.stdout.endswith("serving\n")
    assert ("Couldn't add the demo data" in done.stdout) is not seeding_works


def test_the_migration_never_holds_two_tables(dsn: str, migration_test_dsn: str) -> None:  # noqa: F811
    """A server that's running can then not get into a deadlock with it."""
    env = {**os.environ, "AWARENESS_DATABASE_URL": dsn}

    def migrate(*arguments: str) -> subprocess.Popen[bytes]:
        return subprocess.Popen(["mcp-awareness-migrate", *arguments], cwd=ROOT, env=env)

    assert migrate("--downgrade", "0022_keep_read_totals").wait(60) == 0
    blocked = (
        "SELECT pid FROM pg_stat_activity WHERE datname = current_database()"
        " AND wait_event_type = 'Lock' AND query LIKE '%cleanup_lookup%'"
    )
    held = (
        "SELECT count(*) FROM pg_locks WHERE pid = %s AND granted"
        " AND relation IN ('reads'::regclass, 'tool_calls'::regclass)"
    )
    with (
        psycopg.connect(migration_test_dsn) as busy,
        psycopg.connect(migration_test_dsn, autocommit=True) as watch,
    ):
        busy.execute("LOCK TABLE entries IN ROW EXCLUSIVE MODE")  # as a server that's saving
        running = migrate()
        for _ in range(300):
            if waiting := watch.execute(blocked).fetchone():
                break
            time.sleep(0.1)
        assert waiting
        assert watch.execute(held, waiting).fetchone() == (0,)
        busy.rollback()
        assert running.wait(60) == 0
