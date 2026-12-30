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

"""Named, revocable keys (#421): the commands, the sign-in check and the store."""

from __future__ import annotations

import asyncio
import gc
import json
import threading
import time
import zlib
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import psycopg
import pytest

import mcp_awareness.server as server_mod
from mcp_awareness import middleware
from mcp_awareness.agent_keys import is_well_formed, key_hash, new_key
from mcp_awareness.cli import _user_delete, _user_export, agent_main, token_main
from mcp_awareness.middleware import AuthMiddleware
from mcp_awareness.postgres_store import PostgresStore

from .test_cli import _ensure_users_table

_SECRET = "test-secret-for-named-keys-0123456789"
_SCOPE = {"type": "http", "client": ("192.0.2.1", 1)}


@pytest.fixture
def cli(
    store: PostgresStore,
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """Run mcp-awareness-token, or -agent if that comes first; returns (stdout, stderr)."""
    _ensure_users_table(pg_dsn)
    with psycopg.connect(pg_dsn) as conn:
        for user in ("alice", "bob"):
            conn.execute("INSERT INTO users (id) VALUES (%s) ON CONFLICT DO NOTHING", (user,))
        for owner, name in (("alice", "dev"), ("alice", "qa"), ("alice", "old"), ("bob", "bobs")):
            conn.execute(
                "INSERT INTO agents (id, owner_id, name, kind) VALUES (%s, %s, %s, 'ai-agent')",
                (f"{owner}-{name}", owner, name),
            )
    monkeypatch.setenv("AWARENESS_JWT_SECRET", _SECRET)
    monkeypatch.setenv("AWARENESS_DATABASE_URL", pg_dsn)
    monkeypatch.setattr(server_mod, "store", store)

    def run(*args: str) -> tuple[str, str]:
        main = agent_main if args[0] == "agent" else token_main
        monkeypatch.setattr("sys.argv", ["cli", *(args[1:] if main is agent_main else args)])
        capsys.readouterr()
        main()
        captured = capsys.readouterr()
        return captured.out.strip(), captured.err

    yield run
    with psycopg.connect(pg_dsn) as conn:
        conn.execute("DELETE FROM agent_keys")
        conn.execute("DELETE FROM agents")
        conn.execute("DELETE FROM users WHERE id IN ('alice', 'bob')")


def _key_id(token: str) -> str:
    return token.split("_")[1]


def _signed(**claims: Any) -> str:
    now = datetime.now(UTC)
    return jwt.encode(
        {"sub": "alice", "iat": now, "exp": now + timedelta(hours=1), **claims},
        _SECRET,
        algorithm="HS256",
    )


async def _request(token: str, path: str = "/m/mcp") -> tuple[int, dict[str, Any], dict[str, Any]]:
    """Send one request; returns status, the JSON reply and what the app saw."""
    seen: dict[str, Any] = {}
    sent: list[dict[str, Any]] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        seen["owner"] = server_mod._owner_ctx.get(None)
        seen["state"] = scope.get("state", {})
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b""}

    async def send(message: Any) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "path": path,
        "method": "POST",
        "headers": [(b"authorization", f"Bearer {token}".encode())],
    }
    await AuthMiddleware(app, _SECRET, mount_path="/m")(scope, receive, send)
    seen["headers"] = dict(sent[0]["headers"])
    return sent[0]["status"], json.loads(sent[1]["body"]), seen


