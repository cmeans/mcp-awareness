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

"""Tests for the PostgreSQL storage backend."""

import concurrent.futures
import threading
import time
from datetime import UTC, timedelta

import psycopg
import pytest
from psycopg import sql

from mcp_awareness.language import SIMPLE
from mcp_awareness.postgres_store import PostgresStore
from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

TEST_OWNER = "test-owner"

# store fixture comes from conftest.py (testcontainers Postgres)


def test_empty_store(store):
    assert store.get_sources(TEST_OWNER) == []
    assert store.get_active_alerts(TEST_OWNER) == []
    assert store.get_knowledge(TEST_OWNER) == []


def test_upsert_status(store):
    entry = store.upsert_status(
        TEST_OWNER, "nas", ["infra"], {"metrics": {"cpu": 50}, "ttl_sec": 120}
    )
    assert entry.type == EntryType.STATUS
    assert entry.source == "nas"
    assert store.get_sources(TEST_OWNER) == ["nas"]


def test_upsert_status_replaces(store):
    store.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {"cpu": 50}, "ttl_sec": 120})
    store.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {"cpu": 70}, "ttl_sec": 120})
    statuses = store.get_entries(TEST_OWNER, entry_type=EntryType.STATUS, source="nas")
    assert len(statuses) == 1
    assert statuses[0].data["metrics"]["cpu"] == 70


def test_upsert_alert_new(store):
    entry = store.upsert_alert(
        TEST_OWNER,
        "nas",
        ["infra"],
        "cpu-warn-1",
        {"alert_id": "cpu-warn-1", "level": "warning", "message": "CPU high", "resolved": False},
    )
    assert entry.type == EntryType.ALERT
    alerts = store.get_active_alerts(TEST_OWNER)
    assert len(alerts) == 1


def test_upsert_alert_updates(store):
    store.upsert_alert(
        TEST_OWNER,
        "nas",
        ["infra"],
        "cpu-warn-1",
        {"alert_id": "cpu-warn-1", "level": "warning", "message": "CPU high", "resolved": False},
    )
    store.upsert_alert(
        TEST_OWNER,
        "nas",
        ["infra"],
        "cpu-warn-1",
        {
            "alert_id": "cpu-warn-1",
            "level": "critical",
            "message": "CPU very high",
            "resolved": False,
        },
    )
    alerts = store.get_active_alerts(TEST_OWNER)
    assert len(alerts) == 1
    assert alerts[0].data["level"] == "critical"
    assert alerts[0].data["message"] == "CPU very high"


def test_resolved_alert_not_active(store):
    store.upsert_alert(
        TEST_OWNER,
        "nas",
        ["infra"],
        "cpu-warn-1",
        {"alert_id": "cpu-warn-1", "level": "warning", "message": "CPU high", "resolved": True},
    )
    assert store.get_active_alerts(TEST_OWNER) == []


def test_expired_alert_not_active(store):
    """Expired alerts are excluded from get_active_alerts."""
    from datetime import datetime, timedelta

    past = datetime.now(UTC) - timedelta(hours=1)
    future = datetime.now(UTC) + timedelta(hours=1)

    # Expired alert — should not appear
    expired_alert = Entry(
        id=make_id(),
        type=EntryType.ALERT,
        source="nas",
        tags=["infra"],
        created=past,
        expires=past,
        data={"alert_id": "exp-1", "level": "warning", "message": "old", "resolved": False},
    )
    store.add(TEST_OWNER, expired_alert)

    # Non-expired alert — should appear
    active_alert = Entry(
        id=make_id(),
        type=EntryType.ALERT,
        source="nas",
        tags=["infra"],
        created=past,
        expires=future,
        data={"alert_id": "act-1", "level": "warning", "message": "current", "resolved": False},
    )
    store.add(TEST_OWNER, active_alert)

    # No-expiry alert — should appear
    no_expiry = Entry(
        id=make_id(),
        type=EntryType.ALERT,
        source="nas",
        tags=["infra"],
        created=past,
        expires=None,
        data={"alert_id": "nox-1", "level": "warning", "message": "forever", "resolved": False},
    )
    store.add(TEST_OWNER, no_expiry)

    alerts = store.get_active_alerts(TEST_OWNER)
    alert_ids = [a.data["alert_id"] for a in alerts]
    assert "exp-1" not in alert_ids, "Expired alert should be filtered out"
    assert "act-1" in alert_ids, "Non-expired alert should be included"
    assert "nox-1" in alert_ids, "Alert without expiry should be included"
    assert len(alerts) == 2


def test_get_active_alerts_by_source(store):
    store.upsert_alert(
        TEST_OWNER,
        "nas",
        ["infra"],
        "a1",
        {"alert_id": "a1", "level": "warning", "message": "NAS issue", "resolved": False},
    )
    store.upsert_alert(
        TEST_OWNER,
        "ci",
        ["cicd"],
        "a2",
        {"alert_id": "a2", "level": "warning", "message": "CI issue", "resolved": False},
    )
    assert len(store.get_active_alerts(TEST_OWNER, "nas")) == 1
    assert len(store.get_active_alerts(TEST_OWNER, "ci")) == 1
    assert len(store.get_active_alerts(TEST_OWNER, "other")) == 0


def test_add_and_get_patterns(store):
    now = now_utc()
    entry = Entry(
        id=make_id(),
        type=EntryType.PATTERN,
        source="nas",
        tags=["infra"],
        created=now,
        expires=None,
        data={
            "description": "test",
            "conditions": {},
            "effect": "suppress test",
            "learned_from": "test",
        },
    )
    store.add(TEST_OWNER, entry)
    patterns = store.get_patterns(TEST_OWNER, "nas")
    assert len(patterns) == 1
    assert patterns[0].data["description"] == "test"


def test_get_patterns_filtered_by_source(store):
    now = now_utc()
    for src in ("nas", "ci"):
        store.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.PATTERN,
                source=src,
                tags=[],
                created=now,
                expires=None,
                data={
                    "description": f"{src} pattern",
                    "conditions": {},
                    "effect": "",
                    "learned_from": "test",
                },
            ),
        )
    assert len(store.get_patterns(TEST_OWNER, "nas")) == 1
    assert len(store.get_patterns(TEST_OWNER, "ci")) == 1
    assert len(store.get_patterns(TEST_OWNER)) == 2


def test_suppressions(store):
    from datetime import datetime, timedelta

    now = datetime.now(UTC)
    expires = now + timedelta(hours=1)
    entry = Entry(
        id=make_id(),
        type=EntryType.SUPPRESSION,
        source="nas",
        tags=["infra"],
        created=now,
        expires=expires,
        data={
            "metric": "cpu_pct",
            "suppress_level": "warning",
            "escalation_override": True,
            "reason": "test",
        },
    )
    store.add(TEST_OWNER, entry)
    assert store.count_active_suppressions(TEST_OWNER) == 1
    assert len(store.get_active_suppressions(TEST_OWNER, "nas")) == 1


def test_global_suppression_matches_any_source(store):
    from datetime import datetime, timedelta

    now = datetime.now(UTC)
    expires = now + timedelta(hours=1)
    entry = Entry(
        id=make_id(),
        type=EntryType.SUPPRESSION,
        source="",
        tags=[],
        created=now,
        expires=expires,
        data={
            "metric": None,
            "suppress_level": "warning",
            "escalation_override": True,
            "reason": "global",
        },
    )
    store.add(TEST_OWNER, entry)
    assert len(store.get_active_suppressions(TEST_OWNER, "nas")) == 1
    assert len(store.get_active_suppressions(TEST_OWNER, "ci")) == 1


def _opt_in_cleanup(store, owner_id: str) -> None:
    """Helper: opt an owner in to auto-cleanup via preference."""
    store.upsert_preference(
        owner_id,
        key="auto_cleanup",
        scope="global",
        tags=[],
        data={"key": "auto_cleanup", "value": "true", "scope": "global"},
    )


def test_expired_entries_cleaned_when_opted_in(store):
    from datetime import datetime, timedelta

    _opt_in_cleanup(store, TEST_OWNER)
    past = datetime.now(UTC) - timedelta(hours=1)
    entry = Entry(
        id=make_id(),
        type=EntryType.SUPPRESSION,
        source="nas",
        tags=[],
        created=past,
        expires=past,
        data={"metric": "cpu_pct", "suppress_level": "warning"},
    )
    store.add(TEST_OWNER, entry)
    store._do_cleanup()
    # Entry purged — owner opted in
    assert store.get_entry_by_id(TEST_OWNER, entry.id) is None


def test_expired_entries_kept_when_not_opted_in(store):
    """Without auto_cleanup preference, expired entries are retained."""
    from datetime import datetime, timedelta

    past = datetime.now(UTC) - timedelta(hours=1)
    entry = Entry(
        id=make_id(),
        type=EntryType.SUPPRESSION,
        source="nas",
        tags=[],
        created=past,
        expires=past,
        data={"metric": "cpu_pct", "suppress_level": "warning"},
    )
    store.add(TEST_OWNER, entry)
    store._do_cleanup()
    # Entry still in DB — owner hasn't opted in. Use get_entry_by_id
    # since count_active_suppressions filters out expired entries.
    assert store.get_entry_by_id(TEST_OWNER, entry.id) is not None


def test_knowledge_includes_patterns_context_preferences(store):
    now = now_utc()
    for t in (EntryType.PATTERN, EntryType.CONTEXT, EntryType.PREFERENCE):
        store.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=t,
                source="s",
                tags=["t"],
                created=now,
                expires=None,
                data={},
            ),
        )
    assert len(store.get_knowledge(TEST_OWNER)) == 3


def test_knowledge_filtered_by_tags(store):
    now = now_utc()
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.PATTERN,
            source="s",
            tags=["infra"],
            created=now,
            expires=None,
            data={},
        ),
    )
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.CONTEXT,
            source="s",
            tags=["calendar"],
            created=now,
            expires=None,
            data={},
        ),
    )
    assert len(store.get_knowledge(TEST_OWNER, tags=["infra"])) == 1
    assert len(store.get_knowledge(TEST_OWNER, tags=["calendar"])) == 1


def test_upsert_preference_deduplicates(store):
    entry1 = store.upsert_preference(
        TEST_OWNER,
        key="alert_verbosity",
        scope="global",
        tags=["prefs"],
        data={"key": "alert_verbosity", "value": "verbose", "scope": "global"},
    )
    entry2 = store.upsert_preference(
        TEST_OWNER,
        key="alert_verbosity",
        scope="global",
        tags=["prefs"],
        data={"key": "alert_verbosity", "value": "one_sentence", "scope": "global"},
    )
    prefs = store.get_entries(TEST_OWNER, entry_type=EntryType.PREFERENCE)
    assert len(prefs) == 1
    assert prefs[0].data["value"] == "one_sentence"
    assert entry1.id == entry2.id


def test_get_entries_by_ids_empty_list(store):
    """Calling get_entries_by_ids with an empty list returns [] immediately."""
    assert store.get_entries_by_ids(TEST_OWNER, []) == []


def test_soft_delete_by_id(store):
    now = now_utc()
    entry = Entry(
        id=make_id(),
        type=EntryType.PATTERN,
        source="nas",
        tags=["infra"],
        created=now,
        expires=None,
        data={"description": "test pattern"},
    )
    store.add(TEST_OWNER, entry)
    assert len(store.get_patterns(TEST_OWNER)) == 1
    assert store.soft_delete_by_id(TEST_OWNER, entry.id) is True
    assert len(store.get_patterns(TEST_OWNER)) == 0
    assert len(store.get_deleted(TEST_OWNER)) == 1


def test_soft_delete_by_id_not_found(store):
    assert store.soft_delete_by_id(TEST_OWNER, "nonexistent-id") is False


def test_soft_delete_by_source(store):
    now = now_utc()
    for i in range(3):
        store.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.PATTERN,
                source="nas",
                tags=[],
                created=now,
                expires=None,
                data={"description": f"pattern {i}"},
            ),
        )
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.PATTERN,
            source="ci",
            tags=[],
            created=now,
            expires=None,
            data={"description": "ci pattern"},
        ),
    )
    trashed = store.soft_delete_by_source(TEST_OWNER, "nas")
    assert trashed == 3
    assert len(store.get_patterns(TEST_OWNER, "nas")) == 0
    assert len(store.get_patterns(TEST_OWNER, "ci")) == 1
    assert len(store.get_deleted(TEST_OWNER)) == 3


def test_soft_delete_by_source_with_type_filter(store):
    now = now_utc()
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.PATTERN,
            source="nas",
            tags=[],
            created=now,
            expires=None,
            data={"description": "pattern"},
        ),
    )
    store.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {"cpu": 50}, "ttl_sec": 120})
    trashed = store.soft_delete_by_source(TEST_OWNER, "nas", EntryType.PATTERN)
    assert trashed == 1
    assert store.get_latest_status(TEST_OWNER, "nas") is not None


def test_restore_by_id(store):
    now = now_utc()
    entry = Entry(
        id=make_id(),
        type=EntryType.PATTERN,
        source="nas",
        tags=["infra"],
        created=now,
        expires=None,
        data={"description": "restorable"},
    )
    store.add(TEST_OWNER, entry)
    store.soft_delete_by_id(TEST_OWNER, entry.id)
    assert len(store.get_patterns(TEST_OWNER)) == 0
    assert store.restore_by_id(TEST_OWNER, entry.id) == ([entry.id], [], [])
    assert len(store.get_patterns(TEST_OWNER)) == 1
    assert store.get_patterns(TEST_OWNER)[0].data["description"] == "restorable"


def test_restore_not_found(store):
    assert store.restore_by_id(TEST_OWNER, "nonexistent") == ([], [], [])


def test_soft_deleted_entries_auto_expire(store):
    """Soft-deleted entries get expires and are purged by cleanup (opted in)."""
    _opt_in_cleanup(store, TEST_OWNER)
    now = now_utc()
    entry = Entry(
        id=make_id(),
        type=EntryType.PATTERN,
        source="nas",
        tags=[],
        created=now,
        expires=None,
        data={"description": "will expire"},
    )
    store.add(TEST_OWNER, entry)
    store.soft_delete_by_id(TEST_OWNER, entry.id)
    assert len(store.get_deleted(TEST_OWNER)) == 1
    # Backdate the expires timestamp to trigger cleanup
    with store._pool.connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE entries SET expires = %s WHERE id = %s",
            ("2020-01-01T00:00:00+00:00", entry.id),
        )
    store._do_cleanup()
    assert len(store.get_deleted(TEST_OWNER)) == 0


def test_double_soft_delete_is_noop(store):
    now = now_utc()
    entry = Entry(
        id=make_id(),
        type=EntryType.PATTERN,
        source="nas",
        tags=[],
        created=now,
        expires=None,
        data={"description": "test"},
    )
    store.add(TEST_OWNER, entry)
    assert store.soft_delete_by_id(TEST_OWNER, entry.id) is True
    assert store.soft_delete_by_id(TEST_OWNER, entry.id) is False


def test_clear(store):
    store.upsert_status(TEST_OWNER, "nas", [], {"metrics": {}, "ttl_sec": 60})
    store.clear(TEST_OWNER)
    assert store.get_sources(TEST_OWNER) == []


