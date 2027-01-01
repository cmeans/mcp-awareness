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
from pathlib import Path


def made_by_server(database_url: str) -> bool:
    """Whether the server made the tables itself, so that no migration ever ran."""
    import psycopg

    with psycopg.connect(database_url) as conn:
        row = conn.execute(
            "SELECT to_regclass('entries') IS NOT NULL AND to_regclass('alembic_version') IS NULL"
        ).fetchone()
    return bool(row and row[0])


def complete(database_url: str) -> None:
    """Give a database the server made what only the migrations make. Doing it twice is fine.

    The migrations can't run on it, because they would make tables that are there already.
    """
    import psycopg

    from .owners import default_owner
    from .postgres_store import PostgresStore, _load_sql

    with psycopg.connect(database_url) as conn:
        searchable = conn.execute(
            "SELECT EXISTS (SELECT FROM pg_attribute"
            " WHERE attrelid = 'entries'::regclass AND attname = 'tsv')"
        ).fetchone()
    if not (searchable and searchable[0]):
        raise SystemExit(
            "Error: a server older than 0.17.0 made this database, and this command can't"
            " complete it. Nothing was changed."
        )
    # Starting the store adds what newer versions of the server have added to the tables.
    store = PostgresStore(database_url, min_pool=1, max_pool=1)
    try:
        store.create_user_if_not_exists(default_owner())
    finally:
        store._pool.close()
    with psycopg.connect(database_url) as conn:
        conn.execute(_load_sql("protect_server_made_database"))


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
        if made_by_server(database_url):
            print("The server made this database. Adding what the migrations would have added.")
            complete(database_url)
            command.stamp(alembic_cfg, "head")
        command.upgrade(alembic_cfg, "head")
        print("Migrations complete.")


if __name__ == "__main__":
    main()