class TestCommands:
    def test_create_prints_only_the_key_on_stdout(self, cli: Any, pg_dsn: str) -> None:
        out, err = cli("create", "--user", "alice", "--agent", "dev")
        assert is_well_formed(out)
        assert _key_id(out) in err
        assert out not in err

    def test_only_the_hash_is_stored(self, cli: Any, pg_dsn: str) -> None:
        out, _ = cli("create", "--user", "alice", "--agent", "dev")
        with psycopg.connect(pg_dsn) as conn:
            row = conn.execute("SELECT agent_keys::text, key_hash FROM agent_keys").fetchone()
        assert row is not None
        assert out.split("_")[2][:64] not in row[0]
        assert row[1] == key_hash(out)

    def test_create_needs_no_signing_secret(
        self, cli: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("AWARENESS_JWT_SECRET")
        assert is_well_formed(cli("create", "--user", "alice", "--agent", "dev")[0])

    def test_list_shows_state_but_never_the_key(self, cli: Any, pg_dsn: str) -> None:
        dev, _ = cli("create", "--user", "alice", "--agent", "dev")
        qa, _ = cli("create", "--user", "alice", "--agent", "qa")
        old, _ = cli("create", "--user", "alice", "--agent", "old")
        cli("create", "--user", "bob", "--agent", "bobs")
        cli("revoke", _key_id(qa), "--user", "alice")
        with psycopg.connect(pg_dsn) as conn:
            conn.execute(
                "UPDATE agent_keys SET expires = now() - interval '1 day' WHERE id = %s",
                (_key_id(old),),
            )
        out, _ = cli("list", "--user", "alice")
        lines = {line.split()[1]: line for line in out.splitlines()}
        assert set(lines) == {"dev", "qa", "old"}
        assert "active" in lines["dev"] and "last-used=never" in lines["dev"]
        assert "revoked" in lines["qa"]
        assert "expired" in lines["old"]
        assert dev not in out

    def test_list_dates_are_in_utc(self, cli: Any, pg_dsn: str) -> None:
        cli("create", "--user", "alice", "--agent", "dev")
        with psycopg.connect(pg_dsn) as conn:
            conn.execute(
                "UPDATE agent_keys SET expires = '2099-01-01 23:00+00', "
                "last_used = '2026-01-01 23:00+00'"
            )
            conn.execute("ALTER ROLE CURRENT_USER SET timezone = 'Pacific/Kiritimati'")
        try:
            out, _ = cli("list", "--user", "alice")
        finally:
            with psycopg.connect(pg_dsn) as conn:
                conn.execute("ALTER ROLE CURRENT_USER RESET timezone")
        assert "expires=2099-01-01" in out and "last-used=2026-01-01" in out

    @pytest.mark.parametrize(
        "args",
        [
            ("create", "--user", "alice", "--agent", "dev"),
            ("list", "--user", "alice"),
            ("agent", "list", "--user", "alice"),
        ],
    )
    def test_database_down_is_one_line(
        self,
        cli: Any,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        args: tuple[str, ...],
    ) -> None:
        monkeypatch.setenv("AWARENESS_DATABASE_URL", "postgresql://127.0.0.1:1/none")
        with pytest.raises(SystemExit) as exc:
            cli(*args)
        captured = capsys.readouterr()
        assert (exc.value.code, captured.out, captured.err.count("\n")) == (1, "", 1)
        assert "can't be reached" in captured.err

    def test_list_without_keys(self, cli: Any) -> None:
        assert cli("list", "--user", "alice")[0] == "No keys for 'alice'."

    def test_revoke_only_the_owners_key(self, cli: Any) -> None:
        token, _ = cli("create", "--user", "alice", "--agent", "dev")
        with pytest.raises(SystemExit):
            cli("revoke", _key_id(token), "--user", "bob")
        assert "active" in cli("list", "--user", "alice")[0]

    def test_revoking_twice_keeps_the_first_time(self, cli: Any, pg_dsn: str) -> None:
        token, _ = cli("create", "--user", "alice", "--agent", "dev")
        times = []
        for _ in range(2):
            cli("revoke", _key_id(token), "--user", "alice")
            with psycopg.connect(pg_dsn) as conn:
                times.append(conn.execute("SELECT revoked FROM agent_keys").fetchone())
        assert times[0] == times[1] != (None,)

    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (("--user", "nobody", "--agent", "dev"), "user 'nobody' not found"),
            (("--user", "alice", "--agent", "dve"), "agent add dve --user alice"),
            (("--user", "alice", "--agent", "bobs"), "has no agent 'bobs'"),
            (("--user", "alice", "--agent", "Dev"), "name must be"),
            (("--user", "alice", "--agent", "d\udcff"), "name must be"),
            (("--user", "alice", "--agent", "dev", "--expires", "soon"), "Invalid duration"),
            (("--user", "alice", "--agent", "dev", "--expires", "0d"), "more than zero"),
            (("--user", "alice", "--agent", "dev", "--expires", "9999999d"), "Error"),
        ],
    )
    def test_create_refuses(
        self, cli: Any, capsys: pytest.CaptureFixture[str], args: tuple[str, ...], message: str
    ) -> None:
        with pytest.raises(SystemExit) as exc:
            cli("create", *args)
        assert exc.value.code == 1
        captured = capsys.readouterr()
        assert message in captured.err
        assert captured.out == ""
        assert cli("list", "--user", "alice")[0] == "No keys for 'alice'."

    def test_the_old_command_still_makes_an_unnamed_token(self, cli: Any) -> None:
        out, _ = cli("--user", "alice", "--expires", "1d")
        assert set(jwt.decode(out, _SECRET, algorithms=["HS256"])) == {"sub", "iat", "exp"}

    def test_export_and_delete_include_keys(self, cli: Any, pg_dsn: str, tmp_path: Any) -> None:
        import argparse

        token, _ = cli("create", "--user", "alice", "--agent", "dev")
        cli("create", "--user", "bob", "--agent", "bobs")
        output = tmp_path / "alice.json"
        _user_export(pg_dsn, argparse.Namespace(user_id="alice", output=str(output)))
        text = output.read_text()
        exported = json.loads(text)
        assert [k["id"] for k in exported["agent_keys"]] == [_key_id(token)]
        assert [a["name"] for a in exported["agents"]] == ["dev", "old", "qa"]
        assert token not in text and key_hash(token) not in text
        _user_delete(pg_dsn, argparse.Namespace(user_id="alice", confirm=True))
        with psycopg.connect(pg_dsn) as conn:
            assert conn.execute("SELECT agent_id FROM agent_keys").fetchall() == [("bob-bobs",)]
            assert conn.execute("SELECT id FROM agents").fetchall() == [("bob-bobs",)]


