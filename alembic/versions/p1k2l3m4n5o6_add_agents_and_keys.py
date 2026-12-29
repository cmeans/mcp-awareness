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

"""add agents and agent_keys tables: registered agents and their keys (#421)

Revision ID: p1k2l3m4n5o6
Revises: o0j1k2l3m4n5
Create Date: 2026-12-29 00:00:00.000000

``agents`` has one row per agent, script or service a user registered. Its ``id``
is permanent. Agents are disabled, never deleted, so a name always means the same
agent. ``agent_keys`` has one row per key, pointing at its agent. Of the key itself,
only a SHA-256 hash is stored.

Row-level security matches the tool_calls table: enabled, forced for the table
owner, with an ``owner_isolation`` policy for reads, updates and deletes and an
``owner_insert`` policy for inserts. ``agent_keys`` has a third policy,
``key_lookup``, which lets a request read the one row whose hash it presents: the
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
    """Create agents and agent_keys with their index and RLS policies."""
    op.execute("""
        CREATE TABLE IF NOT EXISTS agents (
            id       TEXT PRIMARY KEY,
            owner_id TEXT NOT NULL,
            name     TEXT NOT NULL,
            kind     TEXT NOT NULL
                CHECK (kind IN ('human', 'ai-agent', 'service', 'script')),
            created  TIMESTAMPTZ NOT NULL DEFAULT now(),
            disabled TIMESTAMPTZ,
            UNIQUE (owner_id, name),
            UNIQUE (owner_id, id)
        )
    """)
    op.execute("""
        CREATE TABLE IF NOT EXISTS agent_keys (
            id        TEXT PRIMARY KEY,
            key_hash  TEXT NOT NULL UNIQUE,
            owner_id  TEXT NOT NULL,
            agent_id  TEXT NOT NULL,
            created   TIMESTAMPTZ NOT NULL DEFAULT now(),
            expires   TIMESTAMPTZ NOT NULL,
            revoked   TIMESTAMPTZ,
            last_used TIMESTAMPTZ,
            FOREIGN KEY (owner_id, agent_id) REFERENCES agents (owner_id, id)
        )
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_keys_owner_agent ON agent_keys(owner_id, agent_id)"
    )
    for table in ("agents", "agent_keys"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"""
            CREATE POLICY owner_isolation ON {table}
                USING (owner_id = current_setting('app.current_user', true))
        """)
        op.execute(f"""
            CREATE POLICY owner_insert ON {table}
                FOR INSERT
                WITH CHECK (owner_id = current_setting('app.current_user', true))
        """)
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY key_lookup ON agent_keys
            FOR SELECT
            USING (key_hash = current_setting('app.key_hash', true))
    """)


def downgrade() -> None:
    """Drop both tables (their policies and indexes go with them)."""
    op.execute("DROP TABLE IF EXISTS agent_keys")
    op.execute("DROP TABLE IF EXISTS agents")