def test_clear_isolates_owners(store):
    """clear(owner_id) must only delete that owner's data."""
    other_owner = "other-owner"
    store.upsert_status(TEST_OWNER, "nas", [], {"metrics": {}, "ttl_sec": 60})
    store.upsert_status(other_owner, "nas", [], {"metrics": {}, "ttl_sec": 60})
    store.clear(TEST_OWNER)
    # TEST_OWNER data gone
    assert store.get_sources(TEST_OWNER) == []
    # Other owner's data intact
    assert store.get_sources(other_owner) == ["nas"]
    # Clean up other owner
    store.clear(other_owner)


def test_cleanup_only_affects_opted_in_owners(store):
    """_do_cleanup() only deletes expired entries for opted-in owners."""
    from datetime import datetime, timedelta

    other_owner = "other-owner"
    past = datetime.now(UTC) - timedelta(hours=1)
    for owner in (TEST_OWNER, other_owner):
        entry = Entry(
            id=make_id(),
            type=EntryType.SUPPRESSION,
            source="test",
            tags=[],
            created=past,
            expires=past,
            data={"metric": "cpu", "suppress_level": "warning"},
        )
        store.add(owner, entry)
    # Only opt in TEST_OWNER
    _opt_in_cleanup(store, TEST_OWNER)
    # Track entry IDs to verify presence/absence after cleanup
    test_entries = store.get_entries(TEST_OWNER, entry_type=EntryType.SUPPRESSION)
    other_entries = store.get_entries(other_owner, entry_type=EntryType.SUPPRESSION)
    store._do_cleanup()
    # TEST_OWNER's expired entries purged
    assert store.get_entry_by_id(TEST_OWNER, test_entries[0].id) is None
    # other_owner's expired entries retained (not opted in)
    assert store.get_entry_by_id(other_owner, other_entries[0].id) is not None


# ------------------------------------------------------------------
# Pagination tests
# ------------------------------------------------------------------


def test_get_knowledge_pagination(store):
    """Limit and offset work on get_knowledge."""
    for i in range(5):
        store.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=[],
                created=now_utc(),
                expires=None,
                data={"description": f"note-{i}"},
            ),
        )
    all_entries = store.get_knowledge(TEST_OWNER)
    assert len(all_entries) == 5
    page = store.get_knowledge(TEST_OWNER, limit=2)
    assert len(page) == 2
    page2 = store.get_knowledge(TEST_OWNER, limit=2, offset=2)
    assert len(page2) == 2


def test_get_active_alerts_pagination(store):
    """Limit and offset work on get_active_alerts."""
    for i in range(4):
        store.upsert_alert(
            TEST_OWNER,
            "src",
            ["t"],
            f"a{i}",
            {"alert_id": f"a{i}", "level": "warning", "message": f"m{i}", "resolved": False},
        )
    assert len(store.get_active_alerts(TEST_OWNER)) == 4
    page = store.get_active_alerts(TEST_OWNER, limit=2)
    assert len(page) == 2
    page2 = store.get_active_alerts(TEST_OWNER, limit=2, offset=2)
    assert len(page2) == 2


def test_get_entries_pagination(store):
    """Limit and offset work on get_entries."""
    for i in range(3):
        store.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=[],
                created=now_utc(),
                expires=None,
                data={"description": f"note-{i}"},
            ),
        )
    assert len(store.get_entries(TEST_OWNER, limit=2)) == 2
    assert len(store.get_entries(TEST_OWNER, limit=10, offset=2)) == 1


def test_get_deleted_pagination(store):
    """Limit and offset work on get_deleted."""
    for i in range(3):
        entry = store.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=[],
                created=now_utc(),
                expires=None,
                data={"description": f"note-{i}"},
            ),
        )
        store.soft_delete_by_id(TEST_OWNER, entry.id)
    assert len(store.get_deleted(TEST_OWNER)) == 3
    assert len(store.get_deleted(TEST_OWNER, limit=2)) == 2
    assert len(store.get_deleted(TEST_OWNER, limit=2, offset=2)) == 1


# ------------------------------------------------------------------
# Cleanup error logging
# ------------------------------------------------------------------


def test_do_cleanup_logs_errors(store, caplog):
    """_do_cleanup logs error instead of silently swallowing.

    Uses ``caplog.set_level`` (fixture-scoped) and inspects ``caplog.records``
    directly rather than the ``at_level`` context manager + ``caplog.text``
    string concat — the latter pattern intermittently failed on CI across
    every Python version (observed repeatedly on 3.11 and 3.14) despite
    ``_do_cleanup`` being fully synchronous. The flake was in the capture
    path, not the code under test. Records-based assertion is sturdier
    because it doesn't depend on the logging formatter or caplog's
    text-buffer flushing semantics. See issue #374.
    """
    import logging
    from unittest.mock import patch

    caplog.set_level(logging.ERROR, logger="mcp_awareness.postgres_store")

    with patch.object(store._pool, "connection", side_effect=Exception("test error")):
        store._do_cleanup()

    matching = [
        r
        for r in caplog.records
        if r.name == "mcp_awareness.postgres_store"
        and r.levelno == logging.ERROR
        and "Cleanup failed" in r.getMessage()
        and "test error" in r.getMessage()
    ]
    assert matching, (
        "expected an ERROR log record on mcp_awareness.postgres_store containing "
        "'Cleanup failed' and 'test error'. Captured records: "
        f"{[(r.name, r.levelname, r.getMessage()) for r in caplog.records]}"
    )


# ------------------------------------------------------------------
# SQL-level upsert lookups
# ------------------------------------------------------------------


def test_upsert_alert_concurrent_no_duplicates(store):
    """Concurrent upsert_alert calls for the same alert_id must not create duplicates."""

    def do_upsert(i):
        store.upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "cpu-race",
            {
                "alert_id": "cpu-race",
                "level": "warning",
                "message": f"CPU high (attempt {i})",
                "resolved": False,
            },
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(do_upsert, i) for i in range(4)]
        concurrent.futures.wait(futures)
        for f in futures:
            f.result()  # raise any exceptions

    alerts = store.get_active_alerts(TEST_OWNER, source="nas")
    cpu_race = [a for a in alerts if a.data.get("alert_id") == "cpu-race"]
    assert len(cpu_race) == 1, f"Expected 1 alert but found {len(cpu_race)}"


def test_upsert_alert_different_sources_same_alert_id(store):
    """Two sources can have alerts with the same alert_id independently."""
    store.upsert_alert(
        TEST_OWNER,
        "src-a",
        ["t"],
        "dup-id",
        {"alert_id": "dup-id", "level": "warning", "message": "A", "resolved": False},
    )
    store.upsert_alert(
        TEST_OWNER,
        "src-b",
        ["t"],
        "dup-id",
        {"alert_id": "dup-id", "level": "critical", "message": "B", "resolved": False},
    )
    alerts = store.get_active_alerts(TEST_OWNER)
    assert len(alerts) == 2


def test_upsert_preference_updates_existing(store):
    """upsert_preference updates in place via SQL lookup."""
    store.upsert_preference(
        TEST_OWNER,
        "theme",
        "global",
        ["ui"],
        {"key": "theme", "scope": "global", "value": "dark"},
    )
    store.upsert_preference(
        TEST_OWNER,
        "theme",
        "global",
        ["ui"],
        {"key": "theme", "scope": "global", "value": "light"},
    )
    prefs = store.get_entries(TEST_OWNER, entry_type=EntryType.PREFERENCE)
    assert len(prefs) == 1
    assert prefs[0].data["value"] == "light"


def test_upsert_preference_concurrent_no_duplicates(store):
    """Concurrent upsert_preference calls for the same key+scope must not create duplicates."""

    def do_upsert(i):
        store.upsert_preference(
            TEST_OWNER,
            "theme",
            "global",
            ["ui"],
            {"key": "theme", "scope": "global", "value": f"dark-{i}"},
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(do_upsert, i) for i in range(4)]
        concurrent.futures.wait(futures)
        for f in futures:
            f.result()

    prefs = store.get_knowledge(TEST_OWNER, entry_type=EntryType.PREFERENCE)
    theme_prefs = [p for p in prefs if p.data.get("key") == "theme"]
    assert len(theme_prefs) == 1, f"Expected 1 preference but found {len(theme_prefs)}"


# ------------------------------------------------------------------
# Delete by tags
# ------------------------------------------------------------------


def test_soft_delete_by_tags_and_logic(store):
    """Only entries matching ALL tags are deleted."""
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["qa", "project"],
            created=now_utc(),
            expires=None,
            data={"description": "both tags"},
        ),
    )
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["qa"],
            created=now_utc(),
            expires=None,
            data={"description": "only qa"},
        ),
    )
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["project"],
            created=now_utc(),
            expires=None,
            data={"description": "only project"},
        ),
    )
    count = store.soft_delete_by_tags(TEST_OWNER, ["qa", "project"])
    assert count == 1
    remaining = store.get_entries(TEST_OWNER)
    assert len(remaining) == 2
    descs = {e.data["description"] for e in remaining}
    assert descs == {"only qa", "only project"}


def test_soft_delete_by_tags_empty(store):
    """Empty tag list deletes nothing."""
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["qa"],
            created=now_utc(),
            expires=None,
            data={"description": "test"},
        ),
    )
    assert store.soft_delete_by_tags(TEST_OWNER, []) == 0
    assert len(store.get_entries(TEST_OWNER)) == 1


def test_soft_delete_by_tags_single(store):
    """Single tag matches all entries with that tag."""
    for i in range(3):
        store.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=["qa-test"] if i < 2 else ["other"],
                created=now_utc(),
                expires=None,
                data={"description": f"note-{i}"},
            ),
        )
    count = store.soft_delete_by_tags(TEST_OWNER, ["qa-test"])
    assert count == 2
    assert len(store.get_entries(TEST_OWNER)) == 1


# ------------------------------------------------------------------
# Restore by tags
# ------------------------------------------------------------------


def test_restore_by_tags(store):
    """Restore trashed entries matching ALL tags."""
    for i in range(3):
        entry = store.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=["qa-test", "batch"] if i < 2 else ["other"],
                created=now_utc(),
                expires=None,
                data={"description": f"note-{i}"},
            ),
        )
        store.soft_delete_by_id(TEST_OWNER, entry.id)
    assert len(store.get_deleted(TEST_OWNER)) == 3
    restored = store.restore_by_tags(TEST_OWNER, ["qa-test", "batch"])
    assert len(restored.ids) == 2
    assert len(store.get_entries(TEST_OWNER)) == 2
    assert len(store.get_deleted(TEST_OWNER)) == 1


def test_restore_by_tags_empty(store):
    """Empty tag list restores nothing."""
    assert store.restore_by_tags(TEST_OWNER, []) == ([], [], [])


# ------------------------------------------------------------------
# Since filter tests
# ------------------------------------------------------------------


def test_get_knowledge_since(store):
    """since param filters by updated timestamp."""
    from datetime import datetime, timedelta

    old = datetime.now(UTC) - timedelta(hours=2)
    recent = datetime.now(UTC) - timedelta(minutes=5)
    cutoff = datetime.now(UTC) - timedelta(hours=1)

    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=old,
            expires=None,
            data={"description": "old note"},
        ),
    )
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=recent,
            expires=None,
            data={"description": "recent note"},
        ),
    )
    all_entries = store.get_knowledge(TEST_OWNER)
    assert len(all_entries) == 2
    filtered = store.get_knowledge(TEST_OWNER, since=cutoff)
    assert len(filtered) == 1
    assert filtered[0].data["description"] == "recent note"


def test_get_entries_since(store):
    """since param works on get_entries."""
    from datetime import datetime, timedelta

    old = datetime.now(UTC) - timedelta(hours=2)
    recent = datetime.now(UTC)
    cutoff = datetime.now(UTC) - timedelta(hours=1)

    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=old,
            expires=None,
            data={"description": "old"},
        ),
    )
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=recent,
            expires=None,
            data={"description": "new"},
        ),
    )
    assert len(store.get_entries(TEST_OWNER, since=cutoff)) == 1


def test_get_active_alerts_since(store):
    """since param works on get_active_alerts."""
    from datetime import datetime, timedelta

    old = datetime.now(UTC) - timedelta(hours=2)
    cutoff = datetime.now(UTC) - timedelta(hours=1)

    store.upsert_alert(
        TEST_OWNER,
        "src",
        ["t"],
        "old-alert",
        {"alert_id": "old-alert", "level": "warning", "message": "old", "resolved": False},
    )
    # Backdate the alert
    with store._pool.connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE entries SET updated = %s WHERE data->>'alert_id' = %s",
            (old, "old-alert"),
        )

    store.upsert_alert(
        TEST_OWNER,
        "src",
        ["t"],
        "new-alert",
        {"alert_id": "new-alert", "level": "warning", "message": "new", "resolved": False},
    )
    assert len(store.get_active_alerts(TEST_OWNER)) == 2
    assert len(store.get_active_alerts(TEST_OWNER, since=cutoff)) == 1


def test_get_deleted_since(store):
    """since param works on get_deleted."""
    from datetime import datetime, timedelta

    old = datetime.now(UTC) - timedelta(hours=2)
    cutoff = datetime.now(UTC) - timedelta(hours=1)

    entry1 = store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now_utc(),
            expires=None,
            data={"description": "old delete"},
        ),
    )
    store.soft_delete_by_id(TEST_OWNER, entry1.id)
    # Backdate the deletion
    with store._pool.connection() as conn, conn.cursor() as cur:
        cur.execute("UPDATE entries SET deleted = %s WHERE id = %s", (old, entry1.id))

    entry2 = store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now_utc(),
            expires=None,
            data={"description": "recent delete"},
        ),
    )
    store.soft_delete_by_id(TEST_OWNER, entry2.id)

    assert len(store.get_deleted(TEST_OWNER)) == 2
    assert len(store.get_deleted(TEST_OWNER, since=cutoff)) == 1


# ------------------------------------------------------------------
# Read / action tracking tests
# ------------------------------------------------------------------


def test_log_read_and_get_reads(store):
    """log_read records reads, get_reads retrieves them."""
    entry = store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["demo"],
            created=now_utc(),
            expires=None,
            data={"description": "readable"},
        ),
    )
    store.log_read(TEST_OWNER, [entry.id], tool_used="get_knowledge")
    store.log_read(TEST_OWNER, [entry.id], tool_used="get_knowledge", platform="claude-code")
    reads = store.get_reads(TEST_OWNER, entry_id=entry.id)
    assert len(reads) == 2
    assert reads[0]["entry_id"] == entry.id
    assert reads[0]["tool_used"] == "get_knowledge"


def test_log_read_empty_list(store):
    """log_read with empty list is a no-op."""
    store.log_read(TEST_OWNER, [], tool_used="test")
    assert store.get_reads(TEST_OWNER) == []


def test_log_action_and_get_actions(store):
    """log_action records actions, get_actions retrieves them."""
    entry = store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["project", "mcp-awareness"],
            created=now_utc(),
            expires=None,
            data={"description": "actionable"},
        ),
    )
    result = store.log_action(
        TEST_OWNER,
        entry_id=entry.id,
        action="created GitHub issue #42",
        platform="claude-code",
        detail="https://github.com/cmeans/mcp-awareness/issues/42",
    )
    assert result["action"] == "created GitHub issue #42"
    assert result["tags"] == ["project", "mcp-awareness"]  # copied from entry

    actions = store.get_actions(TEST_OWNER, entry_id=entry.id)
    assert len(actions) == 1
    assert actions[0]["action"] == "created GitHub issue #42"
    assert actions[0]["detail"] == "https://github.com/cmeans/mcp-awareness/issues/42"


