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

"""Tests for schema validation, entry creation, TTL expiry, and serialization."""

from datetime import UTC, datetime, timedelta

import pytest

from mcp_awareness.schema import (
    Entry,
    EntryType,
    make_id,
    now_utc,
    parse_iso,
    severity_rank,
    shorten,
)


def test_parse_iso_with_z_suffix():
    dt = parse_iso("2026-03-24T12:00:00Z")
    assert dt.tzinfo is not None
    assert dt.utcoffset().total_seconds() == 0


def test_parse_iso_with_offset():
    dt = parse_iso("2026-03-24T12:00:00-05:00")
    assert dt.tzinfo is not None
    assert dt.utcoffset().total_seconds() == -5 * 3600


def test_parse_iso_naive_gets_utc():
    """Naive datetime (no timezone) should be treated as UTC."""
    dt = parse_iso("2026-03-24T12:00:00")
    assert dt.tzinfo is not None
    assert dt.utcoffset().total_seconds() == 0


def test_parse_iso_invalid_raises():
    import pytest

    with pytest.raises(ValueError):
        parse_iso("not-a-date")


def test_entry_roundtrip():
    now = now_utc()
    entry = Entry(
        id=make_id(),
        type=EntryType.STATUS,
        source="test-source",
        tags=["infra", "test"],
        created=now,
        expires=None,
        data={"metrics": {"cpu": 50}},
    )
    d = entry.to_dict()
    restored = Entry.from_dict(d)
    assert restored.id == entry.id
    assert restored.type == EntryType.STATUS
    assert restored.source == "test-source"
    assert restored.tags == ["infra", "test"]
    assert restored.data == {"metrics": {"cpu": 50}}


def test_entry_type_serialization():
    now = now_utc()
    for et in EntryType:
        entry = Entry(
            id="x",
            type=et,
            source="s",
            tags=[],
            created=now,
            expires=None,
            data={},
        )
        d = entry.to_dict()
        assert d["type"] == et.value
        assert Entry.from_dict(d).type == et


def test_is_expired_none():
    entry = Entry(
        id="x",
        type=EntryType.ALERT,
        source="s",
        tags=[],
        created=now_utc(),
        expires=None,
        data={},
    )
    assert not entry.is_expired()


def test_is_expired_future():
    future = datetime.now(UTC) + timedelta(hours=1)
    entry = Entry(
        id="x",
        type=EntryType.SUPPRESSION,
        source="s",
        tags=[],
        created=now_utc(),
        expires=future,
        data={},
    )
    assert not entry.is_expired()


def test_is_expired_past():
    past = datetime.now(UTC) - timedelta(hours=1)
    entry = Entry(
        id="x",
        type=EntryType.SUPPRESSION,
        source="s",
        tags=[],
        created=now_utc(),
        expires=past,
        data={},
    )
    assert entry.is_expired()


def test_is_stale_within_ttl():
    now = now_utc()
    entry = Entry(
        id="x",
        type=EntryType.STATUS,
        source="s",
        tags=[],
        created=now,
        expires=None,
        data={"ttl_sec": 120},
    )
    assert not entry.is_stale()


def test_is_stale_expired_ttl():
    old = datetime.now(UTC) - timedelta(seconds=300)
    entry = Entry(
        id="x",
        type=EntryType.STATUS,
        source="s",
        tags=[],
        created=old,
        expires=None,
        data={"ttl_sec": 120},
    )
    assert entry.is_stale()


def test_is_stale_non_status():
    old = datetime.now(UTC) - timedelta(seconds=300)
    entry = Entry(
        id="x",
        type=EntryType.ALERT,
        source="s",
        tags=[],
        created=old,
        expires=None,
        data={"ttl_sec": 120},
    )
    assert not entry.is_stale()


def test_is_stale_no_ttl():
    old = datetime.now(UTC) - timedelta(seconds=300)
    entry = Entry(
        id="x",
        type=EntryType.STATUS,
        source="s",
        tags=[],
        created=old,
        expires=None,
        data={},
    )
    assert not entry.is_stale()


def test_age_sec_falls_back_to_created_when_updated_is_none():
    """age_sec uses created as reference when updated is None."""
    created = datetime.now(UTC) - timedelta(seconds=60)
    entry = Entry(
        id="x",
        type=EntryType.STATUS,
        source="s",
        tags=[],
        created=created,
        expires=None,
        data={},
    )
    assert entry.updated is None
    assert abs(entry.age_sec - 60.0) < 2.0


def test_severity_rank():
    assert severity_rank("critical") > severity_rank("warning")
    assert severity_rank("warning") > severity_rank("info")
    assert severity_rank("unknown") == -1


# ------------------------------------------------------------------
# to_list_dict type-aware metadata
# ------------------------------------------------------------------


def test_to_list_dict_alert_uses_message():
    """Alerts use message as description fallback in list mode."""
    now = now_utc()
    entry = Entry(
        id=make_id(),
        type=EntryType.ALERT,
        source="nas",
        tags=["infra"],
        created=now,
        expires=None,
        data={"alert_id": "a1", "level": "warning", "message": "CPU high"},
    )
    d = entry.to_list_dict()
    assert d["description"] == "CPU high"


