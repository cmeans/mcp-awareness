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
"""keep totals of an entry's reads (#599)

Revision ID: 0022_keep_read_totals
Revises: u6p7q8r9s0t1
Create Date: 2027-01-01 00:00:00.000000

``read_totals`` holds how often each entry was read by whom, and when last, so that the single
rows in ``reads`` can be deleted after a while. A trigger on ``reads`` keeps it, so reads
logged by the release before count too, while it's still running.

Until it's done, calls that save an entry, read one in full or log a read wait.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0022_keep_read_totals"
down_revision: str | Sequence[str] | None = "u6p7q8r9s0t1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The same as in create_tables.sql.
_COUNT = """
DO $do$
DECLARE
    forced BOOLEAN;
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_trigger
        WHERE tgrelid = 'reads'::regclass AND tgname = 'reads_count'
    ) THEN
        RETURN;
    END IF;

    /* Count the reads there are. Forced row-level security would hide them from a role that
       owns the tables but isn't a superuser. The lock keeps others from adding reads until
       the trigger is there. */
    LOCK TABLE reads IN ACCESS EXCLUSIVE MODE;
    SELECT relforcerowsecurity INTO forced FROM pg_class WHERE oid = 'reads'::regclass;
    IF forced THEN
        ALTER TABLE reads NO FORCE ROW LEVEL SECURITY;
    END IF;
    INSERT INTO read_totals (entry_id, owner_id, reader, read_count, last_read)
    SELECT entry_id, owner_id, COALESCE(platform, ''), COUNT(*), MAX(timestamp)
    FROM reads GROUP BY 1, 2, 3;
    IF forced THEN
        ALTER TABLE reads FORCE ROW LEVEL SECURITY;
    END IF;

    CREATE FUNCTION count_reads() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            IF NOT EXISTS (SELECT owner_id FROM added) THEN
                RETURN NULL;
            END IF;
            /* One at a time for each owner. 0.23.0 and earlier log a call's reads one by one,
               in any order, so two calls could wait for each other's totals. */
            PERFORM pg_advisory_xact_lock(hashtextextended('reads:' || o.owner_id, 0))
            FROM (SELECT DISTINCT owner_id FROM added ORDER BY owner_id) o;
            INSERT INTO read_totals AS t (entry_id, owner_id, reader, read_count, last_read)
            SELECT entry_id, owner_id, COALESCE(platform, ''), COUNT(*), MAX(timestamp) FROM added
            GROUP BY 1, 2, 3
            ON CONFLICT (entry_id, owner_id, reader) DO UPDATE
                SET read_count = t.read_count + EXCLUDED.read_count,
                    last_read = GREATEST(t.last_read, EXCLUDED.last_read);
            RETURN NULL;
        END
    $fn$;
    CREATE TRIGGER reads_count AFTER INSERT ON reads
        REFERENCING NEW TABLE AS added
        FOR EACH STATEMENT EXECUTE FUNCTION count_reads();
END
$do$
"""


def upgrade() -> None:
    """Add the table with its RLS policies, count the reads there are, add the trigger."""
    op.execute("""
        CREATE TABLE IF NOT EXISTS read_totals (
            entry_id   TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
            owner_id   TEXT NOT NULL,
            reader     TEXT NOT NULL,
            read_count BIGINT NOT NULL,
            last_read  TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (entry_id, owner_id, reader)
        )
    """)
    # A server started before this migration has done this part already.
    op.execute(_COUNT)
    owner = "owner_id = current_setting('app.current_user', true)"
    op.execute("ALTER TABLE read_totals ENABLE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY owner_isolation ON read_totals USING ({owner})")
    op.execute(f"CREATE POLICY owner_insert ON read_totals FOR INSERT WITH CHECK ({owner})")
    op.execute("ALTER TABLE read_totals FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    """Drop it all. What the totals say about reads that were deleted is lost."""
    op.execute("DROP TRIGGER IF EXISTS reads_count ON reads")
    op.execute("DROP FUNCTION IF EXISTS count_reads()")
    op.execute("DROP TABLE IF EXISTS read_totals")