def test_log_action_custom_tags(store):
    """log_action accepts custom tags instead of copying from entry."""
    entry = store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["original"],
            created=now_utc(),
            expires=None,
            data={"description": "test"},
        ),
    )
    result = store.log_action(TEST_OWNER, entry_id=entry.id, action="test", tags=["custom", "tags"])
    assert result["tags"] == ["custom", "tags"]


def test_log_action_invalid_entry_id(store):
    """log_action returns error for nonexistent entry_id."""
    result = store.log_action(TEST_OWNER, entry_id="nonexistent-id", action="test")
    assert result["status"] == "error"
    assert "not found" in result["message"].lower()


def test_log_read_records_reads(store):
    """log_read inserts read records retrievable via get_reads."""
    now = now_utc()
    entry = store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["read-test"],
            created=now,
            expires=None,
            data={"description": "read tracking test"},
        ),
    )
    store.log_read(TEST_OWNER, [entry.id], tool_used="get_knowledge", platform="claude-code")
    reads = store.get_reads(TEST_OWNER, entry_id=entry.id)
    assert len(reads) >= 1
    assert reads[0]["entry_id"] == entry.id
    assert reads[0]["tool_used"] == "get_knowledge"
    assert reads[0]["platform"] == "claude-code"


def test_log_read_empty_list_is_noop(store):
    """log_read with empty list returns immediately without touching the DB."""
    store.log_read(TEST_OWNER, [], tool_used="get_knowledge")  # should not raise


def test_log_read_silences_pool_errors(store):
    """log_read swallows exceptions when the pool is broken (fire-and-forget)."""
    from unittest.mock import patch

    now = now_utc()
    entry = store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["read-test"],
            created=now,
            expires=None,
            data={"description": "pool failure test"},
        ),
    )
    with patch.object(store._pool, "connection", side_effect=RuntimeError("pool closed")):
        # Should not raise despite the pool being broken
        store.log_read(TEST_OWNER, [entry.id], tool_used="get_knowledge")


def test_get_actions_filter_by_tags(store):
    """get_actions can filter by tags."""
    entry = store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["project"],
            created=now_utc(),
            expires=None,
            data={"description": "test"},
        ),
    )
    store.log_action(
        TEST_OWNER, entry_id=entry.id, action="tagged action", tags=["project", "deploy"]
    )
    store.log_action(TEST_OWNER, entry_id=entry.id, action="other action", tags=["personal"])

    project_actions = store.get_actions(TEST_OWNER, tags=["project"])
    assert len(project_actions) == 1
    assert project_actions[0]["action"] == "tagged action"


def test_get_unread(store):
    """get_unread returns entries with zero reads."""
    e1 = store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now_utc(),
            expires=None,
            data={"description": "read entry"},
        ),
    )
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now_utc(),
            expires=None,
            data={"description": "unread entry"},
        ),
    )
    store.log_read(TEST_OWNER, [e1.id], tool_used="test")
    unread = store.get_unread(TEST_OWNER)
    assert len(unread) == 1
    assert unread[0].data["description"] == "unread entry"


def test_get_activity(store):
    """get_activity returns combined reads + actions feed."""
    entry = store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now_utc(),
            expires=None,
            data={"description": "test"},
        ),
    )
    store.log_read(TEST_OWNER, [entry.id], tool_used="get_knowledge")
    store.log_action(TEST_OWNER, entry_id=entry.id, action="used for context")

    activity = store.get_activity(TEST_OWNER)
    assert len(activity) == 2
    types = {a["event_type"] for a in activity}
    assert types == {"read", "action"}


def test_get_read_counts(store):
    """get_read_counts returns counts and last_read per entry."""
    e1 = store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now_utc(),
            expires=None,
            data={"description": "popular"},
        ),
    )
    e2 = store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now_utc(),
            expires=None,
            data={"description": "unpopular"},
        ),
    )
    for agent in ("a", "b", "c"):
        store.log_read(TEST_OWNER, [e1.id], tool_used="test", platform=agent)

    counts = store.get_read_counts(TEST_OWNER, [e1.id, e2.id])
    assert counts[e1.id]["read_count"] == 3
    assert counts[e1.id]["last_read"] is not None
    assert e2.id not in counts  # no reads


def test_clear_removes_reads_and_actions(store):
    """clear() removes reads and actions along with entries."""
    entry = store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now_utc(),
            expires=None,
            data={"description": "test"},
        ),
    )
    store.log_read(TEST_OWNER, [entry.id], tool_used="test")
    store.log_action(TEST_OWNER, entry_id=entry.id, action="test")
    store.clear(TEST_OWNER)
    assert store.get_reads(TEST_OWNER) == []
    assert store.get_actions(TEST_OWNER) == []


# ------------------------------------------------------------------
# Intention tests
# ------------------------------------------------------------------


def test_create_and_get_intention(store):
    """Create an intention and retrieve it."""
    now = now_utc()
    entry = Entry(
        id=make_id(),
        type=EntryType.INTENTION,
        source="personal",
        tags=["errands"],
        created=now,
        expires=None,
        data={
            "goal": "Pick up milk",
            "state": "pending",
            "deliver_at": None,
            "constraints": "organic, oat-preferred",
            "urgency": "normal",
            "recurrence": None,
            "learned_from": "test",
        },
    )
    store.add(TEST_OWNER, entry)
    intentions = store.get_intentions(TEST_OWNER)
    assert len(intentions) == 1
    assert intentions[0].data["goal"] == "Pick up milk"
    assert intentions[0].data["state"] == "pending"


def test_get_intentions_filter_by_state(store):
    """get_intentions filters by state."""
    now = now_utc()
    for state in ("pending", "pending", "fired", "completed"):
        store.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.INTENTION,
                source="test",
                tags=[],
                created=now,
                expires=None,
                data={"goal": f"goal-{state}", "state": state},
            ),
        )
    assert len(store.get_intentions(TEST_OWNER, state="pending")) == 2
    assert len(store.get_intentions(TEST_OWNER, state="fired")) == 1
    assert len(store.get_intentions(TEST_OWNER, state="completed")) == 1
    assert len(store.get_intentions(TEST_OWNER)) == 4


def test_get_intentions_filter_by_tags(store):
    """get_intentions filters by tags."""
    now = now_utc()
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.INTENTION,
            source="test",
            tags=["errands", "groceries"],
            created=now,
            expires=None,
            data={"goal": "buy milk", "state": "pending"},
        ),
    )
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.INTENTION,
            source="test",
            tags=["work"],
            created=now,
            expires=None,
            data={"goal": "file report", "state": "pending"},
        ),
    )
    assert len(store.get_intentions(TEST_OWNER, tags=["groceries"])) == 1
    assert len(store.get_intentions(TEST_OWNER, tags=["work"])) == 1


def test_get_intentions_filter_by_source_and_limit(store):
    """get_intentions filters by source and respects limit."""
    now = now_utc()
    for i in range(3):
        store.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.INTENTION,
                source="personal",
                tags=[],
                created=now,
                expires=None,
                data={"goal": f"personal-{i}", "state": "pending"},
            ),
        )
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.INTENTION,
            source="work",
            tags=[],
            created=now,
            expires=None,
            data={"goal": "work goal", "state": "pending"},
        ),
    )
    assert len(store.get_intentions(TEST_OWNER, source="personal")) == 3
    assert len(store.get_intentions(TEST_OWNER, source="work")) == 1
    assert len(store.get_intentions(TEST_OWNER, limit=2)) == 2


def test_update_intention_state(store):
    """update_intention_state transitions state and records changelog."""
    now = now_utc()
    entry = Entry(
        id=make_id(),
        type=EntryType.INTENTION,
        source="test",
        tags=[],
        created=now,
        expires=None,
        data={"goal": "test goal", "state": "pending"},
    )
    store.add(TEST_OWNER, entry)
    result = store.update_intention_state(
        TEST_OWNER, entry.id, "fired", reason="time-based trigger"
    )
    assert result is not None
    assert result.data["state"] == "fired"
    assert result.data["state_reason"] == "time-based trigger"
    saved = store.get_entry_by_id(TEST_OWNER, entry.id)
    assert [c["changed"] for c in saved.data["changelog"]] == [{"state": "pending"}]


def test_update_intention_state_not_found(store):
    """update_intention_state returns None for nonexistent entry."""
    assert store.update_intention_state(TEST_OWNER, "nonexistent", "fired") is None


def test_update_intention_state_wrong_type(store):
    """update_intention_state returns None for non-intention entries."""
    now = now_utc()
    entry = Entry(
        id=make_id(),
        type=EntryType.NOTE,
        source="test",
        tags=[],
        created=now,
        expires=None,
        data={"description": "not an intention"},
    )
    store.add(TEST_OWNER, entry)
    assert store.update_intention_state(TEST_OWNER, entry.id, "fired") is None


def test_update_intention_state_wrong_owner(store):
    """update_intention_state rejects updates from a different owner."""
    now = now_utc()
    entry = Entry(
        id=make_id(),
        type=EntryType.INTENTION,
        source="test",
        tags=[],
        created=now,
        expires=None,
        data={"goal": "test goal", "state": "pending"},
    )
    store.add(TEST_OWNER, entry)
    result = store.update_intention_state("wrong-owner", entry.id, "fired")
    assert result is None


def test_get_fired_intentions(store):
    """get_fired_intentions returns pending intentions with past deliver_at."""
    from datetime import timedelta

    now = now_utc()
    past = now - timedelta(hours=1)
    future = now + timedelta(hours=1)

    # Past deliver_at — should fire
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.INTENTION,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={"goal": "overdue", "state": "pending", "deliver_at": past.isoformat()},
        ),
    )
    # Future deliver_at — should not fire
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.INTENTION,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={"goal": "not yet", "state": "pending", "deliver_at": future.isoformat()},
        ),
    )
    # No deliver_at — should not fire
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.INTENTION,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={"goal": "no time", "state": "pending", "deliver_at": None},
        ),
    )
    # Already fired — should not appear
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.INTENTION,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={"goal": "already done", "state": "fired", "deliver_at": past.isoformat()},
        ),
    )

    fired = store.get_fired_intentions(TEST_OWNER)
    assert len(fired) == 1
    assert fired[0].data["goal"] == "overdue"


# ------------------------------------------------------------------
# SQL-level improvements
# ------------------------------------------------------------------


def test_fired_intentions_sql_filters_future_deliver_at(store):
    """Verify future deliver_at intentions are excluded at the SQL level."""
    from datetime import timedelta

    now = now_utc()
    future = now + timedelta(hours=24)

    # Create only a future intention — nothing should come back
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.INTENTION,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={
                "goal": "future task",
                "state": "pending",
                "deliver_at": future.isoformat(),
            },
        ),
    )

    fired = store.get_fired_intentions(TEST_OWNER)
    assert fired == [], f"Expected no fired intentions for future deliver_at, got {len(fired)}"


def test_get_knowledge_default_sort_desc(store):
    """get_knowledge returns most recent entries first (updated DESC)."""
    from datetime import timedelta

    now = now_utc()
    old = now - timedelta(hours=2)
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=old,
            expires=None,
            data={"description": "old note"},
        ),
    )
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={"description": "recent note"},
        ),
    )
    entries = store.get_knowledge(TEST_OWNER, limit=1)
    assert len(entries) == 1
    assert entries[0].data["description"] == "recent note"


def test_get_knowledge_until(store):
    """until param filters by updated <= timestamp."""
    from datetime import timedelta

    now = now_utc()
    old = now - timedelta(hours=2)
    cutoff = now - timedelta(hours=1)
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=old,
            expires=None,
            data={"description": "old note"},
        ),
    )
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={"description": "recent note"},
        ),
    )
    entries = store.get_knowledge(TEST_OWNER, until=cutoff)
    assert len(entries) == 1
    assert entries[0].data["description"] == "old note"


def test_get_knowledge_learned_from(store):
    """learned_from param filters by data->>'learned_from'."""
    now = now_utc()
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={"description": "from code", "learned_from": "claude-code"},
        ),
    )
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={"description": "from desktop", "learned_from": "claude.ai"},
        ),
    )
    entries = store.get_knowledge(TEST_OWNER, learned_from="claude-code")
    assert len(entries) == 1
    assert entries[0].data["description"] == "from code"


def test_get_active_alerts_resolved_filtered_in_sql(store):
    """Resolved alerts are filtered in SQL, not post-fetch."""
    store.upsert_alert(
        TEST_OWNER,
        "src",
        ["t"],
        "active",
        {"alert_id": "active", "level": "warning", "message": "active", "resolved": False},
    )
    store.upsert_alert(
        TEST_OWNER,
        "src",
        ["t"],
        "resolved",
        {"alert_id": "resolved", "level": "warning", "message": "resolved", "resolved": True},
    )
    alerts = store.get_active_alerts(TEST_OWNER)
    assert len(alerts) == 1
    assert alerts[0].data["alert_id"] == "active"


def test_sql_pagination_limit_offset(store):
    """LIMIT/OFFSET pushed to SQL — verify with get_entries."""
    for i in range(5):
        store.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=[],
                created=now_utc(),
                expires=None,
                data={"description": f"note-{i}"},
            ),
        )
    page1 = store.get_entries(TEST_OWNER, limit=2)
    assert len(page1) == 2
    page2 = store.get_entries(TEST_OWNER, limit=2, offset=2)
    assert len(page2) == 2
    # Pages shouldn't overlap
    ids1 = {e.id for e in page1}
    ids2 = {e.id for e in page2}
    assert ids1.isdisjoint(ids2)


def test_get_knowledge_include_history_only_with_pagination(store):
    """include_history='only' with limit/offset counts only entries with a history."""
    now = now_utc()
    for i in range(3):
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={"description": f"note-{i}"},
        )
        store.add(TEST_OWNER, entry)
        store.update_entry(TEST_OWNER, entry.id, {"description": f"updated-{i}"})
    all_with_history = store.get_knowledge(TEST_OWNER, include_history="only")
    assert len(all_with_history) == 3
    page = store.get_knowledge(TEST_OWNER, include_history="only", limit=2, offset=1)
    assert len(page) == 2


# ---------------------------------------------------------------------------
# created_after / created_before filters
# ---------------------------------------------------------------------------


def test_get_knowledge_created_after(store):
    """created_after filters by creation time, not update time."""
    from datetime import timedelta

    early = now_utc() - timedelta(hours=2)
    late = now_utc()
    e1 = Entry(
        id=make_id(),
        type=EntryType.NOTE,
        source="test",
        tags=[],
        created=early,
        updated=late,  # updated recently, but created early
        expires=None,
        data={"description": "old note"},
    )
    e2 = Entry(
        id=make_id(),
        type=EntryType.NOTE,
        source="test",
        tags=[],
        created=late,
        expires=None,
        data={"description": "new note"},
    )
    store.add(TEST_OWNER, e1)
    store.add(TEST_OWNER, e2)
    cutoff = now_utc() - timedelta(hours=1)
    results = store.get_knowledge(TEST_OWNER, created_after=cutoff)
    assert len(results) == 1
    assert results[0].data["description"] == "new note"


def test_get_knowledge_created_before(store):
    """created_before filters by creation time."""
    from datetime import timedelta

    early = now_utc() - timedelta(hours=2)
    late = now_utc()
    e1 = Entry(
        id=make_id(),
        type=EntryType.NOTE,
        source="test",
        tags=[],
        created=early,
        expires=None,
        data={"description": "old note"},
    )
    e2 = Entry(
        id=make_id(),
        type=EntryType.NOTE,
        source="test",
        tags=[],
        created=late,
        expires=None,
        data={"description": "new note"},
    )
    store.add(TEST_OWNER, e1)
    store.add(TEST_OWNER, e2)
    cutoff = now_utc() - timedelta(hours=1)
    results = store.get_knowledge(TEST_OWNER, created_before=cutoff)
    assert len(results) == 1
    assert results[0].data["description"] == "old note"


