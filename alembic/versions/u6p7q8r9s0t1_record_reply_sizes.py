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
"""Add tool_calls.reply_characters: how large each tool's reply was

Revision ID: u6p7q8r9s0t1
Revises: t5o6p7q8r9s0
Create Date: 2026-12-31 00:00:00.000000

NULL for calls from before this, for calls that failed, and for calls recorded by the
release before, which works with the column there.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "u6p7q8r9s0t1"
down_revision: str | Sequence[str] | None = "t5o6p7q8r9s0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the column. Existing rows aren't rewritten."""
    op.execute("ALTER TABLE tool_calls ADD COLUMN IF NOT EXISTS reply_characters INTEGER")


def downgrade() -> None:
    """Drop the column, and the sizes with it."""
    op.execute("ALTER TABLE tool_calls DROP COLUMN IF EXISTS reply_characters")
