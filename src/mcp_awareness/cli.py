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
import re
import sys
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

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
# mcp-awareness-token
# ---------------------------------------------------------------------------


_AGENT_KINDS = ("human", "ai-agent", "service", "script")
_AGENT_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")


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


def _key_create(args: argparse.Namespace) -> None:
    """Make a named key: store its record, then print the key itself, once."""
    import jwt
    import psycopg

    if not _AGENT_NAME.fullmatch(args.agent):
        print(
            "Error: --agent must be 1-64 lowercase letters, digits, '.', '_' or '-', "
            "starting with a letter or digit",
            file=sys.stderr,
        )
        sys.exit(1)
    try:
        duration = _parse_duration(args.expires)
        if duration <= timedelta(0):
            raise ValueError("--expires must be more than zero")
        now = datetime.now(UTC)
        expires = now + duration
    except (ValueError, OverflowError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    secret, algorithm = _jwt_settings()

    key_id = str(uuid.uuid4())
    token: str = jwt.encode(
        {
            "sub": args.user,
            "client_id": args.agent,
            "jti": key_id,
            "iat": now,
            "exp": expires,
        },
        secret,
        algorithm=algorithm,
    )
    with psycopg.connect(_get_dsn()) as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM users WHERE id = %s AND deleted IS NULL", (args.user,))
        if cur.fetchone() is None:
            print(
                f"Error: user '{args.user}' not found. "
                "Check the name with: mcp-awareness-user list",
                file=sys.stderr,
            )
            sys.exit(1)
        _set_owner(cur, args.user)
        cur.execute(
            "INSERT INTO agent_keys (id, owner_id, agent, kind, created, expires) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (key_id, args.user, args.agent, args.kind, now, expires),
        )
    # Only the key goes to stdout, so it can be piped straight into a keyring.
    print(
        f"Key {key_id} created for '{args.agent}', valid until {expires:%Y-%m-%d %H:%M} UTC. "
        "It isn't stored and won't be shown again.",
        file=sys.stderr,
    )
    print(token)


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
            "SELECT id, agent, kind, expires, revoked, last_used, expires <= now() AS expired "
            "FROM agent_keys WHERE owner_id = %s ORDER BY created DESC, id",
            (args.user,),
        )
        rows = cur.fetchall()
    if not rows:
        print(f"No keys for '{args.user}'.")
        return
    for row in rows:
        state = "revoked" if row["revoked"] else "expired" if row["expired"] else "active"
        # In UTC, as create prints it: the database may use another timezone.
        used = f"{row['last_used'].astimezone(UTC):%Y-%m-%d}" if row["last_used"] else "never"
        print(
            f"{row['id']}  {row['agent']}  {row['kind']}  {state}  "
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
            "WHERE id = %s AND owner_id = %s RETURNING agent",
            (args.key_id, args.user),
        )
        row = cur.fetchone()
    if row is None:
        print(f"Error: '{args.user}' has no key {args.key_id}", file=sys.stderr)
        sys.exit(1)
    print(f"Key {args.key_id} for '{row['agent']}' is revoked.")


def _key_main(argv: list[str]) -> None:
    """Named keys: create, list and revoke."""
    import psycopg

    parser = argparse.ArgumentParser(
        prog="mcp-awareness-token", description="Manage named keys for agents, scripts and services"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create", help="Make a named key and print it once")
    create.add_argument("--user", required=True, help="User whose entries the key opens")
    create.add_argument("--agent", required=True, help="Name of the agent, such as dev")
    create.add_argument("--kind", choices=_AGENT_KINDS, default="ai-agent", help="What uses it")
    create.add_argument("--expires", default="90d", help="Lifetime (e.g., 30d, 24h, 90d)")
    create.set_defaults(run=_key_create)
    list_p = sub.add_parser("list", help="List a user's keys (never the keys themselves)")
    list_p.add_argument("--user", required=True, help="User ID")
    list_p.set_defaults(run=_key_list)
    revoke = sub.add_parser("revoke", help="Revoke a key")
    revoke.add_argument("key_id", help="Key ID, as shown by list")
    revoke.add_argument("--user", required=True, help="User ID")
    revoke.set_defaults(run=_key_revoke)
    args = parser.parse_args(argv)
    try:
        args.run(args)
    except psycopg.Error as exc:
        reason = (str(exc).strip() or type(exc).__name__).splitlines()[0]
        print(f"Error: the database refused or can't be reached: {reason}", file=sys.stderr)
        sys.exit(1)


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

        # Named keys (their records; the keys themselves aren't stored)
        cur.execute(
            "SELECT * FROM agent_keys WHERE owner_id = %s ORDER BY created",
            (args.user_id,),
        )
        agent_keys = cur.fetchall()
        for key in agent_keys:
            for k, v in key.items():
                if isinstance(v, datetime):
                    key[k] = v.isoformat()
        data["agent_keys"] = agent_keys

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
        # Delete cascading data first (entries cascade to embeddings)
        cur.execute("DELETE FROM reads WHERE owner_id = %s", (args.user_id,))
        reads_deleted = cur.rowcount
        cur.execute("DELETE FROM actions WHERE owner_id = %s", (args.user_id,))
        actions_deleted = cur.rowcount
        cur.execute("DELETE FROM tool_calls WHERE owner_id = %s", (args.user_id,))
        tool_calls_deleted = cur.rowcount
        cur.execute("DELETE FROM agent_keys WHERE owner_id = %s", (args.user_id,))
        agent_keys_deleted = cur.rowcount
        cur.execute("DELETE FROM entries WHERE owner_id = %s", (args.user_id,))
        entries_deleted = cur.rowcount
        cur.execute("DELETE FROM users WHERE id = %s", (args.user_id,))
        user_deleted = cur.rowcount

    if user_deleted == 0:
        print(f"Error: user '{args.user_id}' not found", file=sys.stderr)
        sys.exit(1)
    print(
        f"Deleted user '{args.user_id}': "
        f"{entries_deleted} entries, {reads_deleted} reads, {actions_deleted} actions, "
        f"{tool_calls_deleted} tool calls, {agent_keys_deleted} named keys."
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

    args = parser.parse_args()

    dsn = _get_dsn()

    if args.command == "add":
        _user_add(dsn, args)
    elif args.command == "list":
        _user_list(dsn)
    elif args.command == "set-password":
        _user_set_password(dsn, args)
    elif args.command == "export":
        _user_export(dsn, args)
    elif args.command == "delete":
        _user_delete(dsn, args)