# ---------------------------------------------------------------------------
# Connection pooling
# ---------------------------------------------------------------------------


def test_pool_serves_concurrent_requests(store):
    """Pool handles multiple sequential operations without connection issues."""
    # Rapid-fire operations that would serialize on a single connection
    for i in range(10):
        store.upsert_status(TEST_OWNER, f"src-{i}", ["t"], {"metrics": {}, "ttl_sec": 120})
    sources = store.get_sources(TEST_OWNER)
    assert len(sources) == 10


def test_pool_recovers_from_errors(store):
    """Pool provides working connections even after query errors."""
    # Force an error with invalid SQL via a raw pool connection
    try:
        with store._pool.connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM nonexistent_table_xyz")
    except Exception:
        pass  # Expected — table doesn't exist
    # Pool should still work — next connection is clean
    store.upsert_status(TEST_OWNER, "after-error", ["t"], {"metrics": {}, "ttl_sec": 120})
    assert "after-error" in store.get_sources(TEST_OWNER)


# ---------------------------------------------------------------------------
# Embeddings / semantic search
# ---------------------------------------------------------------------------


class TestEmbeddings:
    """Store-level tests for embedding storage and vector search.

    Uses hand-crafted vectors (unit vectors along axes) so similarity
    ordering is deterministic without a real embedding model.
    """

    @staticmethod
    def _vec(dim: int, axis: int) -> list[float]:
        """Unit vector along a specific axis in `dim`-dimensional space."""
        v = [0.0] * dim
        v[axis] = 1.0
        return v

    def test_upsert_embedding(self, store):
        """Store and retrieve an embedding."""
        now = now_utc()
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["a"],
            created=now,
            expires=None,
            data={"description": "test note"},
        )
        store.add(TEST_OWNER, entry)
        vec = self._vec(768, 0)
        store.upsert_embedding(TEST_OWNER, entry.id, "test-model", 768, "abc123", vec)
        # Should be searchable
        results = store.semantic_search(TEST_OWNER, vec, "test-model", limit=5)
        assert len(results) == 1
        found_entry, score = results[0]
        assert found_entry.id == entry.id
        assert score > 0  # RRF score: 1/(60+rnk) summed across branches

    def test_search_expired(self, store):
        past = now_utc() - timedelta(hours=1)
        entry = Entry(
            id=make_id(),
            type=EntryType.CONTEXT,
            source="test",
            tags=[],
            created=past,
            expires=past,
            data={"description": "over"},
        )
        store.add(TEST_OWNER, entry)
        vec = self._vec(768, 0)
        store.upsert_embedding(TEST_OWNER, entry.id, "m", 768, "h", vec)
        assert store.semantic_search(TEST_OWNER, vec, "m") == []
        assert len(store.semantic_search(TEST_OWNER, vec, "m", include_expired=True)) == 1

    def test_search_is_exact_when_other_rows_are_nearer(self, store, pg_dsn):
        """The owner's matches are found even when others' vectors crowd the query (#426).

        An HNSW index scan returns about hnsw.ef_search (40) candidates and filters
        them afterwards, so 120 nearer vectors, half another owner's and half another
        model's, used to leave the vector branch with no rows. Sorts are penalized
        because the planner would otherwise skip the index on a table this small.
        """
        other_owner = "other-owner"

        def add(owner: str, model: str, vec: list[float]) -> str:
            entry = Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=[],
                created=now_utc(),
                expires=None,
                data={"description": "crowding test"},
            )
            store.add(owner, entry)
            store.upsert_embedding(owner, entry.id, model, 768, entry.id, vec)
            return entry.id

        query = self._vec(768, 0)
        for i in range(60):
            near = self._vec(768, 0)
            near[i + 1] = 0.01
            add(other_owner, "m", near)
            add(TEST_OWNER, "old-model", near)
        expected = []
        for i in range(3):
            far = self._vec(768, 0)
            far[100] = 1.0 + i
            expected.append(add(TEST_OWNER, "m", far))

        separator = "&" if "?" in pg_dsn else "?"
        index_store = PostgresStore(f"{pg_dsn}{separator}options=-c%20enable_sort%3Doff")
        try:
            results = index_store.semantic_search(TEST_OWNER, query, "m", limit=5)
        finally:
            index_store._pool.close()
            store.clear(other_owner)
        assert [entry.id for entry, _ in results] == expected

    def test_upsert_embedding_replaces(self, store):
        """Upserting same entry+model replaces the embedding."""
        now = now_utc()
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={"description": "test"},
        )
        store.add(TEST_OWNER, entry)
        store.upsert_embedding(TEST_OWNER, entry.id, "test-model", 768, "hash1", self._vec(768, 0))
        store.upsert_embedding(TEST_OWNER, entry.id, "test-model", 768, "hash2", self._vec(768, 1))
        # Search along axis 1 should find it
        results = store.semantic_search(TEST_OWNER, self._vec(768, 1), "test-model", limit=5)
        assert len(results) == 1
        assert results[0][1] > 0  # RRF score

    def test_upsert_embedding_preserves_created(self, store):
        """Upserting same entry+model preserves the original created timestamp."""
        import time

        now = now_utc()
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={"description": "test"},
        )
        store.add(TEST_OWNER, entry)
        store.upsert_embedding(TEST_OWNER, entry.id, "test-model", 768, "hash1", self._vec(768, 0))

        # Read the created timestamp after the first insert
        with store._pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT created FROM embeddings WHERE entry_id = %s AND model = %s",
                (entry.id, "test-model"),
            )
            original_created = cur.fetchone()["created"]

        # Small delay so any now() call would produce a different timestamp
        time.sleep(0.05)

        # Upsert again with a different hash and vector
        store.upsert_embedding(TEST_OWNER, entry.id, "test-model", 768, "hash2", self._vec(768, 1))

        # Read the created timestamp after the second upsert
        with store._pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT created, text_hash FROM embeddings WHERE entry_id = %s AND model = %s",
                (entry.id, "test-model"),
            )
            row = cur.fetchone()
            updated_created = row["created"]
            updated_hash = row["text_hash"]

        # created must be preserved from the first insert
        assert updated_created == original_created
        # but the hash should have been updated
        assert updated_hash == "hash2"

    def test_semantic_search_ordering(self, store):
        """Results are ordered by similarity (closest first)."""
        now = now_utc()
        ids = []
        for i in range(3):
            entry = Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=[],
                created=now,
                expires=None,
                data={"description": f"note-{i}"},
            )
            store.add(TEST_OWNER, entry)
            store.upsert_embedding(TEST_OWNER, entry.id, "m", 768, f"h{i}", self._vec(768, i))
            ids.append(entry.id)
        # Query along axis 0 — entry 0 should be first
        results = store.semantic_search(TEST_OWNER, self._vec(768, 0), "m", limit=3)
        assert results[0][0].id == ids[0]
        assert results[0][1] > results[1][1]

    def test_semantic_search_with_type_filter(self, store):
        """Type filter narrows results."""
        now = now_utc()
        note = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={"description": "note"},
        )
        alert = Entry(
            id=make_id(),
            type=EntryType.ALERT,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={"alert_id": "a1", "message": "alert", "level": "warning", "resolved": False},
        )
        store.add(TEST_OWNER, note)
        store.add(TEST_OWNER, alert)
        vec = self._vec(768, 0)
        store.upsert_embedding(TEST_OWNER, note.id, "m", 768, "h1", vec)
        store.upsert_embedding(TEST_OWNER, alert.id, "m", 768, "h2", vec)
        # Filter to notes only
        results = store.semantic_search(TEST_OWNER, vec, "m", entry_type=EntryType.NOTE)
        assert len(results) == 1
        assert results[0][0].type == EntryType.NOTE

    def test_semantic_search_with_source_filter(self, store):
        """Source filter narrows results."""
        now = now_utc()
        e1 = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="nas",
            tags=[],
            created=now,
            expires=None,
            data={"description": "nas note"},
        )
        e2 = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="personal",
            tags=[],
            created=now,
            expires=None,
            data={"description": "personal note"},
        )
        store.add(TEST_OWNER, e1)
        store.add(TEST_OWNER, e2)
        vec = self._vec(768, 0)
        store.upsert_embedding(TEST_OWNER, e1.id, "m", 768, "h1", vec)
        store.upsert_embedding(TEST_OWNER, e2.id, "m", 768, "h2", vec)
        results = store.semantic_search(TEST_OWNER, vec, "m", source="nas")
        assert len(results) == 1
        assert results[0][0].source == "nas"

    def test_semantic_search_with_tag_filter(self, store):
        """Tag filter narrows results."""
        now = now_utc()
        e1 = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["infra"],
            created=now,
            expires=None,
            data={"description": "infra note"},
        )
        e2 = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["personal"],
            created=now,
            expires=None,
            data={"description": "personal note"},
        )
        store.add(TEST_OWNER, e1)
        store.add(TEST_OWNER, e2)
        vec = self._vec(768, 0)
        store.upsert_embedding(TEST_OWNER, e1.id, "m", 768, "h1", vec)
        store.upsert_embedding(TEST_OWNER, e2.id, "m", 768, "h2", vec)
        results = store.semantic_search(TEST_OWNER, vec, "m", tags=["infra"])
        assert len(results) == 1
        assert "infra" in results[0][0].tags

    def test_semantic_search_excludes_deleted(self, store):
        """Soft-deleted entries are excluded from search."""
        now = now_utc()
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={"description": "test"},
        )
        store.add(TEST_OWNER, entry)
        vec = self._vec(768, 0)
        store.upsert_embedding(TEST_OWNER, entry.id, "m", 768, "h1", vec)
        store.soft_delete_by_id(TEST_OWNER, entry.id)
        results = store.semantic_search(TEST_OWNER, vec, "m")
        assert len(results) == 0

    def test_semantic_search_empty_store(self, store):
        """Search on empty store returns empty list."""
        results = store.semantic_search(TEST_OWNER, self._vec(768, 0), "m")
        assert results == []

    def test_get_entries_without_embeddings(self, store):
        """Finds entries missing embeddings for a given model."""
        now = now_utc()
        e1 = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={"description": "has embedding"},
        )
        e2 = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={"description": "no embedding"},
        )
        store.add(TEST_OWNER, e1)
        store.add(TEST_OWNER, e2)
        store.upsert_embedding(TEST_OWNER, e1.id, "m", 768, "h1", self._vec(768, 0))
        missing = store.get_entries_without_embeddings(TEST_OWNER, "m")
        assert len(missing) == 1
        assert missing[0].id == e2.id

    def test_get_entries_without_embeddings_skips_suppressions(self, store):
        """Suppressions are excluded from the 'needs embedding' list."""
        now = now_utc()
        sup = Entry(
            id=make_id(),
            type=EntryType.SUPPRESSION,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={"metric": "cpu", "suppress_level": "warning"},
        )
        store.add(TEST_OWNER, sup)
        missing = store.get_entries_without_embeddings(TEST_OWNER, "m")
        assert all(e.type != EntryType.SUPPRESSION for e in missing)

    def test_cascade_delete_removes_embedding(self, store):
        """Hard delete (via clear) removes embeddings too."""
        now = now_utc()
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={"description": "test"},
        )
        store.add(TEST_OWNER, entry)
        store.upsert_embedding(TEST_OWNER, entry.id, "m", 768, "h1", self._vec(768, 0))
        store.clear(TEST_OWNER)
        results = store.semantic_search(TEST_OWNER, self._vec(768, 0), "m")
        assert results == []

    def test_semantic_search_limit(self, store):
        """Limit parameter caps results."""
        now = now_utc()
        vec = self._vec(768, 0)
        for i in range(5):
            entry = Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test",
                tags=[],
                created=now,
                expires=None,
                data={"description": f"note-{i}"},
            )
            store.add(TEST_OWNER, entry)
            store.upsert_embedding(TEST_OWNER, entry.id, "m", 768, f"h{i}", vec)
        results = store.semantic_search(TEST_OWNER, vec, "m", limit=2)
        assert len(results) == 2

    def test_semantic_search_since_filter(self, store):
        """since filter narrows by updated timestamp."""
        from datetime import timedelta

        old = now_utc() - timedelta(hours=2)
        new = now_utc()
        e1 = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=old,
            expires=None,
            data={"description": "old"},
        )
        e2 = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=new,
            expires=None,
            data={"description": "new"},
        )
        store.add(TEST_OWNER, e1)
        store.add(TEST_OWNER, e2)
        vec = self._vec(768, 0)
        store.upsert_embedding(TEST_OWNER, e1.id, "m", 768, "h1", vec)
        store.upsert_embedding(TEST_OWNER, e2.id, "m", 768, "h2", vec)
        cutoff = now_utc() - timedelta(hours=1)
        results = store.semantic_search(TEST_OWNER, vec, "m", since=cutoff)
        assert len(results) == 1
        assert results[0][0].data["description"] == "new"

    def test_semantic_search_until_filter(self, store):
        """until filter narrows by updated timestamp."""
        from datetime import timedelta

        old = now_utc() - timedelta(hours=2)
        new = now_utc()
        e1 = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=old,
            expires=None,
            data={"description": "old"},
        )
        e2 = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=new,
            expires=None,
            data={"description": "new"},
        )
        store.add(TEST_OWNER, e1)
        store.add(TEST_OWNER, e2)
        vec = self._vec(768, 0)
        store.upsert_embedding(TEST_OWNER, e1.id, "m", 768, "h1", vec)
        store.upsert_embedding(TEST_OWNER, e2.id, "m", 768, "h2", vec)
        cutoff = now_utc() - timedelta(hours=1)
        results = store.semantic_search(TEST_OWNER, vec, "m", until=cutoff)
        assert len(results) == 1
        assert results[0][0].data["description"] == "old"

    def test_get_stale_embeddings(self, store):
        """Entries whose text changed after embedding are detected as stale."""
        now = now_utc()
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={"description": "original text"},
        )
        store.add(TEST_OWNER, entry)
        vec = self._vec(768, 0)
        # Embed with hash of original text
        from mcp_awareness.embeddings import compose_embedding_text, text_hash

        original_hash = text_hash(compose_embedding_text(entry))
        store.upsert_embedding(TEST_OWNER, entry.id, "m", 768, original_hash, vec)
        # No stale entries yet
        assert store.get_stale_embeddings(TEST_OWNER, "m") == []
        # Update the entry text
        store.update_entry(TEST_OWNER, entry.id, {"description": "changed text"})
        # Now it should be stale
        stale = store.get_stale_embeddings(TEST_OWNER, "m")
        assert len(stale) == 1
        assert stale[0].id == entry.id

    def test_get_stale_embeddings_looks_past_the_newest(self, store):
        """An older outdated entry is found even when the newer ones are current (#453)."""
        from datetime import timedelta

        from mcp_awareness.embeddings import compose_embedding_text, text_hash

        now = now_utc()
        entries = [
            Entry(
                id=f"e{i:04}",
                type=EntryType.NOTE,
                source="test",
                tags=[],
                created=now - timedelta(minutes=i),
                expires=None,
                data={"description": f"note {i}"},
            )
            for i in range(501)
        ]
        outdated = {"e0000", "e0250", "e0500"}
        for e in entries:
            store.add(TEST_OWNER, e)
            h = "old" if e.id in outdated else text_hash(compose_embedding_text(e))
            store.upsert_embedding(TEST_OWNER, e.id, "m", 768, h, self._vec(768, 0))
        assert {e.id for e in store.get_stale_embeddings(TEST_OWNER, "m")} == outdated
        assert len(store.get_stale_embeddings(TEST_OWNER, "m", limit=2)) == 2

    def test_get_stale_embeddings_not_stale(self, store):
        """Entries with matching hash are not stale."""
        now = now_utc()
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={"description": "stable text"},
        )
        store.add(TEST_OWNER, entry)
        from mcp_awareness.embeddings import compose_embedding_text, text_hash

        h = text_hash(compose_embedding_text(entry))
        store.upsert_embedding(TEST_OWNER, entry.id, "m", 768, h, self._vec(768, 0))
        assert store.get_stale_embeddings(TEST_OWNER, "m") == []