class TestAgents:
    def test_register_list_and_make_a_key(self, cli: Any) -> None:
        cli("agent", "add", "nas.backup", "--user", "alice", "--kind", "script")
        assert cli("agent", "list", "--user", "alice")[0].splitlines() == [
            "dev  ai-agent  enabled",
            "nas.backup  script  enabled",
            "old  ai-agent  enabled",
            "qa  ai-agent  enabled",
        ]
        assert is_well_formed(cli("create", "--user", "alice", "--agent", "nas.backup")[0])

    def test_list_without_agents(self, cli: Any) -> None:
        assert cli("agent", "list", "--user", "nobody")[0] == "No agents for 'nobody'."

    def test_two_users_can_use_the_same_name(self, cli: Any) -> None:
        cli("agent", "add", "dev", "--user", "bob")
        assert "dev" in cli("agent", "list", "--user", "bob")[0]

    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (("add", "dev", "--user", "alice"), "already has an agent 'dev'"),
            (("add", "Dev Agent", "--user", "alice"), "name must be"),
            (("add", "dev\n", "--user", "alice"), "name must be"),
            (("add", "new", "--user", "nobody"), "user 'nobody' not found"),
            (("disable", "bobs", "--user", "alice"), "has no agent 'bobs'"),
        ],
    )
    def test_refuses(
        self, cli: Any, capsys: pytest.CaptureFixture[str], args: tuple[str, ...], message: str
    ) -> None:
        with pytest.raises(SystemExit) as exc:
            cli("agent", *args)
        assert exc.value.code == 1
        assert message in capsys.readouterr().err

    @pytest.mark.anyio
    async def test_disabling_stops_all_its_keys_and_only_its(self, cli: Any) -> None:
        dev = [cli("create", "--user", "alice", "--agent", "dev")[0] for _ in range(2)]
        qa, _ = cli("create", "--user", "alice", "--agent", "qa")
        cli("agent", "disable", "dev", "--user", "alice")
        assert [(await _request(key))[0] for key in (*dev, qa)] == [401, 401, 200]
        assert cli("list", "--user", "alice")[0].count("agent-disabled") == 2
        with pytest.raises(SystemExit):
            cli("create", "--user", "alice", "--agent", "dev")
        cli("revoke", _key_id(dev[0]), "--user", "alice")
        cli("agent", "enable", "dev", "--user", "alice")
        assert [(await _request(key))[0] for key in dev] == [401, 200]

    def test_disabling_twice_keeps_the_first_time(self, cli: Any, pg_dsn: str) -> None:
        times = []
        for _ in range(2):
            cli("agent", "disable", "dev", "--user", "alice")
            with psycopg.connect(pg_dsn) as conn:
                row = conn.execute("SELECT disabled FROM agents WHERE name = 'dev'").fetchone()
                times.append(row)
        assert times[0] == times[1] != (None,)

    def test_a_key_cannot_point_at_another_users_agent(self, cli: Any, pg_dsn: str) -> None:
        with (
            psycopg.connect(pg_dsn) as conn,
            pytest.raises(psycopg.errors.ForeignKeyViolation),
        ):
            conn.execute(
                "INSERT INTO agent_keys (id, key_hash, owner_id, agent_id, expires) "
                "VALUES ('k', 'h', 'bob', 'alice-dev', now())"
            )


