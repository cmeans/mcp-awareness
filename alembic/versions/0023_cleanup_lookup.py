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

"""let the background cleanup see whose old rows there are

Revision ID: 0023_cleanup_lookup
Revises: 0022_keep_read_totals
Create Date: 2027-01-01 00:00:00.000000

The cleanup first looks up which users have something to delete, then deletes for one user at a
time. Row-level security hid every row from that lookup if the server's role isn't a superuser,
so nothing was ever deleted. These policies show the rows to a transaction that has set
``app.cleanup``, and only for reading. On ``entries`` they show only the preference that turns
``auto_cleanup`` on.

Their name sorts before the other policies': Postgres checks them in reverse order, so a user's
own rows don't cost an extra check (seen in query plans on Postgres 17).

The release before doesn't set ``app.cleanup``, so for it nothing changes.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0023_cleanup_lookup"
down_revision: str | Sequence[str] | None = "0022_keep_read_totals"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SHOWN = {
    "reads": "",
    "tool_calls": "",
    "entries": " AND type = 'preference' AND data->>'key' = 'auto_cleanup'",
}


def upgrade() -> None:
    """Add the policy to each table the cleanup looks through.

    One transaction per table: holding the locks on several could deadlock with a server
    that's running. If this stops halfway, running it again finishes it.
    """
    with op.get_context().autocommit_block():
        for table, only in _SHOWN.items():
            op.execute(f"DROP POLICY IF EXISTS cleanup_lookup ON {table}")
            op.execute(
                f"CREATE POLICY cleanup_lookup ON {table} FOR SELECT"
                f" USING (current_setting('app.cleanup', true) = 'on'{only})"
            )


def downgrade() -> None:
    """Remove the policies. The cleanup then works only for a superuser."""
    with op.get_context().autocommit_block():
        for table in _SHOWN:
            op.execute(f"DROP POLICY IF EXISTS cleanup_lookup ON {table}")
