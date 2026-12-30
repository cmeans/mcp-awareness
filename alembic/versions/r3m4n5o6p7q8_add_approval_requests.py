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

"""Add approval_requests: what agents asked the user to approve (awareness-canvas page one)

Revision ID: r3m4n5o6p7q8
Revises: q2l3m4n5o6p7
Create Date: 2026-12-30 00:00:00.000000

Row-level security lets an owner read their rows, add waiting ones, and change one only
while it is waiting: an answer can't be changed afterwards. Deleting a user deletes their rows,
through the ``owner_delete`` policy.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "r3m4n5o6p7q8"
down_revision: str | Sequence[str] | None = "q2l3m4n5o6p7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the table with its RLS policies."""
    op.execute("""
        CREATE TABLE IF NOT EXISTS approval_requests (
            id           TEXT PRIMARY KEY,
            owner_id     TEXT NOT NULL,
            number       INTEGER NOT NULL,
            action       TEXT NOT NULL,
            state        TEXT NOT NULL DEFAULT 'waiting'
                CHECK (state IN ('waiting', 'approved', 'declined', 'canceled')),
            created      TIMESTAMPTZ NOT NULL DEFAULT now(),
            expires      TIMESTAMPTZ NOT NULL,
            requested_by JSONB,
            decided      TIMESTAMPTZ,
            decided_by   JSONB,
            UNIQUE (owner_id, number)
        )
    """)
    owner = "owner_id = current_setting('app.current_user', true)"
    table = "approval_requests"
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY owner_isolation ON {table} FOR SELECT USING ({owner})")
    op.execute(f"""
        CREATE POLICY owner_insert ON {table} FOR INSERT
            WITH CHECK ({owner} AND state = 'waiting')
    """)
    op.execute(f"""
        CREATE POLICY owner_decide ON {table} FOR UPDATE
            USING ({owner} AND state = 'waiting') WITH CHECK ({owner})
    """)
    op.execute(f"CREATE POLICY owner_delete ON {table} FOR DELETE USING ({owner})")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    """Drop the table (its policies go with it)."""
    op.execute("DROP TABLE IF EXISTS approval_requests")
