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

"""CLI entry points for user management, token generation, and secret generation."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import shlex
import sys
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, NoReturn

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse_duration(s: str) -> timedelta:
    """Parse '30d', '24h', '90d' etc."""
    if s.endswith("d"):
        return timedelta(days=int(s[:-1]))
    if s.endswith("h"):
        return timedelta(hours=int(s[:-1]))
    raise ValueError(f"Invalid duration: {s}. Use format like '30d' or '24h'")


def _canonical_email(email: str) -> str:
    """Normalize email for uniqueness: strip +tags, dots for gmail, lowercase."""
    from .helpers import canonical_email

    return canonical_email(email)


def _validate_phone(phone: str) -> str:
    """Validate and format phone to E.164."""
    import phonenumbers

    try:
        parsed = phonenumbers.parse(phone, None)
        if not phonenumbers.is_valid_number(parsed):
            raise ValueError(f"Invalid phone number: {phone}")
        return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
    except phonenumbers.NumberParseException as e:
        raise ValueError(f"Cannot parse phone number: {phone}") from e


def _get_dsn() -> str:
    """Get DSN from environment or exit with error."""
    dsn = os.environ.get("AWARENESS_DATABASE_URL")
    if not dsn:
        print("Error: AWARENESS_DATABASE_URL is required", file=sys.stderr)
        sys.exit(1)
    return dsn


# ---------------------------------------------------------------------------
# mcp-awareness-secret
# ---------------------------------------------------------------------------


def secret_main() -> None:
    """Generate a 256-bit JWT signing secret."""
    import secrets

    print(secrets.token_urlsafe(32))


# ---------------------------------------------------------------------------
# mcp-awareness-agent, mcp-awareness-token
# ---------------------------------------------------------------------------


_AGENT_KINDS = ("human", "ai-agent", "service", "script")


def _jwt_settings() -> tuple[str, str]:
    """The signing secret and algorithm, or exit with an error."""
    secret = os.environ.get("AWARENESS_JWT_SECRET")
    if not secret:
        print("Error: AWARENESS_JWT_SECRET environment variable is required", file=sys.stderr)
        sys.exit(1)
    return secret, os.environ.get("AWARENESS_JWT_ALGORITHM", "HS256")


def _set_owner(cur: Any, owner_id: str) -> None:
    """Let this transaction see one owner's rows, as row-level security requires."""
    cur.execute("SELECT set_config('app.current_user', %s, true)", (owner_id,))


def _require_user(cur: Any, user_id: str) -> None:
    """Set the owner for this transaction, or exit if there is no such user."""
    cur.execute("SELECT 1 FROM users WHERE id = %s AND deleted IS NULL", (user_id,))
    if cur.fetchone() is None:
        print(
            f"Error: user '{user_id}' not found. Check the name with: mcp-awareness-user list, "
            "or add the user with: mcp-awareness-user add",
            file=sys.stderr,
        )
        sys.exit(1)
    _set_owner(cur, user_id)


def _run(args: argparse.Namespace) -> None:
    """Run a subcommand, turning a database error into one line."""
    import psycopg

    try:
        args.run(args)
    except psycopg.Error as exc:
        reason = (str(exc).strip() or type(exc).__name__).splitlines()[0]
        print(f"Error: the database refused or can't be reached: {reason}", file=sys.stderr)
        sys.exit(1)


def _require_agent_name(name: str) -> None:
    """Exit with an error if this can't be an agent's name."""
    from .agent_keys import AGENT_NAME

    if not AGENT_NAME.fullmatch(name):
        print(
            "Error: an agent's name must be 1-64 lowercase letters, digits, '.', '_' or '-', "
            "starting with a letter or digit",
            file=sys.stderr,
        )
        sys.exit(1)


