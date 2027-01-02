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
"""Who owns what's saved when nobody is signed in, and giving it to someone else."""

from __future__ import annotations

import getpass
import os
from typing import Any, NamedTuple

from psycopg import sql

from .caller import SERVER
from .schema import SERVER_SOURCE

# The server's own status and alerts. It writes them again by itself.
HEALTH_SOURCE = SERVER_SOURCE

# How long a move waits for others to finish with the tables
LOCK_TIMEOUT = "10s"

# What belongs to an entry, and moves with it.
_OF_ENTRIES = ("reads", "actions", "embeddings", "entry_events", "entry_history")


def default_owner() -> str:
    """The owner of what's saved without signing in.

    Docker Compose passes a setting that isn't set as an empty one, so blank counts as
    not set.
    """
    owner = os.environ.get("AWARENESS_DEFAULT_OWNER", "")
    if owner.strip():
        return owner
    try:
        return getpass.getuser()
    except Exception:
        return "system"


class Clash(NamedTuple):
    """An entry that can't move, because the new owner has its like already."""

    name: str  # its logical key, or the preference
    source: str
    there: str  # id of the new owner's entry


class Moved(NamedTuple):
    total: int
    left: list[Clash]


def set_owner(cur: Any, owner: str) -> None:
    """Let this transaction see one owner's rows, as row-level security requires."""
    cur.execute("SELECT set_config('app.current_user', %s, true)", (owner,))


def count_entries(cur: Any, owner: str) -> int:
    """How many entries an owner has that move_entries could give to a user."""
    set_owner(cur, owner)
    cur.execute(
        "SELECT count(*) AS n FROM entries"
        " WHERE owner_id = %s AND source <> %s AND deleted IS NULL"
        " AND NOT (type = 'preference' AND COALESCE(data->>'key', '') = 'auto_cleanup')",
        (owner, HEALTH_SOURCE),
    )
    row = cur.fetchone()
    return int(row["n"] if isinstance(row, dict) else row[0])


def signs_in(cur: Any, owner: str) -> bool:
    """Whether this is someone who can sign in, as far as the database can tell.

    An unnamed token works for any user and isn't recorded, so a user who has only that
    counts as nobody.
    """
    set_owner(cur, owner)
    cur.execute(
        "SELECT 1 FROM users WHERE id = %s AND deleted IS NULL"
        " AND (email IS NOT NULL OR password_hash IS NOT NULL OR oauth_subject IS NOT NULL)"
        " UNION ALL SELECT 1 FROM agents WHERE owner_id = %s LIMIT 1",
        (owner, owner),
    )
    return cur.fetchone() is not None


def lock_entries(cur: Any) -> None:
    """Keep everyone else out of the entries until the transaction ends.

    Has to come first in it: after even a read, two of these at once would each wait for
    the other. Also records what follows as the server's doing.
    """
    cur.execute(
        "SELECT set_config('app.caller', %s, true), set_config('lock_timeout', %s, true)",
        (SERVER.to_json(), LOCK_TIMEOUT),
    )
    cur.execute("LOCK TABLE entries IN ACCESS EXCLUSIVE MODE")


def move_entries(cur: Any, old: str, new: str, *, to_user: bool) -> Moved:
    """Give one owner's entries to another, with their history.

    ``cur`` returns tuples, and the caller's transaction is rolled back if this raises. Of a
    status or an alert that both have, the newer stays and the older goes to the trash, as a
    new report replaces an old one. A note whose logical key the new owner has already, or
    the same preference, isn't moved.

    ``to_user`` also leaves the server's own status and alerts where they are, and the
    setting that lets the server delete expired entries: that's for the user to decide.

    Row-level security lets nobody see two owners at once, and here it applies even to the
    role that owns the tables, so that is turned off until the end.
    """
    lock_entries(cur)
    forced = _stop_forcing_rls(cur)
    stay: list[str] = []
    if to_user:
        cur.execute(
            "SELECT id FROM entries WHERE owner_id = %s AND (source = %s"
            " OR (type = 'preference' AND data->>'key' = 'auto_cleanup'))",
            (old, HEALTH_SOURCE),
        )
        stay = [entry_id for (entry_id,) in cur.fetchall()]
    cur.execute(
        """
        SELECT CASE WHEN COALESCE(a.updated, a.created) < COALESCE(b.updated, b.created)
                    THEN a.id ELSE b.id END
        FROM entries a JOIN entries b
          ON b.owner_id = %s AND b.type = a.type AND b.source = a.source
         AND b.deleted IS NULL
         AND (a.type = 'status'
              OR (a.type = 'alert' AND b.data->>'alert_id' = a.data->>'alert_id'))
        WHERE a.owner_id = %s AND a.deleted IS NULL AND a.id <> ALL(%s)
        """,
        (new, old, stay),
    )
    _trash(cur, [entry_id for (entry_id,) in cur.fetchall()])
    cur.execute(
        """
        SELECT a.id, COALESCE(a.logical_key, a.data->>'key'), a.source, b.id
        FROM entries a JOIN entries b
          ON b.owner_id = %s AND b.deleted IS NULL AND b.source = a.source
         AND (b.logical_key = a.logical_key
              OR (a.type = 'preference' AND b.type = 'preference'
                  AND b.data->>'key' = a.data->>'key'
                  AND b.data->>'scope' = a.data->>'scope'))
        WHERE a.owner_id = %s AND a.deleted IS NULL AND a.id <> ALL(%s)
        ORDER BY a.source, 2
        """,
        (new, old, stay),
    )
    left = []
    for entry_id, name, source, there in cur.fetchall():
        stay.append(entry_id)
        left.append(Clash(name, source, there))
    move = sql.SQL("UPDATE {} SET owner_id = %s WHERE owner_id = %s AND entry_id <> ALL(%s)")
    for table in _OF_ENTRIES:
        cur.execute(move.format(sql.Identifier(table)), (new, old, stay))
    # Both may have read the same shared entry, so these are added up instead.
    cur.execute(
        """
        WITH moved AS (
            DELETE FROM read_totals WHERE owner_id = %s AND entry_id <> ALL(%s)
            RETURNING entry_id, reader, read_count, last_read
        )
        INSERT INTO read_totals AS t (entry_id, owner_id, reader, read_count, last_read)
        SELECT entry_id, %s, reader, read_count, last_read FROM moved
        ON CONFLICT (entry_id, owner_id, reader) DO UPDATE
            SET read_count = t.read_count + EXCLUDED.read_count,
                last_read = GREATEST(t.last_read, EXCLUDED.last_read)
        """,
        (old, stay, new),
    )
    cur.execute("UPDATE tool_calls SET owner_id = %s WHERE owner_id = %s", (new, old))
    cur.execute(
        "UPDATE entries SET owner_id = %s WHERE owner_id = %s AND id <> ALL(%s)", (new, old, stay)
    )
    count = int(cur.rowcount)
    for table in forced:
        cur.execute(
            sql.SQL("ALTER TABLE {} FORCE ROW LEVEL SECURITY").format(sql.Identifier(table))
        )
    return Moved(count, left)


