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

"""Seed demo data on first run if the database is empty."""

import os

import psycopg

from mcp_awareness.owners import default_owner


def main() -> None:
    url = os.environ.get("AWARENESS_DATABASE_URL", "")
    if not url:
        return

    seed_path = os.path.join(os.path.dirname(__file__), "seed-demo.sql")
    if not os.path.exists(seed_path):
        seed_path = "/app/seed-demo.sql"
    if not os.path.exists(seed_path):
        return

    conn = psycopg.connect(url)
    try:
        # Counting wouldn't do: row-level security can hide entries, and then a database
        # with entries looks empty. The size of the table can't be hidden.
        size = conn.execute("SELECT pg_relation_size('entries')").fetchone()[0]  # type: ignore[index]
        if size == 0:
            print("First run detected — seeding demo data...")
            # Row-level security takes only entries of the user that's set here. The
            # migrations, which ran just before, made the same one the default owner.
            conn.execute("SELECT set_config('app.current_user', %s, true)", (default_owner(),))
            conn.execute(open(seed_path).read())
            conn.commit()
            print("Demo data loaded. Ask your AI to use the getting-started prompt!")
        else:
            print("The database has been used before, skipping the demo data.")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