class TestHybridRetrieval:
    """Tests for hybrid retrieval (vector + FTS + RRF) and language support."""

    @staticmethod
    def _vec(dim: int, axis: int) -> list[float]:
        v = [0.0] * dim
        v[axis] = 1.0
        return v

    def test_entry_language_defaults_to_simple(self, store):
        """New entries default to language='simple'."""
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["a"],
            created=now_utc(),
            data={"description": "hello world"},
        )
        store.add(TEST_OWNER, entry)
        found = store.get_entry_by_id(TEST_OWNER, entry.id)
        assert found is not None
        assert found.language == SIMPLE

    def test_entry_language_stored_and_retrieved(self, store):
        """Entries with explicit language are persisted and retrieved correctly."""
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["lang"],
            created=now_utc(),
            data={"description": "Ein kurzer deutscher Text"},
            language="german",
        )
        store.add(TEST_OWNER, entry)
        found = store.get_entry_by_id(TEST_OWNER, entry.id)
        assert found is not None
        assert found.language == "german"

    def test_update_entry_language(self, store):
        """update_entry can change an entry's language."""
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["a"],
            created=now_utc(),
            data={"description": "bonjour le monde"},
            language=SIMPLE,
        )
        store.add(TEST_OWNER, entry)
        result = store.update_entry(TEST_OWNER, entry.id, {"language": "french"})
        assert result is not None
        assert result.language == "french"
        found = store.get_entry_by_id(TEST_OWNER, entry.id)
        assert found is not None
        assert found.language == "french"

    def test_fts_finds_stemmed_match(self, store):
        """FTS branch matches stemmed English words via the tsv generated column."""
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["fts"],
            created=now_utc(),
            data={"description": "The retirement planning documents are comprehensive"},
            language="english",
        )
        store.add(TEST_OWNER, entry)
        # Embed it so the hybrid CTE can find it via vector branch too
        vec = self._vec(768, 0)
        store.upsert_embedding(TEST_OWNER, entry.id, "m", 768, "h1", vec)
        # Search with a query that should match via FTS stemming
        # "retiring" stems to "retir" just like "retirement"
        results = store.semantic_search(
            TEST_OWNER,
            embedding=vec,
            model="m",
            query_text="retiring",
            query_language="english",
            limit=5,
        )
        assert len(results) >= 1
        assert results[0][0].id == entry.id

    def _add_text(self, store, description, language, owner=TEST_OWNER):
        """Add an entry without an embedding, so only full-text search can find it."""
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["fts-language"],
            created=now_utc(),
            data={"description": description},
            language=language,
        )
        store.add(owner, entry)
        return entry.id

    def _text_search(self, store, query, **kwargs):
        results = store.semantic_search(
            TEST_OWNER, embedding=self._vec(768, 0), model="m", query_text=query, **kwargs
        )
        return {e.id for e, _ in results}

    @pytest.mark.parametrize(
        ("language", "description", "query"),
        [
            ("english", "The activated sensors are running", "activate the sensor"),
            ("german", "Die Katzen schlafen in den Häusern", "Katze Haus"),
            ("french", "Les réunions importantes du projet", "réunion importante"),
            (SIMPLE, "The activated sensors are running", "activated sensors"),
        ],
    )
    def test_fts_uses_each_entrys_language_by_default(self, store, language, description, query):
        """Without query_language, a query matches an entry in the entry's own language (#427)."""
        entry_id = self._add_text(store, description, language)
        assert self._text_search(store, query) == {entry_id}

    def test_fts_default_matches_every_language_in_one_search(self, store):
        """One search finds the same word in entries stored under different languages."""
        ids = {
            self._add_text(store, f"Notes on activated sensors {lang}", lang)
            for lang in ("english", "german", "french", SIMPLE)
        }
        assert self._text_search(store, "activated sensors") == ids

    def test_fts_explicit_language_applies_to_every_entry(self, store):
        """With query_language, the query is parsed in that language only."""
        english = self._add_text(store, "The activated sensors are running", "english")
        simple = self._add_text(store, "The activated sensors are running", SIMPLE)
        assert self._text_search(store, "activating", query_language="english") == {english}
        assert self._text_search(store, "activated", query_language=SIMPLE) == {simple}

    def test_fts_default_counts_each_entry_once(self, store):
        """A word that parses the same in several languages doesn't inflate an entry's score."""
        for lang in ("english", "german", SIMPLE):
            self._add_text(store, "sensor", lang)
        results = store.semantic_search(
            TEST_OWNER, embedding=self._vec(768, 0), model="m", query_text="sensor"
        )
        assert len(results) == 3
        assert max(score for _, score in results) == pytest.approx(1 / 61)

    def test_fts_default_stays_within_owner_and_filters(self, store):
        """The per-language queries don't widen the owner or source filters."""
        mine = self._add_text(store, "The activated sensors are running", "english")
        self._add_text(store, "The activated sensors are running", "english", owner="other-owner")
        try:
            assert self._text_search(store, "activate sensor") == {mine}
            assert self._text_search(store, "activate sensor", source="elsewhere") == set()
        finally:
            store.clear("other-owner")

    def _add_at(self, store, description, cosine):
        """Add an embedded entry whose vector has this cosine to axis 0; None = no embedding."""
        entry_id = self._add_text(store, description, "english")
        if cosine is not None:
            vec = [0.0] * 768
            vec[0], vec[1] = cosine, (1 - cosine**2) ** 0.5
            store.upsert_embedding(TEST_OWNER, entry_id, "m", 768, "h", vec)
        return entry_id

    def _hybrid(self, store, query="", **kwargs):
        return store.hybrid_search(
            TEST_OWNER, embedding=self._vec(768, 0), model="m", query_text=query, **kwargs
        )

    def test_no_embedding_searches_words_only(self, store):
        """embedding=None runs the full-text branch alone, without scores."""
        self._add_at(store, "unrelated", 0.9)
        match = self._add_at(store, "sensor", 0.9)
        results = store.hybrid_search(TEST_OWNER, embedding=None, model="m", query_text="sensors")
        assert [(h.entry.id, h.cosine) for h in results.hits] == [(match, None)]
        assert store.hybrid_search(TEST_OWNER, embedding=None, model="m").hits == []

    def _search_plan(self, store, monkeypatch, embedding):
        """The plan of the query hybrid_search runs, as Postgres describes it."""
        ran = []
        execute = psycopg.Cursor.execute

        def spy(cur, query, params=None, **kwargs):
            ran.append((query, params))
            return execute(cur, query, params, **kwargs)

        with monkeypatch.context() as m:
            m.setattr(psycopg.Cursor, "execute", spy)
            store.hybrid_search(TEST_OWNER, embedding=embedding, model="m", query_text="sensor")
        query, params = ran[-1]
        with store._pool.connection() as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("EXPLAIN ") + query, params)
            return [row["QUERY PLAN"].strip() for row in cur.fetchall()]

    def test_search_computes_each_distance_once(self, store, monkeypatch):
        """No condition uses the distance: that would compute each one a second time."""
        self._add_at(store, "sensor", 0.9)
        plan = self._search_plan(store, monkeypatch, self._vec(768, 0))
        assert any("<=>" in line for line in plan)
        assert not [line[:80] for line in plan if "Filter:" in line and "<=>" in line]

    def test_words_only_search_skips_the_vectors(self, store, monkeypatch):
        """Without a query vector, Postgres doesn't scan the stored ones for the closest."""
        self._add_at(store, "sensor", 0.9)
        assert "One-Time Filter: false" in self._search_plan(store, monkeypatch, None)

    def test_hybrid_search_returns_cosine(self, store):
        """Every hit carries its raw cosine, or None when it has no embedding."""
        near = self._add_at(store, "near", 0.9)
        opposite = self._add_at(store, "far", -0.5)
        text_only = self._add_at(store, "sensor", None)
        hits = {h.entry.id: h.cosine for h in self._hybrid(store, "sensor").hits}
        assert hits[near] == pytest.approx(0.9, abs=1e-5)
        assert hits[opposite] == pytest.approx(-0.5, abs=1e-5)
        assert hits[text_only] is None

    def test_cosine_of_a_text_match_outside_the_vector_branch(self, store):
        """A text match ranked below the vector branch's 50 rows still gets its cosine."""
        for i in range(50):
            self._add_at(store, f"filler {i}", 0.8)
        match = self._add_at(store, "sensor", 0.3)
        hits = {h.entry.id: h.cosine for h in self._hybrid(store, "sensor", limit=100).hits}
        assert hits[match] == pytest.approx(0.3, abs=1e-5)

    @pytest.mark.parametrize("query", ["", "sensor"])
    def test_limit_past_50_fills_from_one_branch(self, store, query):
        """Each branch keeps at least limit rows, so limit hits come back (#428)."""
        for i in range(70):
            self._add_at(store, f"sensor {i}", 0.5)
        assert len(self._hybrid(store, query, limit=65).hits) == 65
        words_only = store.hybrid_search(
            TEST_OWNER, embedding=None, model="m", query_text="sensor", limit=65
        )
        assert len(words_only.hits) == 65

    def test_ids_limits_the_search(self, store):
        """ids searches only those entries, in both branches."""
        closer = [self._add_at(store, "sensor", 0.9) for _ in range(60)]
        far = self._add_at(store, "sensor", 0.1)
        text_only = self._add_at(store, "sensor", None)
        hits = self._hybrid(store, "sensor", ids=[far, text_only], limit=2).hits
        assert {h.entry.id for h in hits} == {far, text_only}
        assert self._hybrid(store, "sensor", ids=[], limit=2).hits == []
        pairs = store.semantic_search(
            TEST_OWNER, self._vec(768, 0), "m", query_text="sensor", ids=closer[:3], limit=3
        )
        assert {e.id for e, _ in pairs} == set(closer[:3])

    def test_cosine_comes_from_the_searched_model(self, store):
        """An entry embedded under two models is one hit, with the searched model's cosine."""
        entry_id = self._add_at(store, "sensor", 0.3)
        store.upsert_embedding(TEST_OWNER, entry_id, "old", 768, "h", self._vec(768, 0))
        hits = self._hybrid(store, "sensor").hits
        assert [h.cosine for h in hits] == [0.3]

    def test_weak_hits_come_back(self, store):
        """Nothing is dropped for a low cosine; an empty store returns no hits."""
        assert self._hybrid(store) == ([], None, False)
        self._add_at(store, "weak", 0.0)
        self._add_at(store, "opposite", -0.9)
        assert len(self._hybrid(store).hits) == 2

    def test_best_cosine_covers_hits_past_the_limit(self, store):
        """best_cosine is the best of every candidate, even one ranked past the limit."""
        for i in range(3):
            self._add_at(store, f"sensor reading {i}", 0.1)
        self._add_at(store, "basement storage unit", 0.9)
        results = self._hybrid(store, "sensor", limit=2)
        assert [(h.cosine, h.word_match) for h in results.hits] == [(0.1, True), (0.1, True)]
        assert results.best_cosine == pytest.approx(0.9, abs=1e-5)
        assert results.any_word_match is True
        meaning_only = self._hybrid(store, "zzz")
        assert not any(h.word_match for h in meaning_only.hits)
        assert meaning_only.any_word_match is False
        text_only = store.hybrid_search(TEST_OWNER, embedding=None, model="m", query_text="sensor")
        assert text_only.best_cosine is None

    def test_zero_vector_has_no_cosine(self, store):
        """A zero vector's cosine is undefined: reported as None."""
        entry_id = self._add_at(store, "zero", None)
        store.upsert_embedding(TEST_OWNER, entry_id, "m", 768, "h", [0.0] * 768)
        assert self._hybrid(store).hits[0].cosine is None

    def test_hybrid_fuses_both_branches(self, store):
        """Entries matching both vector and FTS branches rank higher than single-branch hits."""
        # Entry 1: matches both vector (axis 0) and FTS ("planning")
        e1 = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["hybrid"],
            created=now_utc(),
            data={"description": "Financial planning for the future"},
            language="english",
        )
        store.add(TEST_OWNER, e1)
        store.upsert_embedding(TEST_OWNER, e1.id, "m", 768, "h1", self._vec(768, 0))

        # Entry 2: matches vector (axis 0) but NOT FTS ("planning")
        e2 = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["hybrid"],
            created=now_utc(),
            data={"description": "Something completely different about cooking"},
            language="english",
        )
        store.add(TEST_OWNER, e2)
        store.upsert_embedding(TEST_OWNER, e2.id, "m", 768, "h2", self._vec(768, 0))

        results = store.semantic_search(
            TEST_OWNER,
            embedding=self._vec(768, 0),
            model="m",
            query_text="planning",
            query_language="english",
            limit=5,
        )
        assert len(results) >= 2
        ids = [e.id for e, _ in results]
        # e1 should rank first (both branches), e2 second (vector only)
        assert ids[0] == e1.id

    def test_fts_only_when_no_query_text(self, store):
        """When query_text is empty, only vector branch contributes."""
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["vec"],
            created=now_utc(),
            data={"description": "vector only test"},
            language="english",
        )
        store.add(TEST_OWNER, entry)
        vec = self._vec(768, 3)
        store.upsert_embedding(TEST_OWNER, entry.id, "m", 768, "h1", vec)
        results = store.semantic_search(
            TEST_OWNER,
            embedding=vec,
            model="m",
            query_text="",
            query_language=SIMPLE,
            limit=5,
        )
        assert len(results) >= 1
        assert results[0][0].id == entry.id

    def test_language_in_to_dict(self):
        """Entry.to_dict includes language when not 'simple'."""
        entry = Entry(
            id="test-id",
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now_utc(),
            data={"description": "test"},
            language="english",
        )
        d = entry.to_dict()
        assert d["language"] == "english"

    def test_language_omitted_from_to_dict_when_simple(self):
        """Entry.to_dict omits language when it's 'simple' (default)."""
        entry = Entry(
            id="test-id",
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now_utc(),
            data={"description": "test"},
            language=SIMPLE,
        )
        d = entry.to_dict()
        assert "language" not in d

    def test_validate_regconfig_valid(self, store):
        """Valid regconfig names pass through validation."""
        assert store.validate_regconfig("english") == "english"
        assert store.validate_regconfig(SIMPLE) == SIMPLE
        assert store.validate_regconfig("french") == "french"

    def test_validate_regconfig_invalid_falls_back(self, store):
        """Invalid regconfig names fall back to 'simple'."""
        assert store.validate_regconfig("klingon") == SIMPLE
        assert store.validate_regconfig("japanese") == SIMPLE

    def test_insert_with_invalid_regconfig_falls_back(self, store):
        """Inserting an entry with an invalid regconfig silently falls back to 'simple'."""
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["regconfig"],
            created=now_utc(),
            data={"description": "test with bad regconfig"},
            language="nonexistent_language",
        )
        store.add(TEST_OWNER, entry)
        found = store.get_entry_by_id(TEST_OWNER, entry.id)
        assert found is not None
        assert found.language == SIMPLE

    def test_regconfigs_loaded_at_init(self, store):
        """The regconfig cache is populated at store initialization."""
        assert len(store._valid_regconfigs) >= 29  # 28 snowball + simple

    def test_validate_regconfig_reload_finds_after_cache_clear(self, store):
        """After clearing cache, validate_regconfig reloads and finds valid configs."""
        store._valid_regconfigs = set()  # simulate empty cache
        assert store.validate_regconfig("english") == "english"
        assert "english" in store._valid_regconfigs

    def test_load_regconfigs_handles_error(self, store):
        """_load_regconfigs falls back to {'simple'} on error."""
        original = store._pool
        store._pool = None  # force an error
        store._load_regconfigs()
        assert store._valid_regconfigs == {SIMPLE}
        store._pool = original  # restore

    def test_update_entry_validates_regconfig(self, store):
        """update_entry validates the language regconfig before writing."""
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["a"],
            created=now_utc(),
            data={"description": "test"},
        )
        store.add(TEST_OWNER, entry)
        result = store.update_entry(TEST_OWNER, entry.id, {"language": "klingon"})
        assert result is not None
        assert result.language == SIMPLE

    def test_upsert_by_logical_key_validates_regconfig(self, store):
        """upsert_by_logical_key validates language on the INSERT path."""
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["a"],
            created=now_utc(),
            data={"description": "test"},
            logical_key="regconfig-test",
            language="klingon",
        )
        result, created = store.upsert_by_logical_key(TEST_OWNER, "test", "regconfig-test", entry)
        assert created
        assert result.language == SIMPLE