def _trash(cur: Any, ids: list[str]) -> None:
    """Put entries in the trash for 30 days, as soft_delete_by_id.sql does."""
    cur.execute(
        "UPDATE entries SET"
        " data = CASE WHEN expires IS NOT NULL"
        "   THEN jsonb_set(data, '{_original_expires}', to_jsonb(expires))"
        "   ELSE data - '_original_expires' END,"
        " deleted = now(), expires = now() + interval '30 days'"
        " WHERE id = ANY(%s)",
        (ids,),
    )


def _stop_forcing_rls(cur: Any) -> list[str]:
    """Let the role that owns the tables see every owner. Returns the tables to put back."""
    cur.execute("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user")
    if cur.fetchone()[0]:
        return []
    tables = ["entries", *_OF_ENTRIES, "read_totals", "tool_calls"]
    cur.execute(
        "SELECT relname FROM pg_class WHERE relforcerowsecurity AND oid = ANY(%s::regclass[])",
        (tables,),
    )
    found = {name for (name,) in cur.fetchall()}
    forced = [table for table in tables if table in found]
    for table in forced:
        cur.execute(
            sql.SQL("ALTER TABLE {} NO FORCE ROW LEVEL SECURITY").format(sql.Identifier(table))
        )
    return forced


def has_blank(cur: Any) -> bool:
    """Whether anything has a blank owner. ``cur`` returns tuples."""
    set_owner(cur, "")
    cur.execute(
        "SELECT EXISTS (SELECT 1 FROM entries WHERE owner_id = '')"
        " OR EXISTS (SELECT 1 FROM tool_calls WHERE owner_id = '')"
        " OR EXISTS (SELECT 1 FROM users WHERE id = '')"
    )
    return bool(cur.fetchone()[0])


def adopt_blank(cur: Any, owner: str) -> Moved:
    """Give everything that has a blank owner to this one. ``cur`` returns tuples.

    Docker Compose used to make those: see default_owner. This runs at every start rather
    than once, because a server of an earlier version that's still running adds more.
    """
    lock_entries(cur)
    # Someone who signs in hasn't asked for their expired entries to be deleted.
    if signs_in(cur, owner):
        set_owner(cur, "")
        cur.execute(
            "SELECT id FROM entries WHERE owner_id = '' AND deleted IS NULL"
            " AND type = 'preference' AND data->>'key' = 'auto_cleanup'"
        )
        _trash(cur, [entry_id for (entry_id,) in cur.fetchall()])
    moved = move_entries(cur, "", owner, to_user=False)
    # The migration that added owners added the default one as a user.
    cur.execute("DELETE FROM users WHERE id = ''")
    if cur.rowcount:
        cur.execute("INSERT INTO users (id) VALUES (%s) ON CONFLICT DO NOTHING", (owner,))
        # It's also what the columns fill in for rows added without an owner.
        for table in ("entries", "reads", "actions", "embeddings"):
            cur.execute(
                sql.SQL("ALTER TABLE {} ALTER COLUMN owner_id SET DEFAULT {}").format(
                    sql.Identifier(table), sql.Literal(owner)
                )
            )
    return moved


def describe(left: list[Clash]) -> str:
    """Which entries stayed, and which one of the new owner's each clashes with."""
    lines = [f"  '{c.name}' in '{c.source}': they have {c.there}" for c in left[:20]]
    if len(left) > 20:
        lines.append(f"  and {len(left) - 20} more")
    return "\n".join(lines)