def _agent_add(args: argparse.Namespace) -> None:
    """Register an agent, script or service."""
    import psycopg

    _require_agent_name(args.name)
    with psycopg.connect(_get_dsn()) as conn, conn.cursor() as cur:
        _require_user(cur, args.user)
        cur.execute(
            "INSERT INTO agents (id, owner_id, name, kind) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (owner_id, name) DO NOTHING",
            (str(uuid.uuid4()), args.user, args.name, args.kind),
        )
        added = cur.rowcount
    if not added:
        print(f"Error: '{args.user}' already has an agent '{args.name}'", file=sys.stderr)
        sys.exit(1)
    print(f"Agent '{args.name}' ({args.kind}) registered for '{args.user}'.")


def _agent_list(args: argparse.Namespace) -> None:
    """List a user's agents by name."""
    import psycopg

    with psycopg.connect(_get_dsn()) as conn, conn.cursor() as cur:
        _set_owner(cur, args.user)
        cur.execute(
            "SELECT name, kind, disabled FROM agents WHERE owner_id = %s ORDER BY name",
            (args.user,),
        )
        rows = cur.fetchall()
    if not rows:
        print(f"No agents for '{args.user}'.")
    for name, kind, disabled in rows:
        print(f"{name}  {kind}  {'disabled' if disabled else 'enabled'}")


def _agent_switch(args: argparse.Namespace) -> None:
    """Disable or enable an agent, and so all its keys, from the next request on."""
    import psycopg

    disable = args.command == "disable"
    with psycopg.connect(_get_dsn()) as conn, conn.cursor() as cur:
        _set_owner(cur, args.user)
        cur.execute(
            "UPDATE agents SET disabled = CASE WHEN %s THEN COALESCE(disabled, now()) END "
            "WHERE owner_id = %s AND name = %s",
            (disable, args.user, args.name),
        )
        found = cur.rowcount
    if not found:
        print(f"Error: '{args.user}' has no agent '{args.name}'", file=sys.stderr)
        sys.exit(1)
    if disable:
        print(f"Agent '{args.name}' is disabled: none of its keys work.")
    else:
        print(f"Agent '{args.name}' is enabled: its keys work unless revoked or expired.")


