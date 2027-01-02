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

"""An entry's old versions have a table of their own, entry_history (#673)."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

OWNER = "test-owner"


def _entry(entry_type: EntryType = EntryType.NOTE, key: str | None = None, **data: Any) -> Entry:
    return Entry(
        id=make_id(),
        type=entry_type,
        source="history",
        tags=["t"],
        created=now_utc(),
        expires=None,
        data={"description": "v0", **data},
        logical_key=key,
    )


def _edit_as_before(store: Any, entry_id: str, *changes: Any) -> None:
    """What a release before 0.24 does: it adds the old values to the entry itself."""
    with store._pool.connection() as conn:
        conn.execute(
            "UPDATE entries SET data = jsonb_set(data, '{changelog}',"
            " COALESCE(data->'changelog', '[]') || %s::jsonb) WHERE id = %s",
            (json.dumps(list(changes)), entry_id),
        )


def _stored(store: Any, entry_id: str) -> tuple[dict[str, Any], list[Any]]:
    """The entry's own data, and its rows in entry_history."""
    with store._pool.connection() as conn:
        data = conn.execute("SELECT data FROM entries WHERE id = %s", (entry_id,)).fetchone()
        rows = conn.execute(
            "SELECT change FROM entry_history WHERE entry_id = %s ORDER BY id", (entry_id,)
        ).fetchall()
    return data["data"], [row["change"] for row in rows]


def _history(store: Any, entry_id: str) -> list[Any]:
    return list(store.get_entry_by_id(OWNER, entry_id).data.get("changelog", []))


def _update(store: Any, entry: Entry, text: str) -> None:
    store.update_entry(OWNER, entry.id, {"description": text})


def _save_again(store: Any, entry: Entry, text: str) -> None:
    again = _entry(key=entry.logical_key, description=text)
    assert not store.upsert_by_logical_key(OWNER, entry.source, "k", again)[1]


def _change_state(store: Any, entry: Entry, text: str) -> None:
    store.update_intention_state(OWNER, entry.id, text)


OLD = [{"updated": f"2026-01-0{n}T00:00:00+00:00", "changed": {"description": n}} for n in (1, 2)]


@pytest.mark.parametrize(
    ("edit", "entry", "field"),
    [
        (_update, _entry(), "description"),
        (_save_again, _entry(key="k"), "description"),
        (_change_state, _entry(EntryType.INTENTION, state="v0"), "state"),
    ],
)
def test_an_edit_adds_a_row_and_keeps_the_order(
    store: Any, edit: Callable[[Any, Entry, str], None], entry: Entry, field: str
) -> None:
    store.add(OWNER, entry)
    _edit_as_before(store, entry.id, *OLD)
    assert _history(store, entry.id) == OLD  # nothing has moved yet

    edit(store, entry, "v1")
    edit(store, entry, "v2")
    data, rows = _stored(store, entry.id)
    assert "changelog" not in data
    assert rows[:2] == OLD
    assert [row["changed"] for row in rows[2:]] == [{field: "v0"}, {field: "v1"}]
    assert _history(store, entry.id) == rows

    # During an upgrade, a server of the release before edits it once more.
    between = {"updated": "2026-01-03T00:00:00+00:00", "changed": {"description": "between"}}
    _edit_as_before(store, entry.id, between)
    assert _history(store, entry.id) == [*rows, between]
    edit(store, entry, "v3")
    data, after = _stored(store, entry.id)
    assert "changelog" not in data
    assert after[:-1] == [*rows, between]
    assert after[-1]["changed"] == {field: "v2"}


def test_a_changelog_that_is_no_list_doesnt_block_edits(store: Any) -> None:
    entry = store.add(OWNER, _entry(changelog=None))
    _update(store, entry, "v1")
    assert [change["changed"] for change in _history(store, entry.id)] == [{"description": "v0"}]


def test_the_entry_doesnt_grow(store: Any) -> None:
    entry = store.add(OWNER, _entry())
    for n in range(5):
        _update(store, entry, str(n) * 1000)
    data, rows = _stored(store, entry.id)
    assert len(rows) == 5
    assert len(json.dumps(data)) < 1100


def test_reading_it(store: Any) -> None:
    edited, before, unchanged = (store.add(OWNER, _entry()).id for _ in range(3))
    store.update_entry(OWNER, edited, {"description": "v1"})
    _edit_as_before(store, before, *OLD)

    def read(include: str | None) -> dict[str, bool]:
        entries = store.get_knowledge(OWNER, include_history=include)
        return {entry.id: "changelog" in entry.data for entry in entries}

    assert read(None) == {edited: False, before: False, unchanged: False}
    assert read("true") == {edited: True, before: True, unchanged: False}
    assert read("only") == {edited: True, before: True}

    store.soft_delete_by_id(OWNER, edited)
    (trashed,) = store.get_deleted(OWNER, history=True)
    assert [change["changed"] for change in trashed.data["changelog"]] == [{"description": "v0"}]
    assert "changelog" not in store.get_deleted(OWNER)[0].data
    store.restore_by_id(OWNER, edited)
    assert len(_history(store, edited)) == 1


def test_it_goes_when_the_entry_is_deleted_for_good(store: Any) -> None:
    entry = store.add(OWNER, _entry())
    _update(store, entry, "v1")
    with store._pool.connection() as conn:
        conn.execute("DELETE FROM entries WHERE id = %s", (entry.id,))
        assert conn.execute("SELECT 1 FROM entry_history").fetchall() == []