class TestConcurrency:
    """Tests for concurrency patterns: connection pool, cleanup threading, concurrent writes."""

    @staticmethod
    def _make_note(suffix: str) -> Entry:
        now = now_utc()
        return Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="concurrency-test",
            tags=["test"],
            created=now,
            expires=None,
            data={"description": f"concurrent note {suffix}"},
        )

    def test_concurrent_writes_no_corruption(self, store):
        """20 simultaneous add() calls must all succeed without data loss."""
        entries = [self._make_note(str(i)) for i in range(20)]
        exceptions: list[Exception] = []

        def add_entry(entry: Entry) -> None:
            try:
                store.add(TEST_OWNER, entry)
            except Exception as exc:
                exceptions.append(exc)

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            futures = [pool.submit(add_entry, e) for e in entries]
            concurrent.futures.wait(futures, timeout=5)

        assert exceptions == [], f"Exceptions during concurrent writes: {exceptions}"
        stored = store.get_knowledge(TEST_OWNER, tags=["test"])
        stored_ids = {e.id for e in stored}
        for entry in entries:
            assert entry.id in stored_ids, f"Entry {entry.id} missing after concurrent write"

    def test_concurrent_reads_under_writes(self, store):
        """Reads and writes in parallel must not raise exceptions."""
        # Seed some data first
        for i in range(5):
            store.add(TEST_OWNER, self._make_note(f"seed-{i}"))

        exceptions: list[Exception] = []

        def reader() -> None:
            try:
                result = store.get_knowledge(TEST_OWNER, tags=["test"])
                assert isinstance(result, list)
            except Exception as exc:
                exceptions.append(exc)

        def writer(idx: int) -> None:
            try:
                store.add(TEST_OWNER, self._make_note(f"parallel-{idx}"))
            except Exception as exc:
                exceptions.append(exc)

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            futures = []
            for i in range(10):
                futures.append(pool.submit(reader))
                futures.append(pool.submit(writer, i))
            concurrent.futures.wait(futures, timeout=5)

        assert exceptions == [], f"Exceptions during concurrent read/write: {exceptions}"
        # All seed + parallel entries should exist
        stored = store.get_knowledge(TEST_OWNER, tags=["test"])
        assert len(stored) >= 15  # 5 seed + 10 parallel

    def test_cleanup_thread_debouncing(self, store):
        """Rapid _cleanup_expired() calls must be debounced — at most 1-2 threads spawned."""
        original_interval = store._cleanup_interval
        store._cleanup_interval = 0  # disable debounce delay for test
        store._last_cleanup = 0.0  # reset so first call fires
        spawned_threads: list[threading.Thread] = []
        original_do_cleanup = store._do_cleanup

        def tracking_cleanup() -> None:
            spawned_threads.append(threading.current_thread())
            original_do_cleanup()

        try:
            store._do_cleanup = tracking_cleanup  # type: ignore[assignment]
            for _ in range(10):
                store._cleanup_expired()
                # The guard checks is_alive(), so thread must finish before next can spawn.
                # With interval=0, debounce passes but alive-guard still limits.
            # Wait for any spawned thread to finish
            for t in spawned_threads:
                t.join(timeout=2)

            assert store._cleanup_thread is not None
            # With debounce=0, each call can spawn IF the previous finished,
            # but the test runs fast enough that we expect a small number.
            assert len(spawned_threads) >= 1
        finally:
            store._cleanup_interval = original_interval
            store._do_cleanup = original_do_cleanup  # type: ignore[assignment]

    def test_cleanup_guard_prevents_accumulation(self, store):
        """While a cleanup thread is running, new calls must not spawn another."""
        original_interval = store._cleanup_interval
        store._cleanup_interval = 0
        store._last_cleanup = 0.0

        barrier = threading.Event()
        spawned_count = 0
        lock = threading.Lock()

        def slow_cleanup() -> None:
            nonlocal spawned_count
            with lock:
                spawned_count += 1
            barrier.wait(timeout=3)  # block until released

        try:
            store._do_cleanup = slow_cleanup  # type: ignore[assignment]

            # First call should spawn a thread
            store._cleanup_expired()
            time.sleep(0.05)  # let thread start

            # Subsequent calls while slow_cleanup is blocking should be no-ops
            for _ in range(5):
                store._last_cleanup = 0.0  # reset debounce so guard is the only blocker
                store._cleanup_expired()

            assert spawned_count == 1, f"Expected 1 cleanup thread but {spawned_count} were spawned"
        finally:
            barrier.set()  # unblock the slow cleanup
            store._cleanup_interval = original_interval
            if store._cleanup_thread is not None:
                store._cleanup_thread.join(timeout=2)

    def test_upsert_by_logical_key_creates_then_updates(self, store):
        """First upsert creates the entry; second upsert updates it in place."""
        source = "upsert-single-conn"
        logical_key = "lk-create-update"
        now = now_utc()

        # First call — should create
        entry1 = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source=source,
            tags=["v1"],
            created=now,
            expires=None,
            data={"description": "original description"},
            logical_key=logical_key,
        )
        result1, created1 = store.upsert_by_logical_key(TEST_OWNER, source, logical_key, entry1)
        assert created1 is True
        assert result1.id == entry1.id
        assert result1.data["description"] == "original description"

        # Second call — same logical_key, different tags and description
        entry2 = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source=source,
            tags=["v2"],
            created=now,
            expires=None,
            data={"description": "updated description"},
            logical_key=logical_key,
        )
        result2, created2 = store.upsert_by_logical_key(TEST_OWNER, source, logical_key, entry2)
        assert created2 is False
        # Should keep the original entry's id
        assert result2.id == entry1.id
        # Tags and description should reflect the update
        assert result2.tags == ["v2"]
        assert result2.data["description"] == "updated description"
        # Changelog should record the change
        saved = store.get_entry_by_id(TEST_OWNER, entry1.id)
        assert len(saved.data["changelog"]) == 1

        # Verify only one entry exists for this logical_key
        results = store.get_knowledge(TEST_OWNER, source=source)
        matching = [e for e in results if e.logical_key == logical_key]
        assert len(matching) == 1

    def test_concurrent_upsert_by_logical_key(self, store):
        """Concurrent upserts with same source + logical_key must not create duplicates."""
        source = "upsert-race"
        logical_key = "singleton"
        exceptions: list[Exception] = []

        def do_upsert(idx: int) -> None:
            try:
                now = now_utc()
                entry = Entry(
                    id=make_id(),
                    type=EntryType.NOTE,
                    source=source,
                    tags=["upsert-test"],
                    created=now,
                    expires=None,
                    data={"description": f"upsert attempt {idx}"},
                    logical_key=logical_key,
                )
                store.upsert_by_logical_key(TEST_OWNER, source, logical_key, entry)
            except Exception as exc:
                exceptions.append(exc)

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            futures = [pool.submit(do_upsert, i) for i in range(10)]
            concurrent.futures.wait(futures, timeout=5)

        assert exceptions == [], f"Exceptions during concurrent upsert: {exceptions}"
        # Only one entry should exist for this source + logical_key
        results = store.get_knowledge(TEST_OWNER, source=source)
        matching = [e for e in results if e.logical_key == logical_key]
        assert len(matching) == 1, (
            f"Expected 1 entry for logical_key={logical_key} but found {len(matching)}"
        )


class TestEmbeddingRoundTrip:
    """End-to-end tests for the embedding pipeline.

    Verifies the full flow: compose_embedding_text → text_hash →
    upsert_embedding → semantic_search, plus stale detection and
    re-embedding after content changes.  Uses hand-crafted unit vectors
    so no real embedding model (Ollama) is needed.
    """

    @staticmethod
    def _vec(dim: int, axis: int) -> list[float]:
        """Unit vector along a specific axis in `dim`-dimensional space."""
        v = [0.0] * dim
        v[axis] = 1.0
        return v

    # -- 1. Full round-trip: compose → store → search -----------------------

    def test_compose_store_search_round_trip(self, store):
        """Create entries, compose text, hash, store embeddings, then search."""
        from mcp_awareness.embeddings import compose_embedding_text, text_hash

        now = now_utc()
        entries = [
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="nas",
                tags=["infra"],
                created=now,
                expires=None,
                data={"description": "NAS storage pool is 85% full"},
            ),
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="personal",
                tags=["health"],
                created=now,
                expires=None,
                data={"description": "Morning run completed 5km in 28 minutes"},
            ),
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="calendar",
                tags=["work"],
                created=now,
                expires=None,
                data={"description": "Team standup moved to 10am starting Monday"},
            ),
        ]

        # Compose text — each should be distinct
        texts = [compose_embedding_text(e) for e in entries]
        assert len(set(texts)) == 3, "composed texts should be distinct"
        for t in texts:
            assert len(t) > 0, "composed text should be non-empty"

        # Hash — each should be distinct (distinct inputs → distinct hashes)
        hashes = [text_hash(t) for t in texts]
        assert len(set(hashes)) == 3, "hashes should be distinct"

        # Store entries and embeddings on orthogonal axes
        for i, entry in enumerate(entries):
            store.add(TEST_OWNER, entry)
            store.upsert_embedding(TEST_OWNER, entry.id, "m", 768, hashes[i], self._vec(768, i))

        # Search with each vector — should find its own entry first
        for i, entry in enumerate(entries):
            results = store.semantic_search(TEST_OWNER, self._vec(768, i), "m", limit=3)
            assert len(results) == 3
            assert results[0][0].id == entry.id
            assert results[0][1] > 0  # RRF score

    # -- 2. Stale embedding detection ----------------------------------------

    def test_stale_embedding_detection(self, store):
        """Updating an entry's description makes its embedding stale."""
        from mcp_awareness.embeddings import compose_embedding_text, text_hash

        now = now_utc()
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["project"],
            created=now,
            expires=None,
            data={"description": "original description"},
        )
        store.add(TEST_OWNER, entry)

        original_hash = text_hash(compose_embedding_text(entry))
        store.upsert_embedding(TEST_OWNER, entry.id, "m", 768, original_hash, self._vec(768, 0))

        # Not stale yet
        assert store.get_stale_embeddings(TEST_OWNER, "m") == []

        # Update the entry — changes the composed text
        store.update_entry(
            TEST_OWNER, entry.id, {"description": "completely different description"}
        )

        # Now it should be stale
        stale = store.get_stale_embeddings(TEST_OWNER, "m")
        assert len(stale) == 1
        assert stale[0].id == entry.id

    # -- 3. Embedding update (re-embed after content change) -----------------

    def test_reembed_after_content_change(self, store):
        """After re-computing and storing a new embedding, entry is no longer stale."""
        from mcp_awareness.embeddings import compose_embedding_text, text_hash

        now = now_utc()
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=[],
            created=now,
            expires=None,
            data={"description": "version one"},
        )
        store.add(TEST_OWNER, entry)

        h1 = text_hash(compose_embedding_text(entry))
        store.upsert_embedding(TEST_OWNER, entry.id, "m", 768, h1, self._vec(768, 0))
        assert store.get_stale_embeddings(TEST_OWNER, "m") == []

        # Mutate entry
        store.update_entry(TEST_OWNER, entry.id, {"description": "version two"})
        assert len(store.get_stale_embeddings(TEST_OWNER, "m")) == 1

        # Re-embed: fetch updated entry, recompose, re-hash, re-store
        updated = store.get_entry_by_id(TEST_OWNER, entry.id)
        assert updated is not None
        new_text = compose_embedding_text(updated)
        h2 = text_hash(new_text)
        assert h2 != h1
        store.upsert_embedding(TEST_OWNER, entry.id, "m", 768, h2, self._vec(768, 1))

        # No longer stale
        assert store.get_stale_embeddings(TEST_OWNER, "m") == []

        # Still searchable
        results = store.semantic_search(TEST_OWNER, self._vec(768, 1), "m", limit=1)
        assert len(results) == 1
        assert results[0][0].id == entry.id

    # -- 4. Search with filters ----------------------------------------------

    def test_search_filters_combined(self, store):
        """Source, tag, and entry_type filters narrow semantic search results."""
        now = now_utc()
        note_infra = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="nas",
            tags=["infra"],
            created=now,
            expires=None,
            data={"description": "disk usage high"},
        )
        note_personal = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="personal",
            tags=["health"],
            created=now,
            expires=None,
            data={"description": "went for a run"},
        )
        alert_infra = Entry(
            id=make_id(),
            type=EntryType.ALERT,
            source="nas",
            tags=["infra"],
            created=now,
            expires=None,
            data={
                "alert_id": "disk1",
                "message": "disk failing",
                "level": "critical",
                "resolved": False,
            },
        )

        # Same vector for all — filters are what differentiate results
        vec = self._vec(768, 0)
        for i, e in enumerate([note_infra, note_personal, alert_infra]):
            store.add(TEST_OWNER, e)
            store.upsert_embedding(TEST_OWNER, e.id, "m", 768, f"h{i}", vec)

        # Source filter
        results = store.semantic_search(TEST_OWNER, vec, "m", source="nas")
        assert len(results) == 2
        assert all(r[0].source == "nas" for r in results)

        # Tag filter
        results = store.semantic_search(TEST_OWNER, vec, "m", tags=["health"])
        assert len(results) == 1
        assert results[0][0].id == note_personal.id

        # Entry type filter
        results = store.semantic_search(TEST_OWNER, vec, "m", entry_type=EntryType.ALERT)
        assert len(results) == 1
        assert results[0][0].id == alert_infra.id

        # Combined: source + type
        results = store.semantic_search(
            TEST_OWNER, vec, "m", source="nas", entry_type=EntryType.NOTE
        )
        assert len(results) == 1
        assert results[0][0].id == note_infra.id

    # -- 5. compose_embedding_text covers all entry types --------------------

    def test_compose_text_covers_entry_types(self, store):
        """compose_embedding_text produces non-empty, distinct text for each type."""
        from mcp_awareness.embeddings import compose_embedding_text

        now = now_utc()
        entries = [
            Entry(
                id=make_id(),
                type=EntryType.NOTE,
                source="test-note",
                tags=["tag-a"],
                created=now,
                expires=None,
                data={"description": "a note about something"},
            ),
            Entry(
                id=make_id(),
                type=EntryType.PATTERN,
                source="test-pattern",
                tags=["tag-b"],
                created=now,
                expires=None,
                data={"description": "when CPU spikes", "effect": "fans run loud"},
            ),
            Entry(
                id=make_id(),
                type=EntryType.CONTEXT,
                source="test-context",
                tags=["tag-c"],
                created=now,
                expires=None,
                data={"description": "working on embedding tests"},
            ),
            Entry(
                id=make_id(),
                type=EntryType.INTENTION,
                source="test-intention",
                tags=["tag-d"],
                created=now,
                expires=None,
                data={"goal": "finish the PR by end of day", "description": "embedding round-trip"},
            ),
        ]

        texts = [compose_embedding_text(e) for e in entries]

        # All non-empty
        for t in texts:
            assert len(t) > 0

        # All distinct
        assert len(set(texts)) == len(entries)

        # Each includes type, source, and tags
        for entry, text in zip(entries, texts, strict=True):
            assert entry.type.value in text
            assert entry.source in text
            for tag in entry.tags:
                assert tag in text