def agent_main() -> None:
    """Agent registration CLI: add, list, disable, enable."""
    parser = argparse.ArgumentParser(
        prog="mcp-awareness-agent",
        description="Register the agents, scripts and services that act for a user. "
        "Then make keys for them with: mcp-awareness-token create",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add", help="Register an agent")
    add.add_argument("name", help="Its permanent name, such as dev-website")
    add.add_argument("--user", required=True, help="User it acts for")
    add.add_argument("--kind", choices=_AGENT_KINDS, default="ai-agent", help="What it is")
    add.set_defaults(run=_agent_add)
    list_p = sub.add_parser("list", help="List a user's agents")
    list_p.add_argument("--user", required=True, help="User ID")
    list_p.set_defaults(run=_agent_list)
    for command, text in (
        ("disable", "Stop all of an agent's keys"),
        ("enable", "Let a disabled agent's keys work again"),
    ):
        switch = sub.add_parser(command, help=text)
        switch.add_argument("name", help="Agent's name, as shown by list")
        switch.add_argument("--user", required=True, help="User ID")
        switch.set_defaults(run=_agent_switch)
    _run(parser.parse_args())


def _key_create(args: argparse.Namespace) -> None:
    """Make a named key: store its record, then print the key itself, once."""
    import psycopg

    from .agent_keys import key_hash, new_key

    _require_agent_name(args.agent)
    try:
        duration = _parse_duration(args.expires)
        if duration <= timedelta(0):
            raise ValueError("--expires must be more than zero")
        now = datetime.now(UTC)
        expires = now + duration
    except (ValueError, OverflowError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    key_id, key = new_key()
    with psycopg.connect(_get_dsn()) as conn, conn.cursor() as cur:
        _require_user(cur, args.user)
        cur.execute(
            "SELECT id, disabled FROM agents WHERE owner_id = %s AND name = %s",
            (args.user, args.agent),
        )
        agent = cur.fetchone()
        if agent is None:
            print(
                f"Error: '{args.user}' has no agent '{args.agent}'. Register it first with: "
                f"mcp-awareness-agent add {shlex.quote(args.agent)} "
                f"--user {shlex.quote(args.user)}",
                file=sys.stderr,
            )
            sys.exit(1)
        if agent[1] is not None:
            print(f"Error: agent '{args.agent}' is disabled", file=sys.stderr)
            sys.exit(1)
        cur.execute(
            "INSERT INTO agent_keys (id, key_hash, owner_id, agent_id, created, expires) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (key_id, key_hash(key), args.user, agent[0], now, expires),
        )
    # Only the key goes to stdout, so it can be piped straight into a keyring.
    print(
        f"Key {key_id} created for '{args.agent}', valid until {expires:%Y-%m-%d %H:%M} UTC. "
        "It isn't stored and won't be shown again.",
        file=sys.stderr,
    )
    print(key)


def _key_list(args: argparse.Namespace) -> None:
    """List a user's named keys, newest first."""
    import psycopg
    from psycopg.rows import dict_row

    with (
        psycopg.connect(_get_dsn(), row_factory=dict_row) as conn,
        conn.cursor() as cur,
    ):
        _set_owner(cur, args.user)
        cur.execute(
            "SELECT k.id, a.name AS agent, a.disabled, k.expires, k.revoked, k.last_used, "
            "k.expires <= now() AS expired "
            "FROM agent_keys k JOIN agents a ON a.id = k.agent_id "
            "WHERE k.owner_id = %s ORDER BY k.created DESC, k.id",
            (args.user,),
        )
        rows = cur.fetchall()
    if not rows:
        print(f"No keys for '{args.user}'.")
        return
    for row in rows:
        if row["revoked"]:
            state = "revoked"
        elif row["expired"]:
            state = "expired"
        else:
            state = "agent-disabled" if row["disabled"] else "active"
        # In UTC, as create prints it: the database may use another timezone.
        used = f"{row['last_used'].astimezone(UTC):%Y-%m-%d}" if row["last_used"] else "never"
        print(
            f"{row['id']}  {row['agent']}  {state}  "
            f"expires={row['expires'].astimezone(UTC):%Y-%m-%d}  last-used={used}"
        )


def _key_revoke(args: argparse.Namespace) -> None:
    """Revoke a key: the server refuses it from its next request on."""
    import psycopg
    from psycopg.rows import dict_row

    with (
        psycopg.connect(_get_dsn(), row_factory=dict_row) as conn,
        conn.cursor() as cur,
    ):
        _set_owner(cur, args.user)
        cur.execute(
            "UPDATE agent_keys SET revoked = COALESCE(revoked, now()) "
            "WHERE id = %s AND owner_id = %s "
            "RETURNING (SELECT name FROM agents WHERE agents.id = agent_id) AS agent",
            (args.key_id, args.user),
        )
        row = cur.fetchone()
    if row is None:
        print(f"Error: '{args.user}' has no key {args.key_id}", file=sys.stderr)
        sys.exit(1)
    print(f"Key {args.key_id} for '{row['agent']}' is revoked.")


def _key_main(argv: list[str]) -> None:
    """Named keys: create, list and revoke."""
    parser = argparse.ArgumentParser(
        prog="mcp-awareness-token", description="Manage named keys for agents, scripts and services"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create", help="Make a named key and print it once")
    create.add_argument("--user", required=True, help="User whose entries the key opens")
    create.add_argument("--agent", required=True, help="A registered agent's name")
    create.add_argument("--expires", default="90d", help="Lifetime (e.g., 30d, 24h, 90d)")
    create.set_defaults(run=_key_create)
    list_p = sub.add_parser("list", help="List a user's keys (never the keys themselves)")
    list_p.add_argument("--user", required=True, help="User ID")
    list_p.set_defaults(run=_key_list)
    revoke = sub.add_parser("revoke", help="Revoke a key")
    revoke.add_argument("key_id", help="Key ID, as shown by list")
    revoke.add_argument("--user", required=True, help="User ID")
    revoke.set_defaults(run=_key_revoke)
    _run(parser.parse_args(argv))


def token_main() -> None:
    """Generate a JWT for a user, or manage named keys (create, list, revoke)."""
    import jwt

    if len(sys.argv) > 1 and sys.argv[1] in ("create", "list", "revoke"):
        _key_main(sys.argv[1:])
        return

    parser = argparse.ArgumentParser(
        description="Generate an unnamed JWT for mcp-awareness, which can't be revoked. "
        "For a named key that can be, use: mcp-awareness-token create --help "
        "(also: list, revoke)."
    )
    parser.add_argument("--user", required=True, help="User ID (owner_id)")
    parser.add_argument("--expires", default="30d", help="Expiry (e.g., 30d, 24h, 90d)")
    args = parser.parse_args()

    secret, algorithm = _jwt_settings()

    # Parse expiry
    duration = _parse_duration(args.expires)
    now = datetime.now(UTC)
    payload = {
        "sub": args.user,
        "iat": now,
        "exp": now + duration,
    }
    token: str = jwt.encode(payload, secret, algorithm=algorithm)
    print(token)


# ---------------------------------------------------------------------------
# mcp-awareness-user subcommands
# ---------------------------------------------------------------------------


def _user_add(dsn: str, args: argparse.Namespace) -> None:
    """Add a new user."""
    import psycopg

    canonical = None
    if args.email:
        canonical = _canonical_email(args.email)

    phone = None
    if args.phone:
        phone = _validate_phone(args.phone)

    now = datetime.now(UTC)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO users
                (id, email, canonical_email, phone, display_name, timezone, created)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (
                args.user_id,
                args.email,
                canonical,
                phone,
                args.display_name,
                args.timezone,
                now,
            ),
        )
    print(f"User '{args.user_id}' created.")


def _user_list(dsn: str) -> None:
    """List all active users."""
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id, email, display_name, timezone, created FROM users WHERE deleted IS NULL"
        )
        rows = cur.fetchall()
    if not rows:
        print("No users found.")
        return
    for row in rows:
        parts = [row["id"]]
        if row.get("email"):
            parts.append(f"<{row['email']}>")
        if row.get("display_name"):
            parts.append(f"({row['display_name']})")
        parts.append(f"tz={row.get('timezone', 'UTC')}")
        print("  ".join(parts))


def _user_set_password(dsn: str, args: argparse.Namespace) -> None:
    """Set a user's password (interactive prompt)."""
    import psycopg
    from argon2 import PasswordHasher
    from zxcvbn import zxcvbn

    max_attempts = 3
    print("Password requirements: 14-128 characters, must be strong (no common patterns).")
    for attempt in range(1, max_attempts + 1):
        password = getpass.getpass(f"New password for '{args.user_id}': ")

        # Validate strength before asking for confirmation
        issues: list[str] = []
        if len(password) > 128:
            issues.append("Must be 128 characters or fewer.")
        if len(password) < 14:
            issues.append(f"Must be at least 14 characters (got {len(password)}).")

        if not issues:
            result = zxcvbn(password, user_inputs=[args.user_id])
            if result["score"] < 3:
                warning = result["feedback"].get("warning", "")
                if warning:
                    issues.append(warning)
                for s in result["feedback"].get("suggestions", []):
                    issues.append(s)
                if not issues:
                    issues.append("Password is too easily guessed.")

        if issues:
            print("Password does not meet requirements:", file=sys.stderr)
            for issue in issues:
                print(f"  · {issue}", file=sys.stderr)
            if attempt < max_attempts:
                print(f"Please try again ({max_attempts - attempt} attempt(s) remaining).")
                continue
            print("Too many failed attempts.", file=sys.stderr)
            sys.exit(1)

        # Password is strong — now confirm
        confirm = getpass.getpass("Confirm password: ")
        if password != confirm:
            print("Passwords do not match.", file=sys.stderr)
            if attempt < max_attempts:
                print(f"Please try again ({max_attempts - attempt} attempt(s) remaining).")
                continue
            print("Too many failed attempts.", file=sys.stderr)
            sys.exit(1)

        break  # password accepted

    ph = PasswordHasher(time_cost=3)
    hashed = ph.hash(password)
    now = datetime.now(UTC)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE users SET password_hash = %s, updated = %s WHERE id = %s AND deleted IS NULL",
            (hashed, now, args.user_id),
        )
        if cur.rowcount == 0:
            print(f"Error: user '{args.user_id}' not found", file=sys.stderr)
            sys.exit(1)
    print(f"Password set for '{args.user_id}'.")


