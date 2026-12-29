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

"""Record who changed each entry (#421)

Revision ID: q2l3m4n5o6p7
Revises: p1k2l3m4n5o6
Create Date: 2026-12-29 00:00:00.000000

``entries`` gets ``created_by`` and ``updated_by``, and ``entry_events`` gets one row
per change, except for statuses, which are replaced each time and keep no history.
Triggers write both, so no write path can be missed. They read the caller from
``app.caller``, which the store sets in every transaction; without it, the caller is
NULL: not known. Existing entries stay NULL.

Row-level security on ``entry_events`` allows reading and adding rows, and no changes.
Deleting a user deletes their rows, through the ``owner_delete`` policy.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "q2l3m4n5o6p7"
down_revision: str | Sequence[str] | None = "p1k2l3m4n5o6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_FUNCTIONS = """
CREATE OR REPLACE FUNCTION record_entry_writer() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        NEW.created_by := NULLIF(current_setting('app.caller', true), '')::jsonb;
        NEW.updated_by := NULL;
        RETURN NEW;
    END IF;
    NEW.created_by := OLD.created_by;
    NEW.updated_by := OLD.updated_by;
    IF NEW.deleted IS NOT DISTINCT FROM OLD.deleted
       AND (NEW.source, NEW.tags, NEW.data, NEW.language, NEW.expires, NEW.logical_key)
           IS DISTINCT FROM
           (OLD.source, OLD.tags, OLD.data, OLD.language, OLD.expires, OLD.logical_key)
    THEN
        NEW.updated_by := NULLIF(current_setting('app.caller', true), '')::jsonb;
    END IF;
    RETURN NEW;
END
$$;

CREATE OR REPLACE FUNCTION record_entry_event() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    entry entries%ROWTYPE;
    op TEXT;
BEGIN
    IF TG_OP = 'DELETE' THEN
        entry := OLD;
        op := 'purge';
    ELSIF TG_OP = 'INSERT' THEN
        entry := NEW;
        op := 'create';
    ELSE
        entry := NEW;
        op := CASE
            WHEN NEW.deleted IS NOT NULL AND OLD.deleted IS NULL THEN 'delete'
            WHEN NEW.deleted IS NULL AND OLD.deleted IS NOT NULL THEN 'restore'
            WHEN (NEW.source, NEW.tags, NEW.data, NEW.language, NEW.expires, NEW.logical_key)
                 IS DISTINCT FROM
                 (OLD.source, OLD.tags, OLD.data, OLD.language, OLD.expires, OLD.logical_key)
            THEN 'update'
        END;
    END IF;
    IF op IS NOT NULL AND entry.type <> 'status' THEN
        INSERT INTO entry_events (owner_id, entry_id, op, caller)
        VALUES (entry.owner_id, entry.id, op,
                NULLIF(current_setting('app.caller', true), '')::jsonb);
    END IF;
    RETURN NULL;
END
$$;
"""


def upgrade() -> None:
    """Add the columns, the table with its RLS policies, and the triggers."""
    op.execute("ALTER TABLE entries ADD COLUMN IF NOT EXISTS created_by JSONB")
    op.execute("ALTER TABLE entries ADD COLUMN IF NOT EXISTS updated_by JSONB")
    op.execute("""
        CREATE TABLE IF NOT EXISTS entry_events (
            id        BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            owner_id  TEXT NOT NULL,
            entry_id  TEXT NOT NULL,
            timestamp TIMESTAMPTZ NOT NULL DEFAULT now(),
            op        TEXT NOT NULL CHECK (op IN ('create', 'update', 'delete', 'restore', 'purge')),
            caller    JSONB
        )
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_entry_events_entry
            ON entry_events(owner_id, entry_id, id)
    """)
    owner = "owner_id = current_setting('app.current_user', true)"
    op.execute("ALTER TABLE entry_events ENABLE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY owner_isolation ON entry_events FOR SELECT USING ({owner})")
    op.execute(f"CREATE POLICY owner_insert ON entry_events FOR INSERT WITH CHECK ({owner})")
    op.execute(f"CREATE POLICY owner_delete ON entry_events FOR DELETE USING ({owner})")
    op.execute("ALTER TABLE entry_events FORCE ROW LEVEL SECURITY")
    op.execute(_FUNCTIONS)
    op.execute("""
        CREATE OR REPLACE TRIGGER entries_record_writer
            BEFORE INSERT OR UPDATE ON entries
            FOR EACH ROW EXECUTE FUNCTION record_entry_writer();
        CREATE OR REPLACE TRIGGER entries_record_event
            AFTER INSERT OR UPDATE OR DELETE ON entries
            FOR EACH ROW EXECUTE FUNCTION record_entry_event();
    """)


def downgrade() -> None:
    """Remove all of it. What was recorded is lost."""
    op.execute("DROP TRIGGER IF EXISTS entries_record_event ON entries")
    op.execute("DROP TRIGGER IF EXISTS entries_record_writer ON entries")
    op.execute("DROP FUNCTION IF EXISTS record_entry_event()")
    op.execute("DROP FUNCTION IF EXISTS record_entry_writer()")
    op.execute("DROP TABLE IF EXISTS entry_events")
    op.execute("ALTER TABLE entries DROP COLUMN IF EXISTS updated_by")
    op.execute("ALTER TABLE entries DROP COLUMN IF EXISTS created_by")
