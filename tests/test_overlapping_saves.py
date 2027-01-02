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

"""Two saves at the same moment: neither may lose what the other wrote."""

from __future__ import annotations

import concurrent.futures
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest

from mcp_awareness.collator import generate_briefing
from mcp_awareness.schema import Entry, EntryType, make_id
from mcp_awareness.validation import SchemaVersionChangedError

OWNER = "test-owner"


def _add(store: Any, entry_type: EntryType = EntryType.NOTE, **data: Any) -> str:
    entry = Entry(
        id=make_id(),
        type=entry_type,
        source="overlap",
        tags=["a"],
        created=datetime.now(UTC),
        expires=None,
        data={"description": "old", **data},
    )
    return store.add(OWNER, entry).id


def _during(store: Any, sql: str, params: tuple[Any, ...], save: Callable[[], Any]) -> Any:
    """Run a save that starts while another transaction's change isn't committed yet."""
    with concurrent.futures.ThreadPoolExecutor(1) as pool, store._pool.connection() as conn:
        with conn.transaction():
            conn.execute(sql, params)
            result = pool.submit(save)
            blocked = "SELECT 1 FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))"
            deadline = time.monotonic() + 10
            while not conn.execute(blocked, (conn.info.backend_pid,)).fetchone():
                assert time.monotonic() < deadline and not result.done(), "the saves didn't overlap"
                time.sleep(0.01)
        return result.result(10)


_SET_CONTENT = 'UPDATE entries SET data = data || \'{"content": "theirs"}\' WHERE id = %s'
_TRASH = "UPDATE entries SET deleted = now() WHERE id = %s"


def test_update_entry_keeps_the_other_change(store: Any) -> None:
    entry_id = _add(store)
    update = {"description": "mine"}
    result = _during(
        store, _SET_CONTENT, (entry_id,), lambda: store.update_entry(OWNER, entry_id, update)
    )
    saved = store.get_entry_by_id(OWNER, entry_id)
    assert (saved.data["description"], saved.data["content"]) == ("mine", "theirs")
    assert result.data == {k: v for k, v in saved.data.items() if k != "changelog"}


def test_update_entry_logs_what_it_replaced(store: Any) -> None:
    entry_id = _add(store, content="old")
    update = {"content": "mine"}
    _during(store, _SET_CONTENT, (entry_id,), lambda: store.update_entry(OWNER, entry_id, update))
    changelog = store.get_entry_by_id(OWNER, entry_id).data["changelog"]
    assert [c["changed"] for c in changelog] == [{"content": "theirs"}]


def test_update_entry_during_a_delete(store: Any) -> None:
    entry_id = _add(store)
    update = {"description": "mine"}
    result = _during(
        store, _TRASH, (entry_id,), lambda: store.update_entry(OWNER, entry_id, update)
    )
    assert result is None


def test_update_intention_keeps_the_other_change(store: Any) -> None:
    entry_id = _add(store, EntryType.INTENTION, state="pending")
    _during(
        store,
        _SET_CONTENT,
        (entry_id,),
        lambda: store.update_intention_state(OWNER, entry_id, "fired"),
    )
    saved = store.get_entry_by_id(OWNER, entry_id)
    assert (saved.data["state"], saved.data["content"]) == ("fired", "theirs")


def test_update_intention_during_a_delete(store: Any) -> None:
    entry_id = _add(store, EntryType.INTENTION, state="pending")
    save = lambda: store.update_intention_state(OWNER, entry_id, "fired")  # noqa: E731
    assert _during(store, _TRASH, (entry_id,), save) is None


def test_firing_an_intention_that_was_just_completed(store: Any) -> None:
    """The briefing fires the intentions it read as pending."""
    entry_id = _add(store, EntryType.INTENTION, state="pending")
    complete = 'UPDATE entries SET data = data || \'{"state": "completed"}\' WHERE id = %s'
    result = _during(
        store,
        complete,
        (entry_id,),
        lambda: store.update_intention_state(OWNER, entry_id, "fired", from_state="pending"),
    )
    assert result is None
    assert store.get_entry_by_id(OWNER, entry_id).data["state"] == "completed"


def test_briefing_leaves_an_intention_completed_since_it_was_read(
    store: Any, monkeypatch: Any
) -> None:
    entry_id = _add(store, EntryType.INTENTION, state="pending")
    read = store.get_entry_by_id(OWNER, entry_id)
    store.update_intention_state(OWNER, entry_id, "completed")
    monkeypatch.setattr(store, "get_fired_intentions", lambda owner_id: [read])
    generate_briefing(store, OWNER)
    assert store.get_entry_by_id(OWNER, entry_id).data["state"] == "completed"


def test_update_record_that_moved_to_another_schema_version(store: Any) -> None:
    entry_id = _add(store, EntryType.RECORD, schema_ref="s", schema_version="1", content=1)
    move = 'UPDATE entries SET data = data || \'{"schema_version": "2"}\' WHERE id = %s'
    save = lambda: store.update_entry(OWNER, entry_id, {"content": 2}, "1")  # noqa: E731
    with pytest.raises(SchemaVersionChangedError):
        _during(store, move, (entry_id,), save)
    assert store.get_entry_by_id(OWNER, entry_id).data["content"] == 1
    assert store.update_entry(OWNER, entry_id, {"content": 2}, "2").data["content"] == 2


def test_one_status_per_source(store: Any) -> None:
    for i in range(10):
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            list(
                pool.map(
                    lambda n, source=f"s{i}": store.upsert_status(OWNER, source, [], {"n": n}),
                    range(8),
                )
            )
        statuses = store.get_entries(OWNER, entry_type=EntryType.STATUS, source=f"s{i}")
        assert len(statuses) == 1


def test_reports_of_two_sources_do_not_wait_for_each_other(store: Any) -> None:
    with concurrent.futures.ThreadPoolExecutor(1) as pool, store._pool.connection() as conn:
        with conn.transaction(), conn.cursor() as cur:
            store._lock_status(cur, OWNER, "a")
            other = pool.submit(store.upsert_status, OWNER, "b", [], {"n": 1})
            assert other.result(5).source == "b"
            same = pool.submit(store.upsert_status, OWNER, "a", [], {"n": 1})
            with pytest.raises(concurrent.futures.TimeoutError):
                same.result(0.3)
        assert same.result(5).source == "a"


def test_an_update_does_not_wait_for_a_read_being_logged(store: Any) -> None:
    entry_id = _add(store)
    with (
        concurrent.futures.ThreadPoolExecutor(1) as pool,
        store._pool.connection() as conn,
        conn.transaction(),
    ):
        conn.execute("INSERT INTO reads (owner_id, entry_id) VALUES (%s, %s)", (OWNER, entry_id))
        update = pool.submit(store.update_entry, OWNER, entry_id, {"description": "new"})
        assert update.result(5).data["description"] == "new"


def test_many_updates_at_once_are_all_logged(store: Any) -> None:
    n = 20
    entry_id = _add(store)
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        list(
            pool.map(
                lambda i: store.update_entry(OWNER, entry_id, {"description": f"d{i}"}), range(n)
            )
        )
    assert len(store.get_entry_by_id(OWNER, entry_id).data["changelog"]) == n