def _user_export(dsn: str, args: argparse.Namespace) -> None:
    """Export all user data as JSON (GDPR)."""
    import psycopg
    from psycopg.rows import dict_row

    data: dict[str, Any] = {"user_id": args.user_id}

    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        _set_owner(cur, args.user_id)
        # User record
        cur.execute(
            "SELECT id, email, canonical_email, display_name, phone, timezone, "
            "preferences, oauth_subject, oauth_issuer, created, updated "
            "FROM users WHERE id = %s",
            (args.user_id,),
        )
        user_row = cur.fetchone()
        if user_row is None:
            print(f"Error: user '{args.user_id}' not found", file=sys.stderr)
            sys.exit(1)
        # Convert datetime fields to ISO strings
        for k, v in user_row.items():
            if isinstance(v, datetime):
                user_row[k] = v.isoformat()
        data["user"] = user_row

        # Entries
        cur.execute(
            "SELECT * FROM entries WHERE owner_id = %s ORDER BY created",
            (args.user_id,),
        )
        entries = cur.fetchall()
        for e in entries:
            for k, v in e.items():
                if isinstance(v, datetime):
                    e[k] = v.isoformat()
        data["entries"] = entries

        # Reads
        cur.execute(
            "SELECT * FROM reads WHERE owner_id = %s ORDER BY timestamp",
            (args.user_id,),
        )
        reads = cur.fetchall()
        for r in reads:
            for k, v in r.items():
                if isinstance(v, datetime):
                    r[k] = v.isoformat()
        data["reads"] = reads

        cur.execute(
            "SELECT * FROM read_totals WHERE owner_id = %s ORDER BY entry_id, reader",
            (args.user_id,),
        )
        data["read_totals"] = [
            {**total, "last_read": total["last_read"].isoformat()} for total in cur.fetchall()
        ]

        # Actions
        cur.execute(
            "SELECT * FROM actions WHERE owner_id = %s ORDER BY timestamp",
            (args.user_id,),
        )
        actions = cur.fetchall()
        for a in actions:
            for k, v in a.items():
                if isinstance(v, datetime):
                    a[k] = v.isoformat()
        data["actions"] = actions

        # Tool calls
        cur.execute(
            "SELECT * FROM tool_calls WHERE owner_id = %s ORDER BY timestamp",
            (args.user_id,),
        )
        tool_calls = cur.fetchall()
        for c in tool_calls:
            for k, v in c.items():
                if isinstance(v, datetime):
                    c[k] = v.isoformat()
        data["tool_calls"] = tool_calls

        # Who changed each entry
        cur.execute(
            "SELECT * FROM entry_events WHERE owner_id = %s ORDER BY id",
            (args.user_id,),
        )
        entry_events = cur.fetchall()
        for event in entry_events:
            event["timestamp"] = event["timestamp"].isoformat()
        data["entry_events"] = entry_events

        # The values from before each edit
        cur.execute(
            "SELECT * FROM entry_history WHERE owner_id = %s ORDER BY id",
            (args.user_id,),
        )
        data["entry_history"] = cur.fetchall()

        # Registered agents
        cur.execute(
            "SELECT * FROM agents WHERE owner_id = %s ORDER BY name",
            (args.user_id,),
        )
        agents = cur.fetchall()
        for agent in agents:
            for k, v in agent.items():
                if isinstance(v, datetime):
                    agent[k] = v.isoformat()
        data["agents"] = agents

        # Named keys (their records; the keys themselves aren't stored)
        cur.execute(
            "SELECT * FROM agent_keys WHERE owner_id = %s ORDER BY created",
            (args.user_id,),
        )
        agent_keys = cur.fetchall()
        for key in agent_keys:
            del key["key_hash"]
            for k, v in key.items():
                if isinstance(v, datetime):
                    key[k] = v.isoformat()
        data["agent_keys"] = agent_keys

        # What agents asked the user to approve, and the answers
        cur.execute(
            "SELECT * FROM approval_requests WHERE owner_id = %s ORDER BY number",
            (args.user_id,),
        )
        approval_requests = cur.fetchall()
        for request in approval_requests:
            for k, v in request.items():
                if isinstance(v, datetime):
                    request[k] = v.isoformat()
        data["approval_requests"] = approval_requests

        # Sign-ins on the site (the cookies themselves aren't stored)
        cur.execute(
            "SELECT created, expires FROM site_sessions WHERE owner_id = %s ORDER BY created",
            (args.user_id,),
        )
        data["site_sessions"] = [
            {k: v.isoformat() for k, v in session.items()} for session in cur.fetchall()
        ]

        # Whether codes for the site are set up (never what makes them)
        cur.execute(
            "SELECT 1 FROM one_time_codes WHERE owner_id = %s AND secret IS NOT NULL",
            (args.user_id,),
        )
        data["codes_set_up"] = cur.fetchone() is not None

    output = json.dumps(data, indent=2, default=str)
    if args.output == "-":
        print(output)
    else:
        with open(args.output, "w") as f:
            f.write(output)
        print(f"Exported to {args.output}")