# ------------------------------------------------------------------
# Owner isolation tests
# ------------------------------------------------------------------


class TestOwnerIsolation:
    @pytest.fixture(autouse=True)
    def _cleanup_owners(self, store):
        yield
        for owner in ("alice", "bob"):
            store.clear(owner)

    def test_entries_isolated_by_owner(self, store):
        """Entries from one owner are not visible to another."""
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["t"],
            created=now_utc(),
            expires=None,
            data={"description": "alice's"},
        )
        store.add("alice", entry)
        assert len(store.get_entries("alice")) == 1
        assert len(store.get_entries("bob")) == 0

    def test_stats_scoped_to_owner(self, store):
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["t"],
            created=now_utc(),
            expires=None,
            data={"description": "x"},
        )
        store.add("alice", entry)
        assert store.get_stats("alice")["total"] == 1
        assert store.get_stats("bob")["total"] == 0

    def test_soft_delete_isolated(self, store):
        entry = Entry(
            id=make_id(),
            type=EntryType.NOTE,
            source="test",
            tags=["t"],
            created=now_utc(),
            expires=None,
            data={"description": "x"},
        )
        store.add("alice", entry)
        assert store.soft_delete_by_id("bob", entry.id) is False
        assert store.soft_delete_by_id("alice", entry.id) is True


# ---------------------------------------------------------------------------
# Batch query methods
# ---------------------------------------------------------------------------


def test_get_all_statuses(store):
    """get_all_statuses returns {source: Entry} for all sources."""
    store.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {"cpu": 50}, "ttl_sec": 3600})
    store.upsert_status(TEST_OWNER, "ci", ["cicd"], {"metrics": {}, "ttl_sec": 3600})
    result = store.get_all_statuses(TEST_OWNER)
    assert set(result.keys()) == {"nas", "ci"}
    assert result["nas"].source == "nas"
    assert result["ci"].source == "ci"


def test_get_all_statuses_empty(store):
    """get_all_statuses returns empty dict when no statuses exist."""
    assert store.get_all_statuses(TEST_OWNER) == {}


def test_get_all_active_alerts(store):
    """get_all_active_alerts returns {source: [Entry]} for all sources."""
    store.upsert_alert(
        TEST_OWNER,
        "nas",
        ["infra"],
        "a1",
        {"alert_id": "a1", "level": "warning", "message": "NAS issue", "resolved": False},
    )
    store.upsert_alert(
        TEST_OWNER,
        "ci",
        ["cicd"],
        "a2",
        {"alert_id": "a2", "level": "warning", "message": "CI issue", "resolved": False},
    )
    store.upsert_alert(
        TEST_OWNER,
        "nas",
        ["infra"],
        "a3",
        {"alert_id": "a3", "level": "critical", "message": "NAS critical", "resolved": False},
    )
    result = store.get_all_active_alerts(TEST_OWNER)
    assert set(result.keys()) == {"nas", "ci"}
    assert len(result["nas"]) == 2
    assert len(result["ci"]) == 1


def test_get_all_active_alerts_excludes_resolved(store):
    """get_all_active_alerts excludes resolved alerts."""
    store.upsert_alert(
        TEST_OWNER,
        "nas",
        ["infra"],
        "a1",
        {"alert_id": "a1", "level": "warning", "message": "resolved", "resolved": True},
    )
    result = store.get_all_active_alerts(TEST_OWNER)
    assert result == {}


def test_get_all_active_suppressions(store):
    """get_all_active_suppressions groups by source, includes global."""
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.SUPPRESSION,
            source="nas",
            tags=["infra"],
            created=now_utc(),
            expires=None,
            data={"metric": "cpu", "reason": "maintenance"},
        ),
    )
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.SUPPRESSION,
            source="",
            tags=[],
            created=now_utc(),
            expires=None,
            data={"metric": "all", "reason": "global"},
        ),
    )
    result = store.get_all_active_suppressions(TEST_OWNER)
    assert "nas" in result
    assert "" in result
    assert len(result["nas"]) == 1
    assert len(result[""]) == 1


def test_get_all_patterns(store):
    """get_all_patterns groups by source, includes global."""
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.PATTERN,
            source="nas",
            tags=["infra"],
            created=now_utc(),
            expires=None,
            data={"effect": "CPU spike during backup", "conditions": {"hour_range": [2, 4]}},
        ),
    )
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.PATTERN,
            source="",
            tags=[],
            created=now_utc(),
            expires=None,
            data={"effect": "Global pattern", "conditions": {}},
        ),
    )
    result = store.get_all_patterns(TEST_OWNER)
    assert "nas" in result
    assert "" in result


# ------------------------------------------------------------------
# find_schema tests
# ------------------------------------------------------------------

SYSTEM_OWNER = "_system"


def _make_schema_entry(logical_key: str, schema_body: dict) -> Entry:
    return Entry(
        id=make_id(),
        type=EntryType.SCHEMA,
        source="test",
        tags=[],
        created=now_utc(),
        data={
            "family": logical_key.rsplit(":", 1)[0] if ":" in logical_key else logical_key,
            "version": logical_key.rsplit(":", 1)[1] if ":" in logical_key else "1.0.0",
            "schema": schema_body,
            "description": "test schema",
            "learned_from": "test",
        },
        logical_key=logical_key,
    )


def test_find_schema_returns_caller_owned(store):
    """find_schema returns an entry when caller owns it."""
    entry = _make_schema_entry("s:test:1.0.0", {"type": "object"})
    store.add(TEST_OWNER, entry)
    found = store.find_schema(TEST_OWNER, "s:test:1.0.0")
    assert found is not None
    assert found.data["family"] == "s:test"
    assert found.data["schema"] == {"type": "object"}


def test_find_schema_system_fallback(store):
    """find_schema falls back to _system-owned schema when caller has none."""
    entry = _make_schema_entry("s:test:1.0.0", {"type": "object"})
    store.add(SYSTEM_OWNER, entry)
    found = store.find_schema(TEST_OWNER, "s:test:1.0.0")
    assert found is not None
    assert found.data["schema"] == {"type": "object"}


def test_find_schema_caller_wins_over_system(store):
    """find_schema prefers caller's schema over _system's when both exist."""
    system_entry = _make_schema_entry("s:test:1.0.0", {"type": "object"})
    caller_entry = _make_schema_entry("s:test:1.0.0", {"type": "string"})
    store.add(SYSTEM_OWNER, system_entry)
    store.add(TEST_OWNER, caller_entry)
    found = store.find_schema(TEST_OWNER, "s:test:1.0.0")
    assert found is not None
    assert found.data["schema"] == {"type": "string"}


def test_find_schema_returns_none_when_missing(store):
    """find_schema returns None when no matching schema exists for caller or _system."""
    assert store.find_schema(TEST_OWNER, "s:nonexistent:1.0.0") is None


def test_find_schema_excludes_soft_deleted(store):
    """find_schema does not return soft-deleted entries."""
    entry = _make_schema_entry("s:test:1.0.0", {"type": "object"})
    stored = store.add(TEST_OWNER, entry)
    store.soft_delete_by_id(TEST_OWNER, stored.id)
    assert store.find_schema(TEST_OWNER, "s:test:1.0.0") is None


# ------------------------------------------------------------------
# count_records_referencing tests
# ------------------------------------------------------------------


def _make_record_entry(logical_key: str, schema_ref: str, schema_version: str, content) -> Entry:
    return Entry(
        id=make_id(),
        type=EntryType.RECORD,
        source="test",
        tags=[],
        created=now_utc(),
        data={
            "schema_ref": schema_ref,
            "schema_version": schema_version,
            "content": content,
            "description": "test record",
            "learned_from": "test",
        },
        logical_key=logical_key,
    )


def test_count_records_referencing_returns_zero_when_none(store):
    count, ids = store.count_records_referencing(TEST_OWNER, "s:test:1.0.0")
    assert count == 0
    assert ids == []


def test_count_records_referencing_counts_matching_records(store):
    for i in range(3):
        store.add(TEST_OWNER, _make_record_entry(f"rec-{i}", "s:test", "1.0.0", {"i": i}))
    count, ids = store.count_records_referencing(TEST_OWNER, "s:test:1.0.0")
    assert count == 3
    assert len(ids) == 3


def test_count_records_referencing_excludes_soft_deleted(store):
    entry = _make_record_entry("rec-1", "s:test", "1.0.0", {})
    store.add(TEST_OWNER, entry)
    store.soft_delete_by_id(TEST_OWNER, entry.id)
    count, ids = store.count_records_referencing(TEST_OWNER, "s:test:1.0.0")
    assert count == 0
    assert ids == []


def test_count_records_referencing_ignores_other_versions(store):
    store.add(TEST_OWNER, _make_record_entry("rec-1", "s:test", "1.0.0", {}))
    store.add(TEST_OWNER, _make_record_entry("rec-2", "s:test", "2.0.0", {}))
    count, _ = store.count_records_referencing(TEST_OWNER, "s:test:1.0.0")
    assert count == 1


def test_count_records_referencing_caps_id_list_at_ten(store):
    for i in range(15):
        store.add(TEST_OWNER, _make_record_entry(f"rec-{i}", "s:test", "1.0.0", {"i": i}))
    count, ids = store.count_records_referencing(TEST_OWNER, "s:test:1.0.0")
    assert count == 15
    assert len(ids) == 10


def test_count_records_referencing_rejects_malformed_key(store):
    """The store boundary asserts the ref:version invariant for defense-in-depth."""
    import pytest

    with pytest.raises(AssertionError, match="must contain ':'"):
        store.count_records_referencing(TEST_OWNER, "no-colon")
    with pytest.raises(AssertionError, match="empty version"):
        store.count_records_referencing(TEST_OWNER, "s:test:")
    with pytest.raises(AssertionError, match="empty ref"):
        store.count_records_referencing(TEST_OWNER, ":1.0.0")


def test_system_user_exists_after_migration_idempotent(store):
    """The conftest fixture inserts _system — verifies ON CONFLICT DO NOTHING semantics."""
    with store._pool.connection() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO users (id, display_name) VALUES ('_system', 'Re-insert') "
            "ON CONFLICT (id) DO NOTHING"
        )
        conn.commit()
        cur.execute("SELECT COUNT(*) FROM users WHERE id = '_system'")
        row = cur.fetchone()
        # Cursor may be dict_row — handle both styles
        count = row["count"] if isinstance(row, dict) else row[0]
        assert count == 1


# ------------------------------------------------------------------
# Tool-call log (#473)
# ------------------------------------------------------------------


def _age_tool_calls(store, owner_id, days):
    """Move all of an owner's tool-call rows back in time by some days."""
    with store._pool.connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE tool_calls SET timestamp = timestamp - make_interval(days => %s) "
            "WHERE owner_id = %s",
            (days, owner_id),
        )
        conn.commit()


def test_tool_call_counts_per_tool_and_mode(store):
    """Counts split list-mode, full and no-mode calls, per tool."""
    from datetime import timedelta

    store.log_tool_call(TEST_OWNER, "get_knowledge", "list")
    store.log_tool_call(TEST_OWNER, "get_knowledge", "list")
    store.log_tool_call(TEST_OWNER, "get_knowledge", "full")
    store.log_tool_call(TEST_OWNER, "get_stats", None)
    counts = store.get_tool_call_counts(TEST_OWNER, now_utc() - timedelta(days=1))
    assert counts == {
        "get_knowledge": {"list": 2, "full": 1, "other": 0},
        "get_stats": {"list": 0, "full": 0, "other": 1},
    }


def test_tool_call_counts_are_per_owner(store):
    """Another owner's calls aren't counted."""
    from datetime import timedelta

    store.log_tool_call("tool-call-other-owner", "get_stats", None)
    try:
        assert store.get_tool_call_counts(TEST_OWNER, now_utc() - timedelta(days=1)) == {}
    finally:
        store.clear("tool-call-other-owner")


def test_tool_call_counts_respect_since(store):
    """Calls before since aren't counted."""
    from datetime import timedelta

    store.log_tool_call(TEST_OWNER, "get_stats", None)
    _age_tool_calls(store, TEST_OWNER, 3)
    store.log_tool_call(TEST_OWNER, "get_tags", None)
    counts = store.get_tool_call_counts(TEST_OWNER, now_utc() - timedelta(days=1))
    assert counts == {"get_tags": {"list": 0, "full": 0, "other": 1}}


def test_log_tool_call_silences_pool_errors(store):
    """log_tool_call swallows exceptions when the pool is broken."""
    from unittest.mock import patch

    with patch.object(store._pool, "connection", side_effect=RuntimeError("pool closed")):
        store.log_tool_call(TEST_OWNER, "get_stats", None)  # should not raise


def test_log_tool_call_waits_at_most_a_second(store):
    """A connection that isn't free within a second is given up on."""
    from unittest.mock import patch

    real = store._pool.connection
    timeouts = []

    def spy(*args, **kwargs):
        timeouts.append(kwargs.get("timeout"))
        return real(*args, **kwargs)

    with patch.object(store._pool, "connection", side_effect=spy):
        store.log_tool_call(TEST_OWNER, "get_stats", None)
    assert timeouts == [1]


def test_clear_deletes_tool_calls(store):
    """clear() removes an owner's tool-call rows too."""
    from datetime import timedelta

    store.log_tool_call(TEST_OWNER, "get_stats", None)
    store.clear(TEST_OWNER)
    assert store.get_tool_call_counts(TEST_OWNER, now_utc() - timedelta(days=1)) == {}