class TestSignIn:
    @pytest.mark.anyio
    async def test_key_works_until_revoked(self, cli: Any) -> None:
        token, _ = cli("create", "--user", "alice", "--agent", "dev")
        status, _, seen = await _request(token)
        assert (status, seen["owner"]) == (200, "alice")
        cli("revoke", _key_id(token), "--user", "alice")
        status, body, seen = await _request(token)
        assert status == 401
        assert "revoked" in body["error"]
        assert "owner" not in seen

    @pytest.mark.anyio
    async def test_unknown_key_refused(self, cli: Any) -> None:
        """Right shape, but no such key: also with a real key's ID and another secret."""
        token, _ = cli("create", "--user", "alice", "--agent", "dev")
        _, other = new_key()
        body = f"awareness_{_key_id(token)}_{other.split('_')[2][:64]}"
        forged = body + f"{zlib.crc32(body.encode()):08x}"
        assert is_well_formed(forged)
        for key in (other, forged):
            status, _, seen = await _request(key)
            assert status == 401 and "owner" not in seen

    @pytest.mark.anyio
    async def test_mistyped_key_refused_without_a_lookup(
        self, cli: Any, store: PostgresStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fail(*_: Any) -> None:
            raise AssertionError("looked up")

        monkeypatch.setattr(store, "get_key_owner", fail)
        key = new_key()[1]
        typo = key[:-1] + ("0" if key[-1] != "0" else "1")
        for bad in (typo, key[:-1], key + "0", key.upper(), "awareness_", "awareness_\0"):
            assert (await _request(bad))[0] == 401

    @pytest.mark.anyio
    async def test_expiry_in_the_database_counts_too(self, cli: Any, pg_dsn: str) -> None:
        token, _ = cli("create", "--user", "alice", "--agent", "dev")
        with psycopg.connect(pg_dsn) as conn:
            conn.execute("UPDATE agent_keys SET expires = now()")
        assert (await _request(token))[0] == 401

    @pytest.mark.anyio
    async def test_key_of_a_deleted_user_refused(self, cli: Any, pg_dsn: str) -> None:
        token, _ = cli("create", "--user", "alice", "--agent", "dev")
        with psycopg.connect(pg_dsn) as conn:
            conn.execute("UPDATE users SET deleted = now() WHERE id = 'alice'")
        assert (await _request(token))[0] == 401

    @pytest.mark.anyio
    async def test_signed_token_needs_no_lookup(
        self, cli: Any, store: PostgresStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fail(*_: Any) -> None:
            raise AssertionError("looked up")

        monkeypatch.setattr(store, "get_key_owner", fail)
        for claims in ({}, {"jti": "made-by-another-tool"}):
            status, _, seen = await _request(_signed(**claims))
            assert (status, seen["owner"]) == (200, "alice")

    @pytest.mark.anyio
    async def test_database_down_is_a_503(
        self, cli: Any, store: PostgresStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fail(*_: Any) -> None:
            raise RuntimeError("db down")

        monkeypatch.setattr(store, "get_key_owner", fail)
        status, body, seen = await _request(new_key()[1])
        assert status == 503
        assert "db down" not in body["error"]
        assert seen["headers"][b"retry-after"] == b"5"
        assert "owner" not in seen

    @pytest.mark.anyio
    async def test_health_details_only_for_an_active_key(self, cli: Any) -> None:
        token, _ = cli("create", "--user", "alice", "--agent", "dev")
        marked = [(await _request(token, "/m/health"))[2]["state"]]
        cli("revoke", _key_id(token), "--user", "alice")
        marked.append((await _request(token, "/m/health"))[2]["state"])
        assert marked == [{middleware._AUTHENTICATED: True}, {}]

    @pytest.mark.anyio
    async def test_health_does_not_wait_for_a_hung_lookup(
        self, cli: Any, store: PostgresStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(middleware, "HEALTH_TIMEOUT", 0.05)
        monkeypatch.setattr(store, "get_key_owner", lambda *_: time.sleep(1))
        start = time.monotonic()
        status, _, seen = await _request(new_key()[1], "/m/health")
        # wait_for couldn't tell: a lookup on the event loop would block it too.
        assert time.monotonic() - start < 0.8
        assert (status, seen["state"]) == (200, {})


class TestLookupLimit:
    """Key lookups can't take every database connection."""

    @pytest.fixture
    def slow(self, cli: Any, store: PostgresStore, monkeypatch: pytest.MonkeyPatch) -> Any:
        """Make lookups hang until released; count how many run at once."""

        class Slow:
            release = threading.Event()
            running = 0
            most = 0
            lock = threading.Lock()

            def lookup(self, key_hash: str) -> tuple[str, str]:
                with self.lock:
                    self.running += 1
                    self.most = max(self.most, self.running)
                self.release.wait(10)
                with self.lock:
                    self.running -= 1
                return "alice", "dev"

        slow = Slow()
        slow.release = threading.Event()
        monkeypatch.setattr(store, "get_key_owner", slow.lookup)
        yield slow
        slow.release.set()

    @pytest.mark.anyio
    async def test_a_burst_leaves_room_for_others(self, slow: Any, store: PostgresStore) -> None:
        """Different keys, all hanging: most connections stay free."""
        app = AuthMiddleware(lambda *_: None, _SECRET)
        burst = [asyncio.create_task(app._key_owner(new_key()[1], _SCOPE)) for _ in range(12)]
        await asyncio.sleep(0.1)
        assert slow.running == middleware._MAX_KEY_LOOKUPS <= store._pool.max_size // 2
        slow.release.set()
        assert await asyncio.gather(*burst) == ["alice"] * 12
        assert slow.most == middleware._MAX_KEY_LOOKUPS

    @pytest.mark.anyio
    async def test_giving_up_does_not_free_a_running_lookup(
        self, slow: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """/health stops waiting for a hung lookup, but the lookup still counts."""
        monkeypatch.setattr(middleware, "HEALTH_TIMEOUT", 0.05)
        app = AuthMiddleware(lambda *_: None, _SECRET)
        token = new_key()[1]
        for _ in range(4):
            assert (
                await asyncio.gather(*(app._token_valid(token, _SCOPE) for _ in range(3)))
                == [False] * 3
            )
        assert slow.most == middleware._MAX_KEY_LOOKUPS
        slow.release.set()

    @pytest.mark.anyio
    async def test_waiting_too_long_is_refused(
        self, slow: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Whether for a turn or for the database's answer."""
        monkeypatch.setattr(middleware, "_KEY_LOOKUP_TIMEOUT", 0.05)
        app = AuthMiddleware(lambda *_: None, _SECRET)
        burst = (app._key_owner(new_key()[1], _SCOPE) for _ in range(5))
        refused = await asyncio.wait_for(asyncio.gather(*burst, return_exceptions=True), 1)
        assert [type(r) for r in refused] == [middleware._KeyLookupFailed] * 5
        assert slow.most == middleware._MAX_KEY_LOOKUPS
        warnings = [r for r in caplog.records if "can't be checked" in r.message]
        assert len(warnings) == 1  # Not one for each refused request.
        slow.release.set()
        monkeypatch.setattr(middleware, "_KEY_LOOKUP_TIMEOUT", 5)
        assert await app._key_owner(new_key()[1], _SCOPE) == "alice"

    @pytest.mark.anyio
    async def test_a_flood_of_failures_does_not_fill_the_log(
        self,
        cli: Any,
        store: PostgresStore,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        def fail(*_: Any) -> None:
            raise RuntimeError("db down")

        monkeypatch.setattr(store, "get_key_owner", fail)
        app = AuthMiddleware(lambda *_: None, _SECRET)
        for _ in range(5):
            with pytest.raises(middleware._KeyLookupFailed):
                await app._key_owner(new_key()[1], _SCOPE)
        assert caplog.text.count("RuntimeError: db down") == 1

    @pytest.mark.anyio
    async def test_a_failure_nobody_waits_for_is_quiet(
        self, cli: Any, store: PostgresStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A lookup that fails after /health gave up isn't reported as never retrieved."""

        def fail(*_: Any) -> None:
            time.sleep(0.15)
            raise RuntimeError("db down")

        monkeypatch.setattr(middleware, "HEALTH_TIMEOUT", 0.05)
        monkeypatch.setattr(store, "get_key_owner", fail)
        reported: list[Any] = []
        asyncio.get_running_loop().set_exception_handler(lambda _, ctx: reported.append(ctx))
        app = AuthMiddleware(lambda *_: None, _SECRET)
        assert await app._token_valid(new_key()[1], _SCOPE) is False
        await asyncio.sleep(0.3)
        gc.collect()
        assert reported == []


class TestLastUsed:
    def _used(self, dsn: str) -> Any:
        with psycopg.connect(dsn) as conn:
            row = conn.execute("SELECT last_used FROM agent_keys").fetchone()
        assert row is not None
        return row[0]

    def test_recorded_at_most_every_five_minutes(
        self, cli: Any, store: PostgresStore, pg_dsn: str
    ) -> None:
        key = key_hash(cli("create", "--user", "alice", "--agent", "dev")[0])
        assert store.get_key_owner(key) == ("alice", "dev")
        first = self._used(pg_dsn)
        assert first is not None
        store.get_key_owner(key)
        assert self._used(pg_dsn) == first
        with psycopg.connect(pg_dsn) as conn:
            conn.execute("UPDATE agent_keys SET last_used = now() - interval '6 minutes'")
        store.get_key_owner(key)
        assert self._used(pg_dsn) >= first

    def test_failing_to_record_does_not_refuse_the_key(
        self, cli: Any, store: PostgresStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import mcp_awareness.postgres_store as ps

        key = key_hash(cli("create", "--user", "alice", "--agent", "dev")[0])
        real = ps._load_sql
        monkeypatch.setattr(
            ps, "_load_sql", lambda n: "SELECT 1/0" if n == "touch_agent_key" else real(n)
        )
        assert store.get_key_owner(key) == ("alice", "dev")
