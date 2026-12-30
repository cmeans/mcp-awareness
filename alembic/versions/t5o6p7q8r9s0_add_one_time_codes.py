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
"""Add one_time_codes: the codes a person approves requests with on the site

Revision ID: t5o6p7q8r9s0
Revises: s4n5o6p7q8r9
Create Date: 2026-12-30 00:00:00.000000

One row per user. The secret behind the codes is encrypted with a key that isn't in the
database; of backup codes, only keyed hashes are stored. ``site_sessions`` also gets the
time the provider last checked who the user is, because setting up codes needs a fresh
sign-in.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "t5o6p7q8r9s0"
down_revision: str | Sequence[str] | None = "s4n5o6p7q8r9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the table with its RLS policy, and add the column."""
    table = "one_time_codes"
    op.execute(f"""
        CREATE TABLE IF NOT EXISTS {table} (
            owner_id        TEXT PRIMARY KEY,
            secret          TEXT,
            last_step       BIGINT NOT NULL DEFAULT 0,
            backup_codes    JSONB NOT NULL DEFAULT '[]',
            pending_secret  TEXT,
            pending_expires TIMESTAMPTZ,
            wrong_tries     INTEGER NOT NULL DEFAULT 0,
            locked_until    TIMESTAMPTZ
        )
    """)
    owner = "owner_id = current_setting('app.current_user', true)"
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY owner_isolation ON {table} USING ({owner}) WITH CHECK ({owner})")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE site_sessions ADD COLUMN IF NOT EXISTS authenticated TIMESTAMPTZ")


def downgrade() -> None:
    """Drop the table (its policy goes with it) and the column. Everyone's codes are lost."""
    op.execute("DROP TABLE IF EXISTS one_time_codes")
    op.execute("ALTER TABLE site_sessions DROP COLUMN IF EXISTS authenticated")