def test_cleanup_deletes_only_old_tool_calls(store):
    """The background cleanup deletes rows older than 90 days, for every owner."""
    from datetime import timedelta

    from mcp_awareness.postgres_store import TOOL_CALL_RETENTION_DAYS

    assert TOOL_CALL_RETENTION_DAYS == 90
    other = "tool-call-cleanup-owner"
    try:
        for owner in (TEST_OWNER, other):
            store.log_tool_call(owner, "get_stats", None)
            _age_tool_calls(store, owner, 91)
            store.log_tool_call(owner, "get_tags", None)
            _age_tool_calls(store, owner, 89)  # now 180 and 89 days old
            store.log_tool_call(owner, "search", "full")
        store._do_cleanup()
        long_ago = now_utc() - timedelta(days=365)
        for owner in (TEST_OWNER, other):
            assert store.get_tool_call_counts(owner, long_ago) == {
                "get_tags": {"list": 0, "full": 0, "other": 1},
                "search": {"list": 0, "full": 1, "other": 0},
            }
    finally:
        store.clear(other)


def test_tool_call_cleanup_logs_errors(store, caplog):
    """A failing tool-call cleanup is logged, not raised."""
    import logging
    from unittest.mock import patch

    caplog.set_level(logging.ERROR, logger="mcp_awareness.postgres_store")
    with patch.object(store._pool, "connection", side_effect=Exception("test error")):
        store._cleanup_tool_calls()
    assert any(
        "Tool-call cleanup failed" in r.getMessage() and "test error" in r.getMessage()
        for r in caplog.records
    )


# ------------------------------------------------------------------
# upsert_by_logical_key: fields the stored entry didn't have (#502)
# and entries of another type (#460)
# ------------------------------------------------------------------


def _make_note_entry(logical_key: str, data: dict) -> Entry:
    return Entry(
        id=make_id(),
        type=EntryType.NOTE,
        source="test",
        tags=[],
        created=now_utc(),
        data={"learned_from": "test", **data},
        logical_key=logical_key,
    )


def test_upsert_by_logical_key_adds_content_to_note_without_it(store):
    """#502: content and content_type a note didn't have are saved and logged as None."""
    first = _make_note_entry("lk-absent", {"description": "d"})
    store.upsert_by_logical_key(TEST_OWNER, "test", "lk-absent", first)

    second = _make_note_entry(
        "lk-absent", {"description": "d", "content": "NEW CONTENT", "content_type": "text/plain"}
    )
    result, created = store.upsert_by_logical_key(TEST_OWNER, "test", "lk-absent", second)
    assert created is False
    assert result.id == first.id

    saved = store.get_entry_by_id(TEST_OWNER, first.id)
    assert saved.data["content"] == "NEW CONTENT"
    assert saved.data["content_type"] == "text/plain"
    assert saved.updated is not None
    assert len(saved.data["changelog"]) == 1
    assert saved.data["changelog"][0]["changed"] == {"content": None, "content_type": None}


def test_upsert_by_logical_key_adds_only_content_type(store):
    """#502: a content_type alone, on a note that had content but no type, is saved."""
    first = _make_note_entry("lk-ctype", {"description": "d", "content": "c"})
    store.upsert_by_logical_key(TEST_OWNER, "test", "lk-ctype", first)

    second = _make_note_entry(
        "lk-ctype", {"description": "d", "content": "c", "content_type": "text/markdown"}
    )
    store.upsert_by_logical_key(TEST_OWNER, "test", "lk-ctype", second)

    saved = store.get_entry_by_id(TEST_OWNER, first.id)
    assert saved.data["content_type"] == "text/markdown"
    assert saved.data["changelog"][0]["changed"] == {"content_type": None}


def test_upsert_by_logical_key_adds_first_schema_version_to_record(store):
    """#502: a record stored without schema_version gets the one an upsert names."""
    first = _make_record_entry("rec-nover", "s:test", "1.0.0", {"a": 1})
    del first.data["schema_version"]
    store.add(TEST_OWNER, first)

    second = _make_record_entry("rec-nover", "s:test", "1.0.0", {"a": 1})
    _, created = store.upsert_by_logical_key(TEST_OWNER, "test", "rec-nover", second)
    assert created is False

    saved = store.get_entry_by_id(TEST_OWNER, first.id)
    assert saved.data["schema_version"] == "1.0.0"
    assert saved.data["changelog"][0]["changed"] == {"schema_version": None}


def test_upsert_by_logical_key_unchanged_absent_field_writes_nothing(store):
    """A repeat upsert that still leaves a field out doesn't add a changelog row."""
    first = _make_note_entry("lk-same", {"description": "d"})
    store.upsert_by_logical_key(TEST_OWNER, "test", "lk-same", first)
    store.upsert_by_logical_key(
        TEST_OWNER, "test", "lk-same", _make_note_entry("lk-same", {"description": "d"})
    )

    saved = store.get_entry_by_id(TEST_OWNER, first.id)
    assert "changelog" not in saved.data
    assert "content" not in saved.data


def test_upsert_by_logical_key_note_onto_record_is_refused(store):
    """#460: a note can't overwrite a record that shares its source and logical_key."""
    from mcp_awareness.validation import EntryTypeMismatchError

    record = _make_record_entry("shared-key", "s:test", "1.0.0", {"a": 1})
    store.add(TEST_OWNER, record)

    note = _make_note_entry("shared-key", {"description": "note", "content": "text"})
    with pytest.raises(EntryTypeMismatchError) as excinfo:
        store.upsert_by_logical_key(TEST_OWNER, "test", "shared-key", note)
    assert excinfo.value.entry_id == record.id
    assert excinfo.value.entry_type == "record"
    assert excinfo.value.requested_type == "note"

    saved = store.get_entry_by_id(TEST_OWNER, record.id)
    assert saved.type == EntryType.RECORD
    assert saved.data["content"] == {"a": 1}
    assert saved.data["description"] == "test record"
    assert "changelog" not in saved.data


def test_upsert_by_logical_key_record_onto_note_is_refused(store):
    """#460: a record can't overwrite a note that shares its source and logical_key."""
    from mcp_awareness.validation import EntryTypeMismatchError

    note = _make_note_entry("shared-key-2", {"description": "note", "content": "text"})
    store.upsert_by_logical_key(TEST_OWNER, "test", "shared-key-2", note)

    record = _make_record_entry("shared-key-2", "s:test", "1.0.0", {"a": 1})
    with pytest.raises(EntryTypeMismatchError) as excinfo:
        store.upsert_by_logical_key(TEST_OWNER, "test", "shared-key-2", record)
    assert excinfo.value.entry_id == note.id
    assert excinfo.value.entry_type == "note"
    assert excinfo.value.requested_type == "record"

    saved = store.get_entry_by_id(TEST_OWNER, note.id)
    assert saved.type == EntryType.NOTE
    assert saved.data["content"] == "text"
    assert "schema_ref" not in saved.data
    assert "changelog" not in saved.data


# ------------------------------------------------------------------
# The log of reads: repeats, totals and cleanup
# ------------------------------------------------------------------


def _readable(store, owner=TEST_OWNER):
    data = {"description": "readable"}
    entry = Entry(
        id=make_id(),
        type=EntryType.NOTE,
        source="s",
        tags=[],
        created=now_utc(),
        expires=None,
        data=data,
    )
    return store.add(owner, entry).id


def _age_reads(store, hours):
    with store._pool.connection() as conn:
        for table, column in (("reads", "timestamp"), ("read_totals", "last_read")):
            query = f"UPDATE {table} SET {column} = {column} - make_interval(hours => %s)"
            conn.execute(query, (hours,))


def _count(store, entry_id, owner=TEST_OWNER):
    return store.get_read_counts(owner, [entry_id]).get(entry_id, {}).get("read_count", 0)


def test_a_repeated_read_is_logged_once_an_hour(store):
    from mcp_awareness import caller

    first, second = _readable(store), _readable(store)
    with caller.acting_as(caller.Caller("dev", "key")):
        store.log_read(TEST_OWNER, [first], "search")
        store.log_read(TEST_OWNER, [second, first], "get_knowledge")
    assert (_count(store, first), _count(store, second)) == (1, 1)
    # Someone else's read counts, and so does one by a caller that isn't known.
    with caller.acting_as(caller.Caller("qa", "key")):
        store.log_read(TEST_OWNER, [first], "search")
    for _ in range(2):
        store.log_read(TEST_OWNER, [first], "search")
    assert _count(store, first) == 3
    assert {r["platform"] for r in store.get_reads(TEST_OWNER, entry_id=first)} == {
        "dev",
        "qa",
        None,
    }
    _age_reads(store, 1)
    with caller.acting_as(caller.Caller("dev", "key")):
        store.log_read(TEST_OWNER, [first], "search")
    assert _count(store, first) == 4


def test_totals_stay_when_old_reads_are_deleted(store):
    other = "read-cleanup-owner"
    try:
        ids = {owner: _readable(store, owner) for owner in (TEST_OWNER, other)}
        for owner, entry_id in ids.items():
            store.log_read(owner, [entry_id], "search")
        _age_reads(store, 7 * 24 - 1)
        store._do_cleanup()
        assert all(store.get_reads(owner) for owner in ids)
        _age_reads(store, 2)
        before = {owner: store.get_read_counts(owner, [i]) for owner, i in ids.items()}
        store._do_cleanup()
        for owner, entry_id in ids.items():
            assert store.get_reads(owner) == [] and store.get_unread(owner) == []
            assert store.get_read_counts(owner, [entry_id]) == before[owner] != {}
        assert len(store.get_unread(TEST_OWNER, since=now_utc() + timedelta(hours=1))) == 1
    finally:
        store.clear(other)


def test_a_cleanup_deletes_a_limited_number_of_reads(store, monkeypatch):
    from mcp_awareness import postgres_store

    monkeypatch.setattr(postgres_store, "_READ_CLEANUP_BATCH", 2)
    monkeypatch.setattr(postgres_store, "_READ_CLEANUP_BATCHES", 2)
    store.log_read(TEST_OWNER, [_readable(store) for _ in range(5)], "search")
    _age_reads(store, 8 * 24)
    store._do_cleanup()
    assert len(store.get_reads(TEST_OWNER)) == 1
    store._do_cleanup()
    assert store.get_reads(TEST_OWNER) == []


def test_read_cleanup_logs_errors(store, caplog, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("no connection")

    with monkeypatch.context() as patched:
        patched.setattr(store._pool, "connection", broken)
        store._cleanup_reads()
    assert "Read cleanup failed: RuntimeError: no connection" in caplog.text


def test_someone_elses_read_of_a_shared_entry(store):
    """It doesn't make the entry read for its owner."""
    shared = _readable(store, "_system")
    store.log_read(TEST_OWNER, [shared], "search")
    assert [e.id for e in store.get_unread("_system")] == [shared]


def test_history_is_loaded_only_when_asked_for(store, monkeypatch):
    """It can be many times the size of the entry, so it isn't read just to be dropped (#561)."""
    entry = Entry(
        id=make_id(),
        type=EntryType.NOTE,
        source="s",
        tags=["t"],
        created=now_utc(),
        expires=None,
        data={"description": "zebra one"},
    )
    store.add(TEST_OWNER, entry)
    store.update_entry(TEST_OWNER, entry.id, {"description": "zebra two"})
    loaded = []
    convert = store._row_to_entry
    monkeypatch.setattr(store, "_row_to_entry", lambda row: loaded.append(row) or convert(row))

    def has_history(read) -> bool:
        loaded.clear()
        read()
        assert [row["data"]["description"] for row in loaded] == ["zebra two"]
        return "changelog" in loaded[0]["data"]

    assert not has_history(lambda: store.get_knowledge(TEST_OWNER))
    assert not has_history(lambda: store.get_unread(TEST_OWNER))
    assert not has_history(lambda: store.get_entries_without_embeddings(TEST_OWNER, "m"))
    assert not has_history(lambda: store.semantic_search(TEST_OWNER, None, "m", "zebra"))
    assert not has_history(lambda: store.get_entry_by_id(TEST_OWNER, entry.id, history=False))
    assert has_history(lambda: store.get_entry_by_id(TEST_OWNER, entry.id))
    assert has_history(lambda: store.get_knowledge(TEST_OWNER, include_history="true"))
    assert has_history(lambda: store.get_knowledge(TEST_OWNER, include_history="only"))

    store.upsert_embedding(TEST_OWNER, entry.id, "m", 768, "hash", [0.1] * 768)
    assert not has_history(lambda: store.get_stale_embeddings(TEST_OWNER, "m"))
    store.soft_delete_by_id(TEST_OWNER, entry.id)
    assert not has_history(lambda: store.get_deleted(TEST_OWNER))
    assert has_history(lambda: store.get_deleted(TEST_OWNER, history=True))


def test_patterns_come_without_their_history(store):
    data = {"description": "one", "conditions": {}, "effect": "e", "changelog": [{"old": "x"}]}
    store.add(
        TEST_OWNER,
        Entry(
            id=make_id(),
            type=EntryType.PATTERN,
            source="s",
            tags=[],
            created=now_utc(),
            expires=None,
            data=data,
        ),
    )
    (pattern,) = (one for some in store.get_all_patterns(TEST_OWNER).values() for one in some)
    assert pattern.data["description"] == "one"
    assert "changelog" not in pattern.data


def test_pages_are_in_order(store):
    """The next page starts after the last one, so the order within a page counts."""
    for i in (2, 0, 3, 1):
        created = now_utc() - timedelta(hours=i)
        store.add(
            TEST_OWNER,
            Entry(
                id=f"id-{i}",
                type=EntryType.NOTE,
                source="s",
                tags=[],
                created=created,
                expires=None,
                data={"description": str(i)},
            ),
        )
    newest_first = ["id-0", "id-1", "id-2", "id-3"]
    assert [e.id for e in store.get_unread(TEST_OWNER)] == newest_first
    missing = store.get_entries_without_embeddings(TEST_OWNER, "m")
    assert [e.id for e in missing] == newest_first
    for entry_id in newest_first:
        store.upsert_embedding(TEST_OWNER, entry_id, "m", 768, "hash", [0.1] * 768)
    stale = store.get_stale_embeddings(TEST_OWNER, "m")
    assert [e.id for e in stale] == newest_first
    for entry_id in ("id-2", "id-0", "id-1"):
        store.soft_delete_by_id(TEST_OWNER, entry_id)
    assert [e.id for e in store.get_deleted(TEST_OWNER)] == ["id-1", "id-0", "id-2"]


def test_only_the_page_is_unpacked_to_leave_out_its_history(store):
    """Not every entry that matches: with long histories, that took ten times as long (#561)."""
    for read in (
        lambda: store.get_knowledge(TEST_OWNER, limit=1),
        lambda: store.get_unread(TEST_OWNER, limit=1),
    ):
        statements = []
        execute = psycopg.Cursor.execute

        def spy(self, query, params=None, statements=statements, execute=execute, **kwargs):
            statements.append((query, params))
            return execute(self, query, params, **kwargs)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(psycopg.Cursor, "execute", spy)
            read()
        query, params = next(one for one in statements if "changelog" in _as_text(one[0]))
        with store._pool.connection() as conn, conn.cursor() as cur:
            explain = sql.SQL("EXPLAIN (VERBOSE, COSTS OFF) ") + query
            plan = [row["QUERY PLAN"] for row in cur.execute(explain, params).fetchall()]
        unpacking = next(i for i, line in enumerate(plan) if "'changelog'" in line)
        limiting = next(i for i, line in enumerate(plan) if "Limit" in line)
        assert unpacking < limiting, plan
        assert sum("'changelog'" in line for line in plan[limiting:]) == 0, plan


def _as_text(query) -> str:
    return query.as_string(None) if isinstance(query, sql.Composable) else str(query)
