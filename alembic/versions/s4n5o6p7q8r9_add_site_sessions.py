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
"""Add site_sessions: who is signed in on the site (awareness-canvas page one)

Revision ID: s4n5o6p7q8r9
Revises: r3m4n5o6p7q8
Create Date: 2026-12-30 00:00:00.000000

Of the browser's cookie, only a SHA-256 hash is stored. Row-level security lets an owner
read, add and delete their rows. Like ``agent_keys``, a request may also reach the one row
whose hash it presents, because the server must find a session before it knows whose it is:
``session_lookup`` to read it and ``session_end`` to sign out. No row can be changed.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "s4n5o6p7q8r9"
down_revision: str | Sequence[str] | None = "r3m4n5o6p7q8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the table with its index and RLS policies."""
    table = "site_sessions"
    op.execute(f"""
        CREATE TABLE IF NOT EXISTS {table} (
            token_hash TEXT PRIMARY KEY,
            owner_id   TEXT NOT NULL,
            created    TIMESTAMPTZ NOT NULL DEFAULT now(),
            expires    TIMESTAMPTZ NOT NULL
        )
    """)
    op.execute(f"CREATE INDEX IF NOT EXISTS idx_site_sessions_owner ON {table}(owner_id)")
    owner = "owner_id = current_setting('app.current_user', true)"
    presented = "token_hash = current_setting('app.session_hash', true)"
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY owner_isolation ON {table} FOR SELECT USING ({owner})")
    op.execute(f"CREATE POLICY owner_insert ON {table} FOR INSERT WITH CHECK ({owner})")
    op.execute(f"CREATE POLICY owner_delete ON {table} FOR DELETE USING ({owner})")
    op.execute(f"CREATE POLICY session_lookup ON {table} FOR SELECT USING ({presented})")
    op.execute(f"CREATE POLICY session_end ON {table} FOR DELETE USING ({presented})")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    """Drop the table (its policies and index go with it)."""
    op.execute("DROP TABLE IF EXISTS site_sessions")