def _user_delete(dsn: str, args: argparse.Namespace) -> None:
    """Delete a user and all their data (GDPR right to erasure)."""
    import psycopg

    if not args.confirm:
        print(
            f"This will permanently delete user '{args.user_id}' and ALL their data.",
            file=sys.stderr,
        )
        print("Re-run with --confirm to proceed.", file=sys.stderr)
        sys.exit(1)

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        _set_owner(cur, args.user_id)
        # Codes first: approving a request locks them before anything else.
        cur.execute("DELETE FROM one_time_codes WHERE owner_id = %s", (args.user_id,))
        # Delete cascading data first (entries cascade to embeddings and entry_history)
        cur.execute("DELETE FROM reads WHERE owner_id = %s", (args.user_id,))
        reads_deleted = cur.rowcount
        # Shared entries stay, and so would these.
        cur.execute("DELETE FROM read_totals WHERE owner_id = %s", (args.user_id,))
        cur.execute("DELETE FROM actions WHERE owner_id = %s", (args.user_id,))
        actions_deleted = cur.rowcount
        cur.execute("DELETE FROM tool_calls WHERE owner_id = %s", (args.user_id,))
        tool_calls_deleted = cur.rowcount
        cur.execute("DELETE FROM agent_keys WHERE owner_id = %s", (args.user_id,))
        agent_keys_deleted = cur.rowcount
        cur.execute("DELETE FROM agents WHERE owner_id = %s", (args.user_id,))
        agents_deleted = cur.rowcount
        cur.execute("DELETE FROM entries WHERE owner_id = %s", (args.user_id,))
        entries_deleted = cur.rowcount
        # After the entries: deleting those adds rows.
        cur.execute("DELETE FROM entry_events WHERE owner_id = %s", (args.user_id,))
        cur.execute("DELETE FROM approval_requests WHERE owner_id = %s", (args.user_id,))
        cur.execute("DELETE FROM site_sessions WHERE owner_id = %s", (args.user_id,))
        cur.execute("DELETE FROM users WHERE id = %s", (args.user_id,))
        user_deleted = cur.rowcount

    if user_deleted == 0:
        print(f"Error: user '{args.user_id}' not found", file=sys.stderr)
        sys.exit(1)
    print(
        f"Deleted user '{args.user_id}': "
        f"{entries_deleted} entries, {reads_deleted} reads, {actions_deleted} actions, "
        f"{tool_calls_deleted} tool calls, {agents_deleted} agents, "
        f"{agent_keys_deleted} named keys."
    )