def test_to_list_dict_intention_includes_goal_state():
    """Intentions include goal and state in list mode."""
    now = now_utc()
    entry = Entry(
        id=make_id(),
        type=EntryType.INTENTION,
        source="personal",
        tags=["errands"],
        created=now,
        expires=None,
        data={"goal": "Pick up milk", "state": "pending"},
    )
    d = entry.to_list_dict()
    assert d["goal"] == "Pick up milk"
    assert d["state"] == "pending"
    assert "data" not in d


@pytest.mark.parametrize(
    ("text", "short", "cut"),
    [
        ("Two\nlines", "Two\nlines", False),
        ("a" * 200, "a" * 200, False),
        ("a" * 100 + "\n" * 90 + "b" * 50, "a" * 100 + " " + "b" * 50, False),
        ("a" * 190 + " " + "b" * 50, "a" * 190 + "…", True),
        ("a" * 199 + " b", "a" * 199 + "…", True),
        ("牛" * 300, "牛" * 199 + "…", True),
        (None, "", False),
        (5, "5", False),
        ("short " + "a" * 300, "short " + "a" * 193 + "…", True),
        ("a" * 150 + " " + "b" * 300, "a" * 150 + "…", True),
        ("a" * 149 + " " + "b" * 300, "a" * 149 + " " + "b" * 49 + "…", True),
    ],
)
def test_shorten(text: object, short: str, cut: bool) -> None:
    assert shorten(text) == (short, cut)
    assert len(short) <= 200


def test_to_list_dict_shortens_a_long_goal() -> None:
    entry = Entry(
        id=make_id(),
        type=EntryType.INTENTION,
        source="s",
        tags=[],
        created=now_utc(),
        expires=None,
        data={"goal": "word " * 100, "state": "fired"},
    )
    assert entry.to_list_dict()["goal_cut"] is True
    assert len(entry.to_list_dict()["goal"]) <= 200
    assert entry.to_dict()["data"]["goal"] == "word " * 100


def test_to_list_dict_preference_includes_key_value_scope():
    """Preferences include key, value and scope in list mode (#456)."""
    entry = Entry(
        id=make_id(),
        type=EntryType.PREFERENCE,
        source="global",
        tags=[],
        created=now_utc(),
        data={"key": "alert_verbosity", "value": "one_sentence", "scope": "global"},
    )
    d = entry.to_list_dict()
    assert d["key"] == "alert_verbosity"
    assert d["value"] == "one_sentence"
    assert d["scope"] == "global"
    assert "data" not in d


def test_to_list_dict_suppression_includes_metric_level_reason():
    """Suppressions say what they suppress in list mode: metric, level, and reason."""
    entry = Entry(
        id=make_id(),
        type=EntryType.SUPPRESSION,
        source="nas",
        tags=[],
        created=now_utc(),
        data={
            "metric": "cpu_pct",
            "suppress_level": "warning",
            "escalation_override": True,
            "reason": "Maintenance window",
        },
    )
    d = entry.to_list_dict()
    assert d["description"] == "Maintenance window"
    assert d["metric"] == "cpu_pct"
    assert d["suppress_level"] == "warning"
    assert d["expires"] is None
    assert "escalation_override" not in d


def test_to_list_dict_whole_source_suppression_omits_metric():
    """A whole-source suppression has no metric key, and shows when it expires."""
    now = now_utc()
    entry = Entry(
        id=make_id(),
        type=EntryType.SUPPRESSION,
        source="nas",
        tags=[],
        created=now,
        expires=now + timedelta(minutes=60),
        data={"metric": None, "suppress_level": "warning", "reason": ""},
    )
    d = entry.to_list_dict()
    assert "metric" not in d
    assert d["expires"] == (now + timedelta(minutes=60)).isoformat()


def test_to_list_dict_record_includes_schema_ref_version():
    """Records name their schema in list mode, but not their content."""
    entry = Entry(
        id=make_id(),
        type=EntryType.RECORD,
        source="edge",
        tags=[],
        created=now_utc(),
        data={
            "schema_ref": "edge-manifest",
            "schema_version": "1.0.0",
            "content": {"big": "payload"},
            "description": "NAS manifest",
        },
        logical_key="nas-manifest",
    )
    d = entry.to_list_dict()
    assert d["schema_ref"] == "edge-manifest"
    assert d["schema_version"] == "1.0.0"
    assert d["description"] == "NAS manifest"
    assert "content" not in d


def test_to_list_dict_note_has_no_type_specific_fields():
    """Types without extra list-mode fields keep the base shape."""
    entry = Entry(
        id=make_id(),
        type=EntryType.NOTE,
        source="personal",
        tags=[],
        created=now_utc(),
        data={"description": "A note", "content": "long body"},
    )
    d = entry.to_list_dict()
    assert set(d) == {"id", "type", "source", "tags", "description", "created", "updated"}


def test_entry_type_schema_value():
    assert EntryType.SCHEMA.value == "schema"
    assert EntryType("schema") is EntryType.SCHEMA


def test_entry_type_record_value():
    assert EntryType.RECORD.value == "record"
    assert EntryType("record") is EntryType.RECORD
