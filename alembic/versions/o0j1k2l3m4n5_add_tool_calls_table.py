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

"""add tool_calls table: one row per MCP tool call (#473)

Revision ID: o0j1k2l3m4n5
Revises: n9i0j1k2l3m4
Create Date: 2026-12-20 00:00:00.000000

Records which tool each owner called, when, and whether a call to a tool
with a ``mode`` parameter was a list-mode or a full call. ``get_stats``
reads it; the background cleanup deletes rows older than 90 days.

Row-level security matches the reads and actions tables: enabled, forced
for the table owner, with an ``owner_isolation`` policy for reads, updates
and deletes and an ``owner_insert`` policy for inserts.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "o0j1k2l3m4n5"
down_revision: str | Sequence[str] | None = "n9i0j1k2l3m4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create tool_calls with its index and RLS policies."""
    op.execute("""
        CREATE TABLE IF NOT EXISTS tool_calls (
            id        BIGSERIAL PRIMARY KEY,
            owner_id  TEXT NOT NULL,
            tool      TEXT NOT NULL,
            mode      TEXT,
            timestamp TIMESTAMPTZ NOT NULL DEFAULT now(),
            platform  TEXT
        )
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_tool_calls_owner_timestamp "
        "ON tool_calls(owner_id, timestamp)"
    )
    op.execute("ALTER TABLE tool_calls ENABLE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY owner_isolation ON tool_calls
            USING (owner_id = current_setting('app.current_user', true))
    """)
    op.execute("""
        CREATE POLICY owner_insert ON tool_calls
            FOR INSERT
            WITH CHECK (owner_id = current_setting('app.current_user', true))
    """)
    op.execute("ALTER TABLE tool_calls FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    """Drop tool_calls (its policies and index go with it)."""
    op.execute("DROP TABLE IF EXISTS tool_calls")