def _user_claim(dsn: str, args: argparse.Namespace) -> None:
    """Give a user the entries saved before anyone had to sign in."""
    import psycopg

    from .owners import count_entries, default_owner, describe, move_entries, signs_in

    def stop(message: str) -> NoReturn:
        print(f"Error: nothing was moved. {message}", file=sys.stderr)
        sys.exit(1)

    old = default_owner()
    other = (
        "If they belong to someone else, set AWARENESS_DEFAULT_OWNER to that owner for this command"
    )
    if old == args.user_id:
        stop(f"Entries saved without signing in belong to '{old}' already. {other}.")
    try:
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            _require_user(cur, args.user_id)
            if signs_in(cur, old):
                stop(f"'{old}' is a user who can sign in, so the entries are theirs.")
            count = count_entries(cur, old)
            if not count:
                stop(f"'{old}' has no entries. {other}.")
            if not args.confirm:
                print(
                    f"This would give '{args.user_id}' up to {count} entries that belong to"
                    f" '{old}'. Re-run with --confirm to move them."
                )
                return
            conn.commit()  # locking the entries has to come first
            moved = move_entries(cur, old, args.user_id, to_user=True)
    except psycopg.errors.InsufficientPrivilege:
        stop("This needs the database role that owns the tables.")
    except (psycopg.errors.LockNotAvailable, psycopg.errors.DeadlockDetected):
        stop("The database is busy. Try again.")
    print(f"Gave '{args.user_id}' {moved.total} entries that belonged to '{old}'.")
    if moved.left:
        print(
            f"{len(moved.left)} stayed, because '{args.user_id}' has the same ones. To get an old"
            f" one, delete the other or change its source, and run this again:\n"
            f"{describe(moved.left)}"
        )


