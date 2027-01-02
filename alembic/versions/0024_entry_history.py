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

"""Add entry_history: one row per edit, with the values from before it

Revision ID: 0024_entry_history
Revises: 0023_cleanup_lookup
Create Date: 2027-01-01 00:00:00.000000

An entry carried all its old versions in ``data.changelog``, so every edit saved all of
them again (#673). Now each edit adds a row here.

Nothing is moved here, so this is quick; saving waits for it, and it waits for saves in
progress. The release before keeps using ``data.changelog``. This one reads both, and moves an
entry's old versions here at its next edit, which ``set_preference`` isn't: that keeps no
history. A later release moves the rest.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0024_entry_history"
down_revision: str | Sequence[str] | None = "0023_cleanup_lookup"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the table with its RLS policies. Rows can't be changed."""
    op.execute("""
        CREATE TABLE IF NOT EXISTS entry_history (
            id       BIGINT GENERATED ALWAYS AS IDENTITY,
            owner_id TEXT NOT NULL,
            entry_id TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
            change   JSONB NOT NULL,
            PRIMARY KEY (entry_id, id)
        )
    """)
    owner = "owner_id = current_setting('app.current_user', true)"
    op.execute("ALTER TABLE entry_history ENABLE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY owner_isolation ON entry_history FOR SELECT USING ({owner})")
    op.execute(f"CREATE POLICY owner_insert ON entry_history FOR INSERT WITH CHECK ({owner})")
    op.execute(f"CREATE POLICY owner_delete ON entry_history FOR DELETE USING ({owner})")
    op.execute("ALTER TABLE entry_history FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    """Put the old versions back into the entries, then drop the table."""
    # Without this, a role that isn't a superuser sees no rows, and all of it would be lost.
    op.execute("ALTER TABLE entries NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE entry_history NO FORCE ROW LEVEL SECURITY")
    # It isn't a change by anyone.
    op.execute("ALTER TABLE entries DISABLE TRIGGER USER")
    op.execute("""
        UPDATE entries e
        SET data = jsonb_set(
            e.data, '{changelog}', h.changes || COALESCE(e.data->'changelog', '[]'))
        FROM (
            SELECT owner_id, entry_id, jsonb_agg(change ORDER BY id) AS changes
            FROM entry_history GROUP BY owner_id, entry_id
        ) h
        WHERE e.owner_id = h.owner_id AND e.id = h.entry_id
    """)
    op.execute("ALTER TABLE entries ENABLE TRIGGER USER")
    op.execute("DROP TABLE entry_history")
    op.execute("ALTER TABLE entries FORCE ROW LEVEL SECURITY")
