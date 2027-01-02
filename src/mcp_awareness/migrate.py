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

"""Run Alembic migrations for the Postgres backend.

Usage:
    mcp-awareness-migrate              # upgrade to latest
    mcp-awareness-migrate --stamp      # mark as up to date, without changing anything
    mcp-awareness-migrate --current    # show current migration version
    mcp-awareness-migrate --history    # show migration history

Requires AWARENESS_DATABASE_URL environment variable.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg

# Any number, the same in every process: only one at a time completes a database.
_COMPLETE_LOCK = 5530553


def _tables_from_server(conn: psycopg.Connection[Any]) -> bool:
    """Whether the server made the tables, and the migrations' part is still missing.

    Then there's no version, or ``--stamp`` wrote one, which older versions recommended. In
    a migrated database that has the column ``tsv``, an earlier migration turned row-level
    security on. Its policies don't tell: a migration in 0.18.0 makes one without turning
    it on.
    """
    found = conn.execute(
        "SELECT to_regclass('entries') IS NOT NULL, to_regclass('alembic_version') IS NOT NULL"
    ).fetchone()
    tables, versioned = found or (False, False)
    if not tables:
        return False
    if not versioned or not conn.execute("SELECT 1 FROM alembic_version").fetchone():
        return True
    return (
        _has_tsv(conn)
        and not conn.execute(
            "SELECT 1 FROM pg_class WHERE oid = 'entries'::regclass AND relrowsecurity"
        ).fetchone()
    )


def _has_tsv(conn: psycopg.Connection[Any]) -> bool:
    """Whether the server that made the tables was 0.17.0 or newer."""
    query = (
        "SELECT 1 FROM pg_attribute"
        " WHERE attrelid = 'entries'::regclass AND attname = 'tsv' AND NOT attisdropped"
    )
    return conn.execute(query).fetchone() is not None


def complete_if_made_by_server(database_url: str, stamp: Callable[[], None]) -> None:
    """Give a database the server made what only the migrations make, then call ``stamp``.

    The migrations can't run on it, because they would make tables that are there already.
    Doing it twice is fine.
    """
    from .owners import default_owner
    from .postgres_store import PostgresStore, _load_sql

    # The migrations also accept SQLAlchemy's form of the address.
    dsn = database_url.strip().replace("postgresql+psycopg://", "postgresql://", 1)
    with psycopg.connect(dsn, autocommit=True) as conn:
        if not _tables_from_server(conn):
            return
        conn.execute("SELECT pg_advisory_lock(%s)", (_COMPLETE_LOCK,))
        if not _tables_from_server(conn):
            return  # another one was faster
        if not _has_tsv(conn):
            raise SystemExit(
                "Error: a server older than 0.17.0 made this database, and this command can't"
                " complete it. Nothing was changed."
            )
        print("The server made this database. Adding what the migrations would have added.")
        # Starting the store adds what newer versions of the server have added to the tables.
        store = PostgresStore(dsn, min_pool=1, max_pool=1)
        try:
            store.create_user_if_not_exists("_system", display_name="System-managed schemas")
            store.create_user_if_not_exists(default_owner())
        finally:
            store._pool.close()
        conn.execute(_load_sql("protect_server_made_database"))
        stamp()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run database migrations")
    parser.add_argument(
        "--stamp", action="store_true", help="Mark the DB as up to date without changing anything"
    )
    parser.add_argument("--current", action="store_true", help="Show current version")
    parser.add_argument("--history", action="store_true", help="Show migration history")
    parser.add_argument(
        "--downgrade", type=str, default=None, help="Downgrade to specific revision"
    )
    args = parser.parse_args()

    database_url = os.environ.get("AWARENESS_DATABASE_URL", "")
    if not database_url:
        print("Error: AWARENESS_DATABASE_URL is required.", file=sys.stderr)
        print(
            "Example (URL): AWARENESS_DATABASE_URL=postgresql://user:pass@localhost:5432/awareness",
            file=sys.stderr,
        )
        print(
            'Example (DSN): AWARENESS_DATABASE_URL="host=localhost dbname=db user=u password=p"',
            file=sys.stderr,
        )
        print(
            "Note: DSN values with spaces must be quoted in env files.",
            file=sys.stderr,
        )
        sys.exit(1)

    # Find alembic.ini relative to the package
    alembic_ini = Path(__file__).parent.parent.parent / "alembic.ini"
    if not alembic_ini.exists():
        # Installed package — look in working directory
        alembic_ini = Path("alembic.ini")
    if not alembic_ini.exists():
        print("Error: alembic.ini not found.", file=sys.stderr)
        sys.exit(1)

    from alembic import command
    from alembic.config import Config

    alembic_cfg = Config(str(alembic_ini))

    if args.current:
        command.current(alembic_cfg)
    elif args.history:
        command.history(alembic_cfg)
    elif args.stamp:
        command.stamp(alembic_cfg, "head")
        print("Database stamped as current.")
    elif args.downgrade:
        command.downgrade(alembic_cfg, args.downgrade)
    else:

        def stamp() -> None:
            command.stamp(alembic_cfg, "head")

        complete_if_made_by_server(database_url, stamp)
        command.upgrade(alembic_cfg, "head")
        # Once more, for a server older than 0.17.0 whose database was marked with
        # --stamp: only the migrations can add what it lacks before it can be completed.
        complete_if_made_by_server(database_url, stamp)
        print("Migrations complete.")


if __name__ == "__main__":
    main()
