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

"""add agent_keys table: named, revocable access keys (#421)

Revision ID: p1k2l3m4n5o6
Revises: o0j1k2l3m4n5
Create Date: 2026-12-29 00:00:00.000000

One row per key made with ``mcp-awareness-token create``. A row says which
agent the key names, when it expires and whether it was revoked. Of the key
itself, only a SHA-256 hash is stored.

Row-level security matches the tool_calls table: enabled, forced for the
table owner, with an ``owner_isolation`` policy for reads, updates and
deletes and an ``owner_insert`` policy for inserts. A third policy,
``key_lookup``, lets a request read the one row whose hash it presents: the
server must find a key before it knows whose it is.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "p1k2l3m4n5o6"
down_revision: str | Sequence[str] | None = "o0j1k2l3m4n5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create agent_keys with its index and RLS policies."""
    op.execute("""
        CREATE TABLE IF NOT EXISTS agent_keys (
            id        TEXT PRIMARY KEY,
            key_hash  TEXT NOT NULL UNIQUE,
            owner_id  TEXT NOT NULL,
            agent     TEXT NOT NULL,
            kind      TEXT NOT NULL
                CHECK (kind IN ('human', 'ai-agent', 'service', 'script')),
            created   TIMESTAMPTZ NOT NULL DEFAULT now(),
            expires   TIMESTAMPTZ NOT NULL,
            revoked   TIMESTAMPTZ,
            last_used TIMESTAMPTZ
        )
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_keys_owner_agent ON agent_keys(owner_id, agent)"
    )
    op.execute("ALTER TABLE agent_keys ENABLE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY owner_isolation ON agent_keys
            USING (owner_id = current_setting('app.current_user', true))
    """)
    op.execute("""
        CREATE POLICY owner_insert ON agent_keys
            FOR INSERT
            WITH CHECK (owner_id = current_setting('app.current_user', true))
    """)
    op.execute("""
        CREATE POLICY key_lookup ON agent_keys
            FOR SELECT
            USING (key_hash = current_setting('app.key_hash', true))
    """)
    op.execute("ALTER TABLE agent_keys FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    """Drop agent_keys (its policies and index go with it)."""
    op.execute("DROP TABLE IF EXISTS agent_keys")