def _user_reset_codes(dsn: str, args: argparse.Namespace) -> None:
    """Remove a user's codes for the site, and sign them out of it."""
    import psycopg

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        _require_user(cur, args.user_id)
        cur.execute(
            "DELETE FROM one_time_codes WHERE owner_id = %s RETURNING secret IS NOT NULL",
            (args.user_id,),
        )
        row = cur.fetchone()
        cur.execute("DELETE FROM site_sessions WHERE owner_id = %s", (args.user_id,))
    done = "Removed the codes of" if row and row[0] else "No codes were set up for"
    print(
        f"{done} '{args.user_id}'. They're signed out of the site,"
        " and can set up new codes after signing in again."
    )


def user_main() -> None:
    """User management CLI."""
    parser = argparse.ArgumentParser(description="Manage mcp-awareness users")
    sub = parser.add_subparsers(dest="command", required=True)

    # add
    add_p = sub.add_parser("add", help="Add a user")
    add_p.add_argument("user_id", help="User ID")
    add_p.add_argument("--email", help="Email address")
    add_p.add_argument("--display-name", help="Display name")
    add_p.add_argument("--phone", help="Phone (E.164 format)")
    add_p.add_argument("--timezone", default="UTC", help="IANA timezone")

    # list
    sub.add_parser("list", help="List users")

    # set-password
    sp = sub.add_parser("set-password", help="Set user password")
    sp.add_argument("user_id", help="User ID")

    # export
    exp = sub.add_parser("export", help="Export user data (GDPR)")
    exp.add_argument("user_id", help="User ID")
    exp.add_argument("--output", "-o", default="-", help="Output file (- for stdout)")

    # delete
    dl = sub.add_parser("delete", help="Delete user and all data (GDPR)")
    dl.add_argument("user_id", help="User ID")
    dl.add_argument("--confirm", action="store_true", help="Confirm deletion")

    # reset-codes
    rc = sub.add_parser(
        "reset-codes",
        help="Remove a user's codes for the site (check first that it's them)",
    )
    rc.add_argument("user_id", help="User ID")

    # claim
    cl = sub.add_parser("claim", help="Give a user the entries saved before sign-in was on")
    cl.add_argument("user_id", help="Who gets them")
    cl.add_argument("--confirm", action="store_true", help="Move them (default: only count them)")

    args = parser.parse_args()

    dsn = _get_dsn()

    if args.command == "add":
        _user_add(dsn, args)
    elif args.command == "claim":
        _user_claim(dsn, args)
    elif args.command == "list":
        _user_list(dsn)
    elif args.command == "set-password":
        _user_set_password(dsn, args)
    elif args.command == "export":
        _user_export(dsn, args)
    elif args.command == "delete":
        _user_delete(dsn, args)
    elif args.command == "reset-codes":
        _user_reset_codes(dsn, args)
