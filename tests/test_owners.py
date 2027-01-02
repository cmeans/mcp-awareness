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
"""Entries saved without signing in: whose they are, and giving them to a user."""

from __future__ import annotations

import json
import logging
import os
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import psycopg
import pytest

from mcp_awareness import owners
from mcp_awareness import server as server_mod
from mcp_awareness.cli import user_main
from mcp_awareness.owners import Clash, adopt_blank, default_owner, describe
from mcp_awareness.postgres_store import PostgresStore
from tests.test_rls_migration_safety import _upgrade_to, migration_test_dsn  # noqa: F401

OWNER_ROLE = "owners_test_role"


@pytest.mark.parametrize("blank", [None, "", "  "])
def test_blank_setting_counts_as_not_set(
    monkeypatch: pytest.MonkeyPatch, blank: str | None
) -> None:
    monkeypatch.setattr("getpass.getuser", lambda: "awareness")
    if blank is None:
        monkeypatch.delenv("AWARENESS_DEFAULT_OWNER", raising=False)
    else:
        monkeypatch.setenv("AWARENESS_DEFAULT_OWNER", blank)
    assert default_owner() == "awareness"


def test_setting_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWARENESS_DEFAULT_OWNER", "alice")
    assert default_owner() == "alice"


def test_no_username(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail() -> str:
        raise OSError("no such user")

    monkeypatch.setattr("getpass.getuser", fail)
    monkeypatch.setenv("AWARENESS_DEFAULT_OWNER", "")
    assert default_owner() == "system"


def _add(conn: Any, owner: str, **fields: Any) -> str:
    """Add an entry with one row in every table that belongs to it. Returns its id."""
    entry_id = uuid.uuid4().hex
    row = {"type": "note", "source": "src", "logical_key": None, "age": 1, "data": {}, **fields}
    conn.execute("SELECT set_config('app.current_user', %s, false)", (owner,))
    conn.execute(
        "INSERT INTO entries (id, owner_id, type, source, created, logical_key, data)"
        " VALUES (%s, %s, %s, %s, now() - make_interval(hours => %s), %s, %s)",
        (
            entry_id,
            owner,
            row["type"],
            row["source"],
            row["age"],
            row["logical_key"],
            json.dumps(row["data"]),
        ),
    )
    conn.execute("INSERT INTO reads (owner_id, entry_id) VALUES (%s, %s)", (owner, entry_id))
    conn.execute(
        "INSERT INTO actions (owner_id, entry_id, action) VALUES (%s, %s, 'x')", (owner, entry_id)
    )
    conn.execute(
        "INSERT INTO embeddings (owner_id, entry_id, model, dimensions, text_hash, embedding)"
        " SELECT %s, %s, 'm', 768, 'h', array_fill(0.1, ARRAY[768])::vector",
        (owner, entry_id),
    )
    return entry_id


def _owners(conn: Any, entry_id: str) -> set[str]:
    """Every owner found for an entry and what belongs to it."""
    found = set()
    for table, column in [("entries", "id")] + [
        (t, "entry_id") for t in (*owners._OF_ENTRIES, "read_totals")
    ]:
        rows = conn.execute(f"SELECT owner_id FROM {table} WHERE {column} = %s", (entry_id,))
        found |= {row[0] for row in rows}
    return found


def _trashed(conn: Any, entry_id: str) -> bool:
    row = conn.execute("SELECT deleted IS NOT NULL FROM entries WHERE id = %s", (entry_id,))
    return bool(row.fetchone()[0])


@pytest.fixture
def compose_dsn(migration_test_dsn: str, monkeypatch: pytest.MonkeyPatch) -> str:  # noqa: F811
    """A database as Docker Compose made it: everything has a blank owner."""
    monkeypatch.setenv("AWARENESS_DATABASE_URL", migration_test_dsn)
    monkeypatch.setenv("AWARENESS_DEFAULT_OWNER", "")
    monkeypatch.setattr("getpass.getuser", lambda: "awareness")
    _upgrade_to(migration_test_dsn, "head")
    with psycopg.connect(migration_test_dsn) as conn:
        for table in ("entries", "reads", "actions", "embeddings"):
            conn.execute(f"ALTER TABLE {table} ALTER COLUMN owner_id SET DEFAULT ''")
        conn.execute("DELETE FROM users WHERE id <> '_system'")
        conn.execute("INSERT INTO users (id) VALUES ('')")
    return migration_test_dsn


@pytest.fixture
def conn(compose_dsn: str) -> Iterator[Any]:
    with psycopg.connect(compose_dsn, autocommit=True) as connection:
        yield connection


@pytest.fixture
def start(compose_dsn: str, conn: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Starts the server on the database, as far as entries without an owner go."""
    opened = PostgresStore(compose_dsn)
    monkeypatch.setattr(server_mod, "store", opened)

    def run(owner: str = "awareness") -> None:
        monkeypatch.setattr(server_mod, "DEFAULT_OWNER", owner)
        server_mod._adopt_blank()

    yield run
    opened._pool.close()


def _users(conn: Any) -> set[str]:
    return {row[0] for row in conn.execute("SELECT id FROM users")}


class TestStart:
    def test_blank_entries_get_the_default_owner(
        self, start: Any, conn: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        note = _add(conn, "", source="", logical_key="k")
        health = _add(conn, "", type="status", source=owners.HEALTH_SOURCE)
        cleanup = _add(conn, "", type="preference", data={"key": "auto_cleanup", "scope": "g"})
        other = _add(conn, "bob", source="", logical_key="k")
        conn.execute("INSERT INTO tool_calls (owner_id, tool) VALUES ('', 't')")
        with caplog.at_level(logging.INFO):
            start()
        assert "Gave 3 entries that had a blank owner to 'awareness'" in caplog.text
        for moved in (note, health, cleanup):
            assert _owners(conn, moved) == {"awareness"}
        assert _owners(conn, other) == {"bob"}
        assert conn.execute("SELECT owner_id FROM tool_calls").fetchall() == [("awareness",)]
        assert "" not in _users(conn) and "awareness" in _users(conn)

    def test_rows_without_an_owner_get_it_too(self, start: Any, conn: Any) -> None:
        start()
        conn.execute(
            "INSERT INTO entries (id, type, source, created) VALUES ('demo', 'note', 's', now())"
        )
        conn.execute("INSERT INTO reads (entry_id) VALUES ('demo')")
        assert conn.execute("SELECT owner_id FROM entries").fetchone() == ("awareness",)
        assert conn.execute("SELECT owner_id FROM reads").fetchone() == ("awareness",)

    def test_what_an_earlier_version_adds_later(self, start: Any, conn: Any) -> None:
        start()
        late = _add(conn, "")
        start()
        assert _owners(conn, late) == {"awareness"}

    def test_totals_of_a_shared_entry_are_added_up(self, start: Any, conn: Any) -> None:
        """Entries of _system can be read by everyone, so both owners can have a total."""
        shared = _add(conn, "_system")
        for owner in ("", "", "awareness"):
            conn.execute("INSERT INTO reads (owner_id, entry_id) VALUES (%s, %s)", (owner, shared))
        start()
        query = "SELECT owner_id, read_count FROM read_totals WHERE entry_id = %s"
        assert dict(conn.execute(query, (shared,))) == {"_system": 1, "awareness": 3}

    def test_a_clash_stays_and_the_rest_moves(
        self, start: Any, conn: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        old, new = _add(conn, "", logical_key="k"), _add(conn, "alice", logical_key="k")
        free = _add(conn, "", logical_key="free")
        start("alice")
        assert f"'k' in 'src': they have {new}" in caplog.text
        assert _owners(conn, free) == {"alice"}
        assert _owners(conn, old) == {""}
        # What the message says to do
        conn.execute("UPDATE entries SET deleted = now() WHERE id = %s", (new,))
        start("alice")
        assert _owners(conn, old) == {"alice"}

    def test_trashed_entries_move_and_dont_clash(self, start: Any, conn: Any) -> None:
        old, new = _add(conn, "", logical_key="k"), _add(conn, "alice", logical_key="k")
        conn.execute("UPDATE entries SET deleted = now() WHERE id = %s", (old,))
        start("alice")
        assert _owners(conn, old) == {"alice"}
        assert _trashed(conn, old)
        assert not _trashed(conn, new)

    def test_other_databases_are_left_alone(
        self, start: Any, conn: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        conn.execute("UPDATE users SET id = 'alice' WHERE id = ''")
        note = _add(conn, "bob")
        with caplog.at_level(logging.INFO):
            start()
        assert _owners(conn, note) == {"bob"}
        assert "awareness" not in _users(conn)
        assert "blank owner" not in caplog.text

    def test_a_user_keeps_their_expired_entries(self, start: Any, conn: Any) -> None:
        conn.execute("INSERT INTO users (id, email) VALUES ('alice', 'alice@example.com')")
        cleanup = _add(conn, "", type="preference", data={"key": "auto_cleanup", "scope": "g"})
        note = _add(conn, "")
        start("alice")
        assert _trashed(conn, cleanup)
        assert _owners(conn, note) == {"alice"} and not _trashed(conn, note)
        assert not server_mod.store.has_blank_entries()

    def test_with_sign_in_a_clash_names_the_command(
        self, start: Any, conn: Any, caplog: pytest.LogCaptureFixture, monkeypatch: Any
    ) -> None:
        monkeypatch.setattr(server_mod, "AUTH_REQUIRED", True)
        for owner in ("", "awareness"):
            _add(conn, owner, logical_key="k")
        start()
        assert "claim <user> --confirm" in caplog.text

    def test_two_servers_at_once(self, start: Any, conn: Any) -> None:
        notes = [_add(conn, "") for _ in range(20)]
        with ThreadPoolExecutor(2) as pool:
            both = [
                pool.submit(server_mod.store.adopt_blank_entries, "awareness") for _ in range(2)
            ]
            assert sorted(one.result().total for one in both) == [0, 20]
        assert all(_owners(conn, note) == {"awareness"} for note in notes)

    def test_no_database_stops_the_start(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Down:
            def __getattr__(self, name: str) -> Any:
                raise psycopg.OperationalError("no database")

        monkeypatch.setattr(server_mod, "store", Down())
        with pytest.raises(psycopg.OperationalError):
            server_mod._adopt_blank()

    def test_a_failure_doesnt_stop_the_start(
        self,
        start: Any,
        conn: Any,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def fail(owner: str) -> Any:
            raise psycopg.errors.LockNotAvailable("busy")

        monkeypatch.setattr(server_mod.store, "adopt_blank_entries", fail)
        _add(conn, "")
        start()
        assert "The next start tries again" in caplog.text


def test_start_does_both_checks_before_prompts(monkeypatch: pytest.MonkeyPatch) -> None:
    done: list[str] = []
    for name in ("_adopt_blank", "_sync_custom_prompts", "_health_startup", "_warn_unclaimed"):
        monkeypatch.setattr(server_mod, name, lambda name=name, **kw: done.append(name))
    monkeypatch.setattr(server_mod, "_run", lambda: done.append("_run"))
    server_mod.main()
    assert done[:2] == ["_adopt_blank", "_sync_custom_prompts"]
    assert "_warn_unclaimed" in done[: done.index("_run")]


@pytest.fixture
def claim_db(start: Any, conn: Any) -> Any:
    start()
    conn.execute("INSERT INTO users (id, email) VALUES ('alice', 'alice@example.com')")
    return conn


def _claim(monkeypatch: pytest.MonkeyPatch, *args: str) -> None:
    monkeypatch.setattr("sys.argv", ["mcp-awareness-user", "claim", *args])
    user_main()


class TestClaim:
    def test_counts_first_and_moves_when_confirmed(
        self, claim_db: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        note = _add(claim_db, "awareness")
        health = _add(claim_db, "awareness", type="status", source=owners.HEALTH_SOURCE)
        _claim(monkeypatch, "alice")
        assert "would give 'alice' up to 1 entries" in capsys.readouterr().out
        assert _owners(claim_db, note) == {"awareness"}
        _claim(monkeypatch, "alice", "--confirm")
        assert "Gave 'alice' 1 entries" in capsys.readouterr().out
        assert _owners(claim_db, note) == {"alice"}
        assert _owners(claim_db, health) == {"awareness"}

    def test_deleting_expired_entries_stays_the_users_choice(
        self, claim_db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        data = {"key": "auto_cleanup", "scope": "global", "value": "true"}
        cleanup = _add(claim_db, "awareness", type="preference", data=data)
        other = _add(claim_db, "awareness", type="preference", data={"key": "k", "scope": "g"})
        _claim(monkeypatch, "alice", "--confirm")
        assert _owners(claim_db, cleanup) == {"awareness"}
        assert _owners(claim_db, other) == {"alice"}
        assert server_mod.store.count_unclaimed_entries("awareness") == 0

    def test_servers_own_status_replaces_nothing(
        self, claim_db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _add(claim_db, "awareness")
        _add(claim_db, "awareness", type="status", source=owners.HEALTH_SOURCE, age=1)
        theirs = _add(claim_db, "alice", type="status", source=owners.HEALTH_SOURCE, age=5)
        _claim(monkeypatch, "alice", "--confirm")
        assert not _trashed(claim_db, theirs)

    @pytest.mark.parametrize("kind", ["status", "alert"])
    @pytest.mark.parametrize("newer_moves", [True, False])
    def test_newer_report_stays(
        self, claim_db: Any, monkeypatch: pytest.MonkeyPatch, kind: str, newer_moves: bool
    ) -> None:
        data = {"alert_id": "a"}
        moving = _add(claim_db, "awareness", type=kind, data=data, age=1 if newer_moves else 3)
        there = _add(claim_db, "alice", type=kind, data=data, age=2)
        another = _add(claim_db, "alice", type="alert", data={"alert_id": "b"})
        _claim(monkeypatch, "alice", "--confirm")
        assert _trashed(claim_db, moving) is not newer_moves
        assert _trashed(claim_db, there) is newer_moves
        assert not _trashed(claim_db, another)
        assert _owners(claim_db, moving) == {"alice"}

    def test_trash_doesnt_replace_a_report(
        self, claim_db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        trashed = _add(claim_db, "alice", type="status", age=1)
        claim_db.execute("UPDATE entries SET deleted = now() WHERE id = %s", (trashed,))
        moving = _add(claim_db, "awareness", type="status", age=5)
        _claim(monkeypatch, "alice", "--confirm")
        assert not _trashed(claim_db, moving)

    def test_replaced_report_can_be_restored_as_it_was(
        self, claim_db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        old = _add(claim_db, "awareness", type="alert", data={"alert_id": "a"}, age=5)
        new = _add(claim_db, "alice", type="alert", data={"alert_id": "a"})
        when = "SELECT expires FROM entries WHERE id = %s"
        claim_db.execute("UPDATE entries SET expires = now() + interval '3 days'")
        before = claim_db.execute(when, (old,)).fetchone()
        _claim(monkeypatch, "alice", "--confirm")
        in_trash = claim_db.execute(
            "SELECT expires > now() + interval '29 days' FROM entries WHERE id = %s", (old,)
        )
        assert in_trash.fetchone() == (True,)
        caller = claim_db.execute(
            "SELECT caller->>'basis' FROM entry_events WHERE entry_id = %s AND op = 'delete'",
            (old,),
        )
        assert caller.fetchall() == [("server",)]
        # Not beside the newer one.
        assert server_mod.store.restore_by_id("alice", old).not_restored[0].other_id == new
        server_mod.store.soft_delete_by_id("alice", new)
        server_mod.store.restore_by_id("alice", old)
        assert claim_db.execute(when, (old,)).fetchone() == before

    def test_old_versions_move_too(self, claim_db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        entry_id = _add(claim_db, "awareness", data={"description": "v0"})
        server_mod.store.update_entry("awareness", entry_id, {"description": "v1"})
        _claim(monkeypatch, "alice", "--confirm")
        moved = server_mod.store.get_entry_by_id("alice", entry_id)
        assert [c["changed"] for c in moved.data["changelog"]] == [{"description": "v0"}]

    def test_same_preference_stays(
        self, claim_db: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pref = {"type": "preference", "source": "global"}
        old = _add(claim_db, "awareness", data={"key": "k", "scope": "global"}, **pref)
        new = _add(claim_db, "alice", data={"key": "k", "scope": "global"}, **pref)
        _add(claim_db, "alice", data={"key": "other", "scope": "global"}, **pref)
        _add(claim_db, "awareness", data={"key": "k2", "scope": "here"}, **pref)
        _add(claim_db, "alice", data={"key": "k2", "scope": "there"}, **pref)
        free = _add(claim_db, "awareness")
        _claim(monkeypatch, "alice", "--confirm")
        out = capsys.readouterr().out
        assert "1 stayed" in out and f"'k' in 'global': they have {new}" in out
        assert _owners(claim_db, old) == {"awareness"}
        assert _owners(claim_db, free) == {"alice"}

    @pytest.mark.parametrize("sign_in", ["email", "password_hash", "oauth_subject", "agent"])
    def test_never_takes_a_users_entries(
        self,
        claim_db: Any,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        sign_in: str,
    ) -> None:
        monkeypatch.setenv("AWARENESS_DEFAULT_OWNER", "bob")
        claim_db.execute("INSERT INTO users (id) VALUES ('bob')")
        if sign_in == "agent":
            claim_db.execute(
                "INSERT INTO agents (id, owner_id, name, kind) VALUES ('1', 'bob', 'b', 'script')"
            )
        else:
            claim_db.execute(f"UPDATE users SET {sign_in} = 'x' WHERE id = 'bob'")
        note = _add(claim_db, "bob")
        with pytest.raises(SystemExit):
            _claim(monkeypatch, "alice", "--confirm")
        assert "the entries are theirs" in capsys.readouterr().err
        assert _owners(claim_db, note) == {"bob"}

    def test_deleted_user_doesnt_count(
        self, claim_db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        claim_db.execute("UPDATE users SET email = 'x', deleted = now() WHERE id = 'awareness'")
        note = _add(claim_db, "awareness")
        _claim(monkeypatch, "alice", "--confirm")
        assert _owners(claim_db, note) == {"alice"}

    @pytest.mark.parametrize("owner", ["alice", "root"])
    def test_says_how_to_name_another_owner(
        self,
        claim_db: Any,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        owner: str,
    ) -> None:
        note = _add(claim_db, "awareness")
        monkeypatch.setenv("AWARENESS_DEFAULT_OWNER", owner)
        with pytest.raises(SystemExit):
            _claim(monkeypatch, "alice", "--confirm")
        assert "set AWARENESS_DEFAULT_OWNER to that owner" in capsys.readouterr().err
        monkeypatch.setenv("AWARENESS_DEFAULT_OWNER", "awareness")
        _claim(monkeypatch, "alice", "--confirm")
        assert _owners(claim_db, note) == {"alice"}

    def test_deadlock(
        self,
        claim_db: Any,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        def deadlock(*args: Any, **kwargs: Any) -> Any:
            raise psycopg.errors.DeadlockDetected("deadlock")

        _add(claim_db, "awareness")
        monkeypatch.setattr(owners, "move_entries", deadlock)
        with pytest.raises(SystemExit):
            _claim(monkeypatch, "alice", "--confirm")
        assert "database is busy" in capsys.readouterr().err

    @pytest.mark.parametrize("held", ["ROW EXCLUSIVE", "ACCESS SHARE"])
    def test_busy_database(
        self,
        claim_db: Any,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        held: str,
    ) -> None:
        note = _add(claim_db, "awareness")
        monkeypatch.setattr(owners, "LOCK_TIMEOUT", "100ms")
        with claim_db.transaction():
            claim_db.execute(f"LOCK TABLE entries IN {held} MODE")
            with pytest.raises(SystemExit):
                _claim(monkeypatch, "alice", "--confirm")
        assert "database is busy" in capsys.readouterr().err
        assert _owners(claim_db, note) == {"awareness"}


class TestWithoutSuperuser:
    """Row-level security applies to these roles, as on a managed database."""

    @pytest.fixture
    def as_role(
        self, claim_db: Any, compose_dsn: str, monkeypatch: pytest.MonkeyPatch
    ) -> Iterator[Any]:
        claim_db.execute(
            f"DO $$ BEGIN CREATE ROLE {OWNER_ROLE} LOGIN PASSWORD 'x';"
            " EXCEPTION WHEN duplicate_object THEN NULL; END $$"
        )
        claim_db.execute(f"GRANT ALL ON ALL TABLES IN SCHEMA public TO {OWNER_ROLE}")
        claim_db.execute(f"GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO {OWNER_ROLE}")
        monkeypatch.setenv(
            "AWARENESS_DATABASE_URL",
            psycopg.conninfo.make_conninfo(compose_dsn, user=OWNER_ROLE, password="x"),
        )
        yield claim_db
        claim_db.execute(f"REASSIGN OWNED BY {OWNER_ROLE} TO CURRENT_USER")
        claim_db.execute(f"DROP OWNED BY {OWNER_ROLE}")

    def _own_tables(self, conn: Any) -> None:
        for table in (
            "entries",
            *owners._OF_ENTRIES,
            "read_totals",
            "tool_calls",
            "users",
            "agents",
        ):
            conn.execute(f"ALTER TABLE {table} OWNER TO {OWNER_ROLE}")

    def _forced(self, conn: Any) -> Any:
        return conn.execute("SELECT count(*) FROM pg_class WHERE relforcerowsecurity").fetchone()

    def test_owner_of_the_tables(self, as_role: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        self._own_tables(as_role)
        before = self._forced(as_role)
        note = _add(as_role, "awareness", type="status")
        older = _add(as_role, "alice", type="status", age=5)
        _claim(monkeypatch, "alice", "--confirm")
        assert _owners(as_role, note) == {"alice"}
        assert _trashed(as_role, older)
        assert self._forced(as_role) == before

    def test_start_as_owner_of_the_tables(self, as_role: Any) -> None:
        self._own_tables(as_role)
        before = self._forced(as_role)
        as_role.execute("INSERT INTO users (id) VALUES ('')")
        note = _add(as_role, "")
        with psycopg.connect(os.environ["AWARENESS_DATABASE_URL"]) as conn, conn.cursor() as cur:
            assert adopt_blank(cur, "awareness") == (1, [])
        assert _owners(as_role, note) == {"awareness"}
        assert self._forced(as_role) == before

    def test_any_other_role(
        self, as_role: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        note = _add(as_role, "awareness")
        with pytest.raises(SystemExit):
            _claim(monkeypatch, "alice", "--confirm")
        assert "role that owns the tables" in capsys.readouterr().err
        assert _owners(as_role, note) == {"awareness"}


def test_long_list_of_clashes_is_cut() -> None:
    assert "and 5 more" in describe([Clash("k", "s", "id")] * 25)


class TestWarning:
    @pytest.fixture(autouse=True)
    def _sign_in_on(self, monkeypatch: pytest.MonkeyPatch, store: Any) -> Iterator[None]:
        monkeypatch.setattr(server_mod, "store", store)
        monkeypatch.setattr(server_mod, "AUTH_REQUIRED", True)
        monkeypatch.setattr(server_mod, "DEFAULT_OWNER", "leftover")
        yield
        store.clear("leftover")

    def _save(self, store: Any, owner: str) -> None:
        store.upsert_status(owner, "nas", [], {"metrics": {}})

    def test_says_who_has_entries(self, store: Any, caplog: pytest.LogCaptureFixture) -> None:
        self._save(store, "leftover")
        with caplog.at_level(logging.WARNING):
            server_mod._warn_unclaimed()
        assert "1 entries belong to 'leftover'" in caplog.text
        assert "claim <user>" in caplog.text

    def test_silent_without_any(self, store: Any, caplog: pytest.LogCaptureFixture) -> None:
        store.upsert_status("leftover", owners.HEALTH_SOURCE, [], {"metrics": {}})
        with caplog.at_level(logging.WARNING):
            server_mod._warn_unclaimed()
        assert caplog.text == ""

    def test_silent_if_somebody_signs_in_as_them(
        self, store: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        self._save(store, "leftover")
        store.create_user_if_not_exists("leftover", email="leftover@example.com")
        try:
            with caplog.at_level(logging.WARNING):
                server_mod._warn_unclaimed()
            assert caplog.text == ""
        finally:
            with store._pool.connection() as conn:
                conn.execute("DELETE FROM users WHERE id = 'leftover'")

    def test_silent_with_sign_in_off(
        self, store: Any, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(server_mod, "AUTH_REQUIRED", False)
        self._save(store, "leftover")
        with caplog.at_level(logging.WARNING):
            server_mod._warn_unclaimed()
        assert caplog.text == ""

    def test_a_failure_doesnt_stop_the_start(
        self, store: Any, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fail(owner: str) -> int:
            raise psycopg.OperationalError("down")

        monkeypatch.setattr(store, "count_unclaimed_entries", fail)
        server_mod._warn_unclaimed()
        assert "Couldn't check" in caplog.text
