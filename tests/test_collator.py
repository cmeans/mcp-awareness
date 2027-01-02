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

"""Tests for collation logic: suppression evaluation, pattern matching, briefing generation."""

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from mcp_awareness.collator import (
    PATTERN_CONDITIONS,
    compose_mention,
    compose_summary,
    generate_briefing,
    is_suppressed,
    matches_pattern,
)
from mcp_awareness.helpers import to_reply
from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

TEST_OWNER = "test-owner"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_alert(
    source="nas",
    level="warning",
    metric="cpu_pct",
    message="CPU high",
    alert_id="a1",
    alert_type="threshold",
    tags=None,
):
    now = now_utc()
    return Entry(
        id=make_id(),
        type=EntryType.ALERT,
        source=source,
        tags=tags or ["infra"],
        created=now,
        expires=None,
        data={
            "alert_id": alert_id,
            "level": level,
            "alert_type": alert_type,
            "metric": metric,
            "message": message,
            "resolved": False,
        },
    )


def _make_suppression(
    source="nas",
    metric="cpu_pct",
    suppress_level="warning",
    escalation_override=True,
    hours_remaining=1,
    tags=None,
):
    now = datetime.now(UTC)
    expires = now + timedelta(hours=hours_remaining)
    return Entry(
        id=make_id(),
        type=EntryType.SUPPRESSION,
        source=source,
        tags=tags or [],
        created=now,
        expires=expires,
        data={
            "metric": metric,
            "suppress_level": suppress_level,
            "escalation_override": escalation_override,
        },
    )


def _make_pattern(source="nas", effect="suppress cpu_pct", conditions=None, tags=None):
    now = now_utc()
    return Entry(
        id=make_id(),
        type=EntryType.PATTERN,
        source=source,
        tags=tags or [],
        created=now,
        expires=None,
        data={
            "description": "test",
            "conditions": conditions or {},
            "effect": effect,
            "learned_from": "test",
        },
    )


# ---------------------------------------------------------------------------
# is_suppressed
# ---------------------------------------------------------------------------


class TestIsSuppressed:
    def test_no_suppressions(self):
        alert = _make_alert()
        assert not is_suppressed(alert, [])

    def test_matching_suppression(self):
        alert = _make_alert(metric="cpu_pct")
        supp = _make_suppression(metric="cpu_pct")
        assert is_suppressed(alert, [supp])

    def test_non_matching_metric(self):
        alert = _make_alert(metric="cpu_pct")
        supp = _make_suppression(metric="disk_busy_pct")
        assert not is_suppressed(alert, [supp])

    def test_non_matching_source(self):
        alert = _make_alert(source="nas")
        supp = _make_suppression(source="ci", metric="cpu_pct")
        assert not is_suppressed(alert, [supp])

    def test_global_suppression_matches_any_source(self):
        alert = _make_alert(source="nas", metric="cpu_pct")
        supp = _make_suppression(source="", metric="cpu_pct")
        assert is_suppressed(alert, [supp])

    def test_none_metric_matches_any(self):
        alert = _make_alert(metric="cpu_pct")
        supp = _make_suppression(metric=None)
        assert is_suppressed(alert, [supp])

    def test_expired_suppression_ignored(self):
        alert = _make_alert(metric="cpu_pct")
        supp = _make_suppression(metric="cpu_pct", hours_remaining=-1)
        assert not is_suppressed(alert, [supp])

    def test_escalation_override_breaks_through(self):
        """Critical alert breaks through a warning-level suppression."""
        alert = _make_alert(level="critical", metric="cpu_pct")
        supp = _make_suppression(
            metric="cpu_pct",
            suppress_level="warning",
            escalation_override=True,
        )
        assert not is_suppressed(alert, [supp])

    @pytest.mark.parametrize("order", [1, -1])
    def test_every_matching_suppression_counts(self, order):
        """One that covers critical alerts works whichever is checked first (#645)."""
        alert = _make_alert(level="critical", metric="cpu_pct")
        both = [
            _make_suppression(metric="cpu_pct", suppress_level="warning"),
            _make_suppression(metric="cpu_pct", suppress_level="critical"),
        ]
        assert is_suppressed(alert, both[::order])

    def test_escalation_override_same_level_stays_suppressed(self):
        """Warning alert stays suppressed by a warning-level suppression."""
        alert = _make_alert(level="warning", metric="cpu_pct")
        supp = _make_suppression(
            metric="cpu_pct",
            suppress_level="warning",
            escalation_override=True,
        )
        assert is_suppressed(alert, [supp])

    def test_no_escalation_override_critical_stays_suppressed(self):
        """Without escalation override, critical stays suppressed too."""
        alert = _make_alert(level="critical", metric="cpu_pct")
        supp = _make_suppression(
            metric="cpu_pct",
            suppress_level="warning",
            escalation_override=False,
        )
        assert is_suppressed(alert, [supp])

    def test_tag_filtering(self):
        alert = _make_alert(tags=["infra", "nas"])
        supp = _make_suppression(metric=None, tags=["infra"])
        assert is_suppressed(alert, [supp])

    def test_tag_no_overlap(self):
        alert = _make_alert(tags=["infra", "nas"])
        supp = _make_suppression(metric=None, tags=["calendar"])
        assert not is_suppressed(alert, [supp])


# ---------------------------------------------------------------------------
# matches_pattern
# ---------------------------------------------------------------------------


class TestMatchesPattern:
    def test_no_patterns(self):
        alert = _make_alert()
        assert not matches_pattern(alert, [])

    def test_matching_pattern_no_conditions(self):
        alert = _make_alert(metric="cpu_pct")
        pattern = _make_pattern(effect="suppress cpu_pct")
        assert matches_pattern(alert, [pattern])

    def test_non_matching_effect(self):
        alert = _make_alert(metric="cpu_pct")
        pattern = _make_pattern(effect="suppress disk_busy_pct")
        assert not matches_pattern(alert, [pattern])

    def test_day_of_week_condition_matches(self):
        alert = _make_alert(alert_id="qbittorrent_stopped", message="qBittorrent stopped")
        pattern = _make_pattern(
            effect="suppress qbittorrent_stopped",
            conditions={"day_of_week": "friday"},
        )
        # Mock to Friday
        friday = datetime(2026, 3, 20, 12, 0, tzinfo=UTC)  # 2026-03-20 is a Friday
        with patch("mcp_awareness.collator.datetime") as mock_dt:
            mock_dt.now.return_value = friday
            mock_dt.side_effect = lambda *a, **k: datetime(*a, **k)
            assert matches_pattern(alert, [pattern])

    def test_day_of_week_condition_no_match(self):
        alert = _make_alert(alert_id="qbittorrent_stopped", message="qBittorrent stopped")
        pattern = _make_pattern(
            effect="suppress qbittorrent_stopped",
            conditions={"day_of_week": "friday"},
        )
        # Mock to Monday
        monday = datetime(2026, 3, 16, 12, 0, tzinfo=UTC)
        with patch("mcp_awareness.collator.datetime") as mock_dt:
            mock_dt.now.return_value = monday
            mock_dt.side_effect = lambda *a, **k: datetime(*a, **k)
            assert not matches_pattern(alert, [pattern])

    def test_hour_range_condition(self):
        alert = _make_alert(metric="cpu_pct")
        pattern = _make_pattern(
            effect="suppress cpu_pct",
            conditions={"hour_range": [9, 17]},
        )
        noon = datetime(2026, 3, 19, 12, 0, tzinfo=UTC)
        with patch("mcp_awareness.collator.datetime") as mock_dt:
            mock_dt.now.return_value = noon
            mock_dt.side_effect = lambda *a, **k: datetime(*a, **k)
            assert matches_pattern(alert, [pattern])

    def test_hour_range_outside(self):
        alert = _make_alert(metric="cpu_pct")
        pattern = _make_pattern(
            effect="suppress cpu_pct",
            conditions={"hour_range": [9, 17]},
        )
        evening = datetime(2026, 3, 19, 20, 0, tzinfo=UTC)
        with patch("mcp_awareness.collator.datetime") as mock_dt:
            mock_dt.now.return_value = evening
            mock_dt.side_effect = lambda *a, **k: datetime(*a, **k)
            assert not matches_pattern(alert, [pattern])

    def test_hour_range_overnight_inside(self):
        """Hour 23 is inside the overnight range [22, 6]."""
        alert = _make_alert(metric="cpu_pct")
        pattern = _make_pattern(
            effect="suppress cpu_pct",
            conditions={"hour_range": [22, 6]},
        )
        late_night = datetime(2026, 3, 19, 23, 0, tzinfo=UTC)
        with patch("mcp_awareness.collator.datetime") as mock_dt:
            mock_dt.now.return_value = late_night
            mock_dt.side_effect = lambda *a, **k: datetime(*a, **k)
            assert matches_pattern(alert, [pattern])

    def test_hour_range_overnight_outside(self):
        """Hour 12 (noon) is outside the overnight range [22, 6]."""
        alert = _make_alert(metric="cpu_pct")
        pattern = _make_pattern(
            effect="suppress cpu_pct",
            conditions={"hour_range": [22, 6]},
        )
        noon = datetime(2026, 3, 19, 12, 0, tzinfo=UTC)
        with patch("mcp_awareness.collator.datetime") as mock_dt:
            mock_dt.now.return_value = noon
            mock_dt.side_effect = lambda *a, **k: datetime(*a, **k)
            assert not matches_pattern(alert, [pattern])

    def test_effect_matches_message(self):
        alert = _make_alert(message="qBittorrent stopped — should always be running")
        pattern = _make_pattern(effect="suppress qbittorrent stopped")
        assert matches_pattern(alert, [pattern])

    @pytest.mark.parametrize(
        ("effect", "matches"),
        [
            ("high memory during nightly backup", False),  # 1 of 5 words
            ("high memory backup", False),  # 1 of 3
            ("high memory", True),  # 1 of 2, half
            ("CPU", True),  # its only word
            ("high load during nightly backup, cpu", True),  # 2 of 6
            ("Expect (high) CPU, briefly, during scrubs.", True),  # punctuation
            ("cpu-usage above normal limits", True),  # hyphens split words
            ("the for a", False),  # only stop words
            ("threshold crossed nightly, cpu_pct", True),  # alert_type and metric
            ("high\u2013cpu load all night", True),  # en dash
            ("high\u2014cpu load all night", True),  # em dash
            ("", False),
        ],
    )
    def test_effect_word_threshold(self, effect, matches):
        alert = _make_alert(
            alert_id="a1", alert_type="threshold", metric="cpu_pct", message="High CPU usage"
        )
        assert matches_pattern(alert, [_make_pattern(effect=effect)]) is matches

    @pytest.mark.parametrize(
        ("effect", "message"),
        [
            ("expect high CPU for 10 minutes", "Backup failed 10 minutes ago"),
            ("usage expected to rise after the backup", "Disk failed to respond after reboot"),
            ("router drops with loss of signal", "CPU at 95% of limit, with no recovery"),
            ("high memory for 10 minutes", "High CPU"),  # filler still counts as length
            ("dropped 443 of 8080 packets", "8080 requests, 443 slow"),  # numbers
            ("backup 10:00", "Disk failed at 10:00"),
            ("high cpu for 5m after 2am", "Backup failed 5m after 2am"),
            ("if disks do spin but slowly", "If backups do fail but quietly"),
            ("load over eight, under nine, below ten", "Heat over limit, under fan, below roof"),
            ("network latency rises above limit at weekends", "Disk usage above limit"),
            ("noise on the attic sensor", "Fan on the roof failed"),  # stop words
        ],
    )
    def test_filler_words_hide_nothing(self, effect, message):
        alert = _make_alert(alert_id="x1", alert_type="structural", metric="", message=message)
        assert not matches_pattern(alert, [_make_pattern(effect=effect)])

    @pytest.mark.parametrize("conditions", ["CPU above 80%", None, ["cpu_pct"], 3])
    def test_conditions_that_arent_an_object(self, conditions):
        """The demo data used to have such a pattern; it mustn't break the briefing."""
        alert = _make_alert(metric="cpu_pct")
        for effect, matches in (("", False), ("suppress cpu_pct", True)):
            pattern = _make_pattern(effect=effect)
            pattern.data["conditions"] = conditions
            assert matches_pattern(alert, [pattern]) is matches

    @pytest.mark.parametrize("effect", [None, 7, ["suppress cpu_pct"]])
    def test_effect_that_isnt_text(self, effect):
        pattern = _make_pattern()
        pattern.data["effect"] = effect
        matches_pattern(_make_alert(), [pattern])  # doesn't raise

    @pytest.mark.parametrize(
        "hours", ["02:00-04:00", ["0", "24"], [None, 24], [0], [0, 12, 24], [True, 24], [-1, 24]]
    )
    def test_unreadable_hour_range_never_holds(self, hours):
        """It neither breaks the briefing nor hides the alert at every hour."""
        for conditions in ({"alert_id": "a1"}, {}):
            pattern = _make_pattern(conditions={**conditions, "hour_range": hours})
            assert not matches_pattern(_make_alert(), [pattern])

    def test_null_time_conditions_count_as_not_given(self):
        conditions = {"alert_id": "a1", "hour_range": None, "day_of_week": None}
        assert matches_pattern(_make_alert(), [_make_pattern(conditions=conditions)])

    @pytest.mark.parametrize(
        ("hours", "hour", "matches"),
        [
            ([22, 6], 22, True),
            ([22, 6], 5, True),
            ([22, 6], 6, False),
            ([2, 6], 2, True),
            ([2, 6], 6, False),
        ],
    )
    def test_hour_range_ends_before_its_last_hour(self, hours, hour, matches):
        with patch("mcp_awareness.collator.datetime") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 3, 19, hour, 0, tzinfo=UTC)
            pattern = _make_pattern(conditions={"hour_range": hours})
            assert matches_pattern(_make_alert(), [pattern]) is matches

    def test_whole_day_hour_range(self):
        assert matches_pattern(_make_alert(), [_make_pattern(conditions={"hour_range": [0, 24]})])

    def test_shared_words_count_across_fields(self):
        alert = _make_alert(alert_id="scrub", metric="disk_busy", message="Slow")
        pattern = _make_pattern(effect="monthly scrub makes disk_busy climb")
        assert matches_pattern(alert, [pattern])

    @pytest.mark.parametrize(
        ("conditions", "matches"),
        [
            ({"alert_id": "cpu-1"}, True),
            ({"metric": "cpu_pct"}, True),
            (
                {
                    "source": "nas",
                    "alert_type": "threshold",
                    "alert_id": "cpu-1",
                    "metric": "cpu_pct",
                },
                True,
            ),
            ({"source": "router"}, False),
            ({"alert_type": "structural"}, False),
            ({"alert_id": "cpu"}, False),  # no partial match
            ({"metric": "CPU_PCT"}, False),  # nor another case
            ({"alert_id": "cpu-1", "metric": "mem_pct"}, False),  # every one must match
            ({"metric": ["cpu_pct"]}, False),
        ],
    )
    def test_named_fields_match_exactly(self, conditions, matches):
        alert = _make_alert(
            source="nas", alert_id="cpu-1", alert_type="threshold", metric="cpu_pct"
        )
        # Words alone would say the opposite in every case.
        effect = "unrelated words entirely" if matches else "suppress cpu_pct"
        pattern = _make_pattern(effect=effect, conditions=conditions)
        assert matches_pattern(alert, [pattern]) is matches

    @pytest.mark.parametrize(
        "conditions",
        [
            {"source": "nas"},
            {"alert_type": "structural"},
            {"source": "nas", "alert_type": "structural"},
            {"source": "nas", "alert_id": None},
        ],
    )
    def test_broad_fields_need_the_effect_too(self, conditions):
        """Naming only a source or a type doesn't hide everything it covers."""
        raid = _make_alert(
            alert_id="raid", alert_type="structural", metric="", message="RAID array degraded"
        )
        stopped = _make_alert(alert_id="qbittorrent_stopped", alert_type="structural", metric="")
        elsewhere = _make_alert(
            source="ci", alert_id="qbittorrent_stopped", alert_type="threshold", metric=""
        )
        pattern = _make_pattern(effect="qbittorrent_stopped is normal", conditions=conditions)
        assert not matches_pattern(raid, [pattern])
        assert matches_pattern(stopped, [pattern])
        assert not matches_pattern(elsewhere, [pattern])  # the fields still have to match
        assert not matches_pattern(raid, [_make_pattern(effect="", conditions=conditions)])

    def test_named_field_the_alert_lacks(self):
        alert = _make_alert(metric="cpu_pct")
        del alert.data["metric"]
        pattern = _make_pattern(effect="", conditions={"metric": "cpu_pct"})
        assert not matches_pattern(alert, [pattern])

    @pytest.mark.parametrize("blank", [None, ""])
    def test_null_or_blank_field_counts_as_not_named(self, blank):
        alert = _make_alert(metric="cpu_pct")
        conditions = {"metric": blank, "alert_id": blank, "source": blank}
        assert matches_pattern(
            alert, [_make_pattern(effect="suppress cpu_pct", conditions=conditions)]
        )
        assert not matches_pattern(
            alert, [_make_pattern(effect="suppress disk_pct", conditions=conditions)]
        )
        alert.data["metric"] = ""  # a cleared metric isn't what a blank condition names
        assert not matches_pattern(
            alert, [_make_pattern(effect="suppress disk_pct", conditions=conditions)]
        )

    def test_named_fields_and_time_must_both_hold(self):
        alert = _make_alert(metric="cpu_pct")
        pattern = _make_pattern(effect="", conditions={"metric": "cpu_pct", "hour_range": [2, 6]})
        for hour, matches in ((3, True), (12, False)):
            with patch("mcp_awareness.collator.datetime") as mock_dt:
                mock_dt.now.return_value = datetime(2026, 3, 19, hour, 0, tzinfo=UTC)
                assert matches_pattern(alert, [pattern]) is matches


# ---------------------------------------------------------------------------
# compose_summary / compose_mention
# ---------------------------------------------------------------------------


class TestComposeSummary:
    def test_all_clear(self):
        briefing = {
            "attention_needed": False,
            "sources": {"nas": {"status": "ok"}, "ci": {"status": "ok"}},
        }
        summary = compose_summary(briefing)
        assert "All clear" in summary
        assert "2 sources" in summary

    def test_single_source(self):
        briefing = {
            "attention_needed": False,
            "sources": {"nas": {"status": "ok"}},
        }
        assert "1 source." in compose_summary(briefing)

    def test_warning(self):
        briefing = {
            "attention_needed": True,
            "sources": {"nas": {"status": "warning"}},
            "upcoming": [],
        }
        summary = compose_summary(briefing)
        assert "warning" in summary
        assert "nas" in summary

    def test_critical(self):
        briefing = {
            "attention_needed": True,
            "sources": {"nas": {"status": "critical"}},
            "upcoming": [],
        }
        assert "critical" in compose_summary(briefing)

    def test_stale(self):
        briefing = {
            "attention_needed": True,
            "sources": {"nas": {"status": "stale"}},
            "upcoming": [],
        }
        assert "stale" in compose_summary(briefing)


class TestManyAlerts:
    """The briefing had no limit on alerts (#683)."""

    def _alert(self, store: Any, source: str, level: str = "warning", text: str = "Hot") -> None:
        data = {"alert_id": "a", "level": level, "alert_type": "threshold", "message": text}
        store.upsert_alert(TEST_OWNER, source, [], "a", data)

    def test_many_sources(self, store: Any) -> None:
        store.upsert_status(TEST_OWNER, "calm", [], {"metrics": {}, "ttl_sec": 120})
        for n in range(200):
            self._alert(store, f"host-{n}", "critical" if n == 150 else "warning")
        briefing = generate_briefing(store, TEST_OWNER)
        assert len(briefing["sources"]) == 20
        assert next(iter(briefing["sources"])) == "host-150"
        assert briefing["sources_note"].startswith("181 more: 180 warning, 1 ok. ")
        assert briefing["active_alerts"] == 200
        assert briefing["summary"].startswith("1 critical on host-150. 199 warning on host-")
        assert " and 194 more." in briefing["summary"]
        mention = briefing["suggested_mention"]
        assert mention.startswith("CRITICAL: Hot FYI: Hot")
        assert mention.count("Hot") == 5
        assert mention.endswith("(195 more sources with a problem)")
        assert len(json.dumps(briefing)) < 4000

    def test_many_sources_without_problems(self, store: Any) -> None:
        for n in range(25):
            store.upsert_status(TEST_OWNER, f"host-{n}", [], {"metrics": {}, "ttl_sec": 120})
        briefing = generate_briefing(store, TEST_OWNER)
        assert briefing["summary"] == "All clear across 25 sources."
        assert len(briefing["sources"]) == 20
        assert briefing["sources_note"].startswith("5 more: 5 ok. ")

    def test_the_mention_counts_critical_ones_it_leaves_out(self, store: Any) -> None:
        for n in range(7):
            self._alert(store, f"bad-{n}", "critical")
        self._alert(store, "odd")
        mention = generate_briefing(store, TEST_OWNER)["suggested_mention"]
        assert mention.endswith("(3 more sources with a problem, 2 of them critical)")

    def test_newest_first_among_equals(self, store: Any) -> None:
        for source in ("a-old", "z-new"):
            self._alert(store, source)
        for source in ("a-ok", "a-old", "z-new"):
            store.upsert_status(TEST_OWNER, source, [], {"metrics": {}, "ttl_sec": 120})
        assert list(generate_briefing(store, TEST_OWNER)["sources"]) == ["z-new", "a-old", "a-ok"]

    def test_long_names(self, store: Any) -> None:
        self._alert(store, "n" * 2000, text="")
        briefing = generate_briefing(store, TEST_OWNER)
        assert len(briefing["sources"]["n" * 2000]["headline"]) <= 200
        assert len(briefing["summary"]) < 100

    def test_long_message(self, store: Any) -> None:
        self._alert(store, "ups", text="The battery is failing. " * 1000)
        briefing = generate_briefing(store, TEST_OWNER)
        headline = briefing["sources"]["ups"]["headline"]
        assert headline.startswith("The battery is failing.") and headline.endswith("…")
        assert len(headline) <= 200
        assert "sources_note" not in briefing
        assert len(json.dumps(briefing)) < 1500


class TestComposeMention:
    def test_warning_mention(self):
        briefing = {
            "sources": {"nas": {"status": "warning", "headline": "CPU high"}},
            "upcoming": [],
        }
        mention = compose_mention(briefing)
        assert "FYI" in mention
        assert "CPU high" in mention

    def test_critical_mention(self):
        briefing = {
            "sources": {"nas": {"status": "critical", "headline": "CPU very high"}},
            "upcoming": [],
        }
        mention = compose_mention(briefing)
        assert "CRITICAL" in mention

    def test_upcoming_included(self):
        briefing = {
            "sources": {},
            "upcoming": [{"source": "gcal", "summary": "Meeting in 30 min"}],
        }
        mention = compose_mention(briefing)
        assert "Meeting in 30 min" in mention


# ---------------------------------------------------------------------------
# generate_briefing (integration with store)
# ---------------------------------------------------------------------------


class TestGenerateBriefing:
    # store fixture comes from conftest.py (testcontainers Postgres)

    def test_empty_store(self, store):
        briefing = generate_briefing(store, TEST_OWNER)
        assert briefing["attention_needed"] is False
        assert briefing["active_alerts"] == 0
        assert briefing["sources"] == {}

    def test_all_clear(self, store):
        store.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {"cpu": 50}, "ttl_sec": 3600})
        store.upsert_status(TEST_OWNER, "ci", ["cicd"], {"metrics": {}, "ttl_sec": 3600})
        briefing = generate_briefing(store, TEST_OWNER)
        assert briefing["attention_needed"] is False
        assert len(briefing["sources"]) == 2
        assert all(s["status"] == "ok" for s in briefing["sources"].values())
        assert "All clear" in briefing["summary"]

    def test_active_alert_triggers_attention(self, store):
        store.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {}, "ttl_sec": 3600})
        store.upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "cpu-1",
            {
                "alert_id": "cpu-1",
                "level": "warning",
                "alert_type": "threshold",
                "message": "CPU at 96%",
                "resolved": False,
            },
        )
        briefing = generate_briefing(store, TEST_OWNER)
        assert briefing["attention_needed"] is True
        assert briefing["active_alerts"] == 1
        assert briefing["sources"]["nas"]["status"] == "warning"
        assert "CPU at 96%" in briefing["sources"]["nas"]["headline"]
        assert "suggested_mention" in briefing

    def test_critical_alert_status(self, store):
        store.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {}, "ttl_sec": 3600})
        store.upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "cpu-1",
            {
                "alert_id": "cpu-1",
                "level": "critical",
                "alert_type": "threshold",
                "message": "CPU at 99%",
                "resolved": False,
            },
        )
        briefing = generate_briefing(store, TEST_OWNER)
        assert briefing["sources"]["nas"]["status"] == "critical"

    def test_suppressed_alert_filtered(self, store):
        store.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {}, "ttl_sec": 3600})
        store.upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "cpu-1",
            {
                "alert_id": "cpu-1",
                "level": "warning",
                "alert_type": "threshold",
                "metric": "cpu_pct",
                "message": "CPU high",
                "resolved": False,
            },
        )
        now = datetime.now(UTC)
        expires = now + timedelta(hours=1)
        store.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.SUPPRESSION,
                source="nas",
                tags=[],
                created=now,
                expires=expires,
                data={
                    "metric": "cpu_pct",
                    "suppress_level": "warning",
                    "escalation_override": True,
                },
            ),
        )
        briefing = generate_briefing(store, TEST_OWNER)
        assert briefing["attention_needed"] is False
        assert briefing["active_alerts"] == 0
        assert briefing["sources"]["nas"]["status"] == "ok"

    def test_escalated_alert_breaks_through_suppression(self, store):
        store.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {}, "ttl_sec": 3600})
        store.upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "cpu-1",
            {
                "alert_id": "cpu-1",
                "level": "critical",
                "alert_type": "threshold",
                "metric": "cpu_pct",
                "message": "CPU critical",
                "resolved": False,
            },
        )
        now = datetime.now(UTC)
        expires = now + timedelta(hours=1)
        store.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.SUPPRESSION,
                source="nas",
                tags=[],
                created=now,
                expires=expires,
                data={
                    "metric": "cpu_pct",
                    "suppress_level": "warning",
                    "escalation_override": True,
                },
            ),
        )
        briefing = generate_briefing(store, TEST_OWNER)
        assert briefing["attention_needed"] is True
        assert briefing["active_alerts"] == 1

    def test_pattern_filters_alert(self, store):
        store.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {}, "ttl_sec": 3600})
        store.upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "qbt-stopped",
            {
                "alert_id": "qbt-stopped",
                "level": "warning",
                "alert_type": "structural",
                "message": "qBittorrent stopped",
                "resolved": False,
            },
        )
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
                data={
                    "description": "Maintenance on Fridays",
                    "conditions": {},
                    "effect": "suppress qbt-stopped",
                    "learned_from": "test",
                },
            ),
        )
        briefing = generate_briefing(store, TEST_OWNER)
        assert briefing["attention_needed"] is False
        assert briefing["active_alerts"] == 0

    def test_stale_source_detection(self, store):
        old = datetime.now(UTC) - timedelta(seconds=300)
        store.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {}, "ttl_sec": 120})
        with store._pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE entries SET updated = %s, created = %s"
                " WHERE type = 'status' AND source = 'nas'",
                (old, old),
            )
        briefing = generate_briefing(store, TEST_OWNER)
        assert briefing["attention_needed"] is True
        assert briefing["sources"]["nas"]["status"] == "stale"
        assert "not reported" in briefing["sources"]["nas"]["headline"]
        assert briefing["sources"]["nas"]["drill_down"] == "awareness://status/nas"

    def test_resolved_alert_not_counted(self, store):
        store.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {}, "ttl_sec": 3600})
        store.upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "cpu-1",
            {
                "alert_id": "cpu-1",
                "level": "warning",
                "alert_type": "threshold",
                "message": "CPU high",
                "resolved": True,
            },
        )
        briefing = generate_briefing(store, TEST_OWNER)
        assert briefing["attention_needed"] is False
        assert briefing["active_alerts"] == 0

    def test_multiple_sources(self, store):
        store.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {}, "ttl_sec": 3600})
        store.upsert_status(TEST_OWNER, "ci", ["cicd"], {"metrics": {}, "ttl_sec": 3600})
        store.upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "a1",
            {
                "alert_id": "a1",
                "level": "warning",
                "message": "NAS warn",
                "alert_type": "threshold",
                "resolved": False,
            },
        )
        store.upsert_alert(
            TEST_OWNER,
            "ci",
            ["cicd"],
            "a2",
            {
                "alert_id": "a2",
                "level": "critical",
                "message": "CI critical",
                "alert_type": "threshold",
                "resolved": False,
            },
        )
        briefing = generate_briefing(store, TEST_OWNER)
        assert briefing["active_alerts"] == 2
        assert briefing["sources"]["nas"]["status"] == "warning"
        assert briefing["sources"]["ci"]["status"] == "critical"
        assert "suggested_mention" in briefing

    def test_suppression_count(self, store):
        now = datetime.now(UTC)
        expires = now + timedelta(hours=1)
        for i in range(3):
            store.add(
                TEST_OWNER,
                Entry(
                    id=make_id(),
                    type=EntryType.SUPPRESSION,
                    source="nas",
                    tags=[],
                    created=now,
                    expires=expires,
                    data={"metric": f"m{i}", "suppress_level": "warning"},
                ),
            )
        store.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {}, "ttl_sec": 3600})
        briefing = generate_briefing(store, TEST_OWNER)
        assert briefing["active_suppressions"] == 3

    def test_drill_down_reference(self, store):
        store.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {}, "ttl_sec": 3600})
        store.upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "a1",
            {
                "alert_id": "a1",
                "level": "warning",
                "message": "issue",
                "alert_type": "threshold",
                "resolved": False,
            },
        )
        briefing = generate_briefing(store, TEST_OWNER)
        assert briefing["sources"]["nas"]["drill_down"] == "awareness://alerts/nas"

    # ------------------------------------------------------------------
    # Evaluation transparency
    # ------------------------------------------------------------------

    def test_evaluation_present_empty_store(self, store):
        """Evaluation trace is always present, even with no data."""
        briefing = generate_briefing(store, TEST_OWNER)
        ev = briefing["evaluation"]
        assert ev["alerts_checked"] == 0
        assert ev["suppressed"] == 0
        assert ev["pattern_matched"] == 0
        assert ev["stale_sources"] == 0
        assert ev["surfaced"] == 0

    def test_evaluation_counts_alerts(self, store):
        """Evaluation counts all alerts checked and surfaced."""
        store.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {}, "ttl_sec": 3600})
        store.upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "a1",
            {"alert_id": "a1", "level": "warning", "message": "test", "resolved": False},
        )
        store.upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "a2",
            {"alert_id": "a2", "level": "critical", "message": "test2", "resolved": False},
        )
        briefing = generate_briefing(store, TEST_OWNER)
        ev = briefing["evaluation"]
        assert ev["alerts_checked"] == 2
        assert ev["surfaced"] == 2
        assert ev["suppressed"] == 0
        assert ev["pattern_matched"] == 0

    def test_evaluation_counts_suppressed(self, store):
        """Evaluation tracks how many alerts were suppressed."""
        from datetime import timedelta

        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        store.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {}, "ttl_sec": 3600})
        store.upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "a1",
            {"alert_id": "a1", "level": "warning", "message": "CPU high", "resolved": False},
        )
        # Add a suppression that matches
        now = now_utc()
        store.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.SUPPRESSION,
                source="nas",
                tags=["infra"],
                created=now,
                expires=now + timedelta(hours=1),
                data={"suppress_level": "warning", "escalation_override": True, "reason": "test"},
            ),
        )
        briefing = generate_briefing(store, TEST_OWNER)
        ev = briefing["evaluation"]
        assert ev["alerts_checked"] == 1
        assert ev["suppressed"] == 1
        assert ev["surfaced"] == 0

    def test_evaluation_counts_pattern_matched(self, store):
        """Evaluation tracks alerts dismissed by pattern matching."""
        from mcp_awareness.schema import Entry, EntryType, make_id, now_utc

        store.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {}, "ttl_sec": 3600})
        store.upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "cpu-spike",
            {
                "alert_id": "cpu-spike",
                "level": "warning",
                "alert_type": "threshold",
                "metric": "cpu_pct",
                "message": "CPU spike detected",
                "resolved": False,
            },
        )
        # Add a pattern that matches this alert
        now = now_utc()
        store.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.PATTERN,
                source="nas",
                tags=["infra"],
                created=now,
                expires=None,
                data={
                    "description": "Backup causes CPU spikes",
                    "conditions": {},
                    "effect": "CPU spike during backup",
                    "learned_from": "test",
                },
            ),
        )
        briefing = generate_briefing(store, TEST_OWNER)
        ev = briefing["evaluation"]
        assert ev["alerts_checked"] == 1
        assert ev["pattern_matched"] == 1
        assert ev["surfaced"] == 0

    def test_demo_data_gives_a_briefing(self, store):
        """The data seeded into an empty database works, and its pattern can match."""
        seed = (Path(__file__).parent.parent / "seed-demo.sql").read_text()
        with store._pool.connection() as conn:
            conn.execute("SELECT set_config('app.current_user', %s, true)", (TEST_OWNER,))
            conn.execute(seed)
        assert generate_briefing(store, TEST_OWNER)["evaluation"]["alerts_checked"] == 1
        pattern = store.get_patterns(TEST_OWNER, "mcp-awareness")[0]
        assert set(pattern.data["conditions"]) <= set(PATTERN_CONDITIONS)
        assert pattern.data["effect"]

    @pytest.mark.parametrize(
        ("level", "summary", "label"),
        [
            ("critical", "1 critical on nas. nas stale.", "CRITICAL: "),
            ("warning", "1 warning on nas. nas stale.", "FYI: "),
        ],
    )
    def test_alerts_show_if_the_status_is_out_of_date(self, store, level, summary, label):
        """Not only that the source hasn't reported: that hid a critical alert (#678)."""
        store.upsert_status(TEST_OWNER, "nas", [], {"metrics": {}, "ttl_sec": 120})
        for alert_id, metric in (("a1", "cpu_pct"), ("a2", "disk_pct")):
            message = f"{alert_id} is failing"
            alert = _make_alert(alert_id=alert_id, level=level, metric=metric, message=message)
            store.upsert_alert(TEST_OWNER, "nas", [], alert_id, alert.data)
        store.add(TEST_OWNER, _make_suppression(metric="disk_pct", suppress_level="critical"))
        old = datetime.now(UTC) - timedelta(seconds=300)
        with store._pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE entries SET updated = %s, created = %s WHERE type = 'status'", (old, old)
            )
        briefing = generate_briefing(store, TEST_OWNER)
        nas = briefing["sources"]["nas"]
        assert (nas["status"], nas["stale"]) == (level, True)
        assert nas["headline"].startswith("a1 is failing (nas has not reported in 30")
        assert nas["drill_down"] == "awareness://alerts/nas"
        assert briefing["summary"] == summary
        assert briefing["suggested_mention"].startswith(f"{label}a1 is failing (nas has not")
        counts = briefing["evaluation"]
        assert (counts["alerts_checked"], counts["suppressed"]) == (2, 1)
        assert (counts["surfaced"], counts["stale_sources"]) == (1, 1)

    def test_alerts_show_if_the_source_never_sent_a_status(self, store):
        """The briefing said "All clear" with a critical alert open (#678)."""
        alert = _make_alert(source="ups", alert_id="c", level="critical", message="UPS is failing")
        store.upsert_alert(TEST_OWNER, "ups", [], "c", alert.data)
        briefing = generate_briefing(store, TEST_OWNER)
        assert briefing["attention_needed"] is True
        assert briefing["active_alerts"] == 1
        assert briefing["summary"] == "1 critical on ups."
        assert briefing["suggested_mention"] == "CRITICAL: UPS is failing"
        assert briefing["sources"]["ups"] == {
            "status": "critical",
            "last_report": None,
            "headline": "UPS is failing",
            "drill_down": "awareness://alerts/ups",
        }

        store.upsert_alert(TEST_OWNER, "ups", [], "c", alert.data | {"resolved": True})
        briefing = generate_briefing(store, TEST_OWNER)
        assert (briefing["attention_needed"], briefing["sources"]) == (False, {})

    def test_no_alert_is_left_out_without_a_word(self, store):
        """It names one for each source: the worst. It says if there are more."""

        def alert(source: str, alert_id: str, level: str, message: str) -> None:
            data = _make_alert(alert_id=alert_id, level=level, message=message).data
            store.upsert_alert(TEST_OWNER, source, [], alert_id, data)

        store.upsert_status(TEST_OWNER, "nas", [], {"metrics": {}, "ttl_sec": 3600})
        alert("nas", "disk", "warning", "Disk is filling up")
        alert("home/attic", "smoke", "critical", "Smoke in the attic")
        alert("home/attic", "battery", "warning", "Battery is low")
        alert("home/attic", "window", "warning", "Window is open")
        briefing = generate_briefing(store, TEST_OWNER)
        assert briefing["suggested_mention"] == (
            "CRITICAL: Smoke in the attic (+2 more) FYI: Disk is filling up"
        )
        assert briefing["sources"]["home/attic"]["drill_down"] == "awareness://alerts/home%2Fattic"

    def test_the_servers_notes_for_its_operator_are_left_out(self, store):
        """One note in a language without full search isn't a problem for the user."""
        note = _make_alert(source="mcp-awareness", alert_id="unsupported-language-cy", level="info")
        store.upsert_alert(TEST_OWNER, "mcp-awareness", [], note.data["alert_id"], note.data)
        briefing = generate_briefing(store, TEST_OWNER)
        assert (briefing["attention_needed"], briefing["sources"]) == (False, {})
        assert briefing["summary"].startswith("All clear")
        assert briefing["evaluation"]["alerts_checked"] == 0

        alert = _make_alert(alert_id="c", level="critical", message="Fan stopped")
        store.upsert_alert(TEST_OWNER, "mcp-awareness", [], "c", alert.data)
        briefing = generate_briefing(store, TEST_OWNER)
        assert briefing["suggested_mention"] == "CRITICAL: Fan stopped"
        assert briefing["active_alerts"] == 1

    def test_the_link_to_a_silent_source_works_for_any_name(self, store):
        store.upsert_status(TEST_OWNER, "home/attic", [], {"metrics": {}, "ttl_sec": -1})
        attic = generate_briefing(store, TEST_OWNER)["sources"]["home/attic"]
        assert attic["drill_down"] == "awareness://status/home%2Fattic"

    @pytest.mark.parametrize("message", ["", " ", None])
    @pytest.mark.parametrize("ttl_sec", [3600, -1])
    def test_an_alert_without_a_message_is_named(self, store, message, ttl_sec):
        store.upsert_status(TEST_OWNER, "ups", [], {"metrics": {}, "ttl_sec": ttl_sec})
        alert = _make_alert(alert_id="power", level="critical", message=message)
        store.upsert_alert(TEST_OWNER, "ups", [], "power", alert.data)
        assert generate_briefing(store, TEST_OWNER)["suggested_mention"].startswith(
            "CRITICAL: ups has an alert without a message: power"
        )

    def test_a_source_with_only_expected_alerts_and_no_status_is_not_ok(self, store):
        """It's left out, since nothing says how it is."""
        alert = _make_alert(source="ups", alert_id="c", message="UPS test")
        store.upsert_alert(TEST_OWNER, "ups", [], "c", alert.data)
        store.add(
            TEST_OWNER, _make_pattern(source="ups", effect="UPS test", conditions={"alert_id": "c"})
        )
        briefing = generate_briefing(store, TEST_OWNER)
        assert (briefing["attention_needed"], briefing["sources"]) == (False, {})
        assert briefing["evaluation"]["pattern_matched"] == 1

    def test_evaluation_counts_stale(self, store):
        """Evaluation tracks stale sources."""
        from datetime import datetime, timedelta

        store.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {}, "ttl_sec": 120})
        # Backdate to make it stale
        old = datetime.now(UTC) - timedelta(seconds=300)
        with store._pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE entries SET updated = %s, created = %s"
                " WHERE type = 'status' AND source = 'nas'",
                (old, old),
            )
        briefing = generate_briefing(store, TEST_OWNER)
        ev = briefing["evaluation"]
        assert ev["stale_sources"] == 1

    # ------------------------------------------------------------------
    # Intention evaluation in briefing
    # ------------------------------------------------------------------

    def test_briefing_fires_time_based_intention(self, store):
        """Briefing surfaces intentions whose deliver_at has passed."""
        from datetime import timedelta

        past = now_utc() - timedelta(hours=1)
        store.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.INTENTION,
                source="personal",
                tags=["errands"],
                created=now_utc(),
                expires=None,
                data={
                    "goal": "Pick up milk",
                    "state": "pending",
                    "deliver_at": past.isoformat(),
                },
            ),
        )
        briefing = generate_briefing(store, TEST_OWNER)
        assert briefing["attention_needed"] is True
        assert len(briefing.get("fired_intentions", [])) == 1
        assert briefing["fired_intentions"][0]["goal"] == "Pick up milk"
        assert briefing["evaluation"]["intentions_fired"] == 1
        # Fired intentions excluded from pending count
        assert briefing["evaluation"]["intentions_pending"] == 0
        assert "intention" in briefing["summary"].lower()

    def test_fired_intention_transitions_to_fired_state(self, store):
        """After generate_briefing, fired intentions transition from pending to fired."""
        from datetime import timedelta

        past = now_utc() - timedelta(hours=1)
        intention_id = make_id()
        store.add(
            TEST_OWNER,
            Entry(
                id=intention_id,
                type=EntryType.INTENTION,
                source="personal",
                tags=["errands"],
                created=now_utc(),
                expires=None,
                data={
                    "goal": "Pick up milk",
                    "state": "pending",
                    "deliver_at": past.isoformat(),
                },
            ),
        )
        # Before briefing: intention is pending
        pending = store.get_intentions(TEST_OWNER, state="pending")
        assert any(i.id == intention_id for i in pending)

        generate_briefing(store, TEST_OWNER)

        # After briefing: intention is no longer pending — it transitioned to fired
        pending_after = store.get_intentions(TEST_OWNER, state="pending")
        assert not any(i.id == intention_id for i in pending_after)
        fired_after = store.get_intentions(TEST_OWNER, state="fired")
        assert any(i.id == intention_id for i in fired_after)

    def test_fired_intention_persists_until_actioned(self, store):
        """Fired intentions keep surfacing in briefings until moved off 'fired' state.

        Handoff convention: agents transition 'pending' -> 'fired' manually to surface
        work in the next session's briefing. The briefing must show these until the
        receiving agent transitions them to 'active' / 'completed' / 'cancelled' / 'snoozed'.
        """
        from datetime import timedelta

        past = now_utc() - timedelta(hours=1)
        intention_id = make_id()
        store.add(
            TEST_OWNER,
            Entry(
                id=intention_id,
                type=EntryType.INTENTION,
                source="personal",
                tags=["errands"],
                created=now_utc(),
                expires=None,
                data={
                    "goal": "Pick up milk",
                    "state": "pending",
                    "deliver_at": past.isoformat(),
                },
            ),
        )
        # First briefing fires the intention
        briefing1 = generate_briefing(store, TEST_OWNER)
        assert len(briefing1.get("fired_intentions", [])) == 1

        # Second briefing still surfaces it — it hasn't been actioned yet
        briefing2 = generate_briefing(store, TEST_OWNER)
        assert len(briefing2.get("fired_intentions", [])) == 1
        assert briefing2["fired_intentions"][0]["id"] == intention_id
        assert briefing2["evaluation"]["intentions_fired"] == 1

        # Agent transitions fired -> active. Next briefing stops surfacing it.
        store.update_intention_state(TEST_OWNER, intention_id, "active")
        briefing3 = generate_briefing(store, TEST_OWNER)
        assert briefing3.get("fired_intentions") is None
        assert briefing3["evaluation"]["intentions_fired"] == 0

    def test_briefing_surfaces_manually_fired_intention(self, store):
        """Handoff pattern: an agent transitions pending -> fired directly
        (no deliver_at). The next briefing must surface it."""
        intention_id = make_id()
        store.add(
            TEST_OWNER,
            Entry(
                id=intention_id,
                type=EntryType.INTENTION,
                source="mcp-awareness-project",
                tags=["handoff", "wip"],
                created=now_utc(),
                expires=None,
                data={
                    "goal": "Resume PR #387 after reboot",
                    "state": "pending",
                    "deliver_at": None,
                    "urgency": "high",
                },
            ),
        )
        # Agent fires it manually (no deliver_at, no auto-fire path)
        store.update_intention_state(TEST_OWNER, intention_id, "fired", reason="Compaction handoff")

        briefing = generate_briefing(store, TEST_OWNER)
        assert briefing["attention_needed"] is True
        fired = briefing.get("fired_intentions", [])
        assert len(fired) == 1
        assert fired[0]["id"] == intention_id
        assert fired[0]["goal"] == "Resume PR #387 after reboot"
        assert briefing["evaluation"]["intentions_fired"] == 1

    def test_briefing_caps_fired_intention_list(self, store):
        """When many intentions are fired, briefing lists at most 5 but counts all."""
        ids = []
        for i in range(15):
            eid = make_id()
            ids.append(eid)
            store.add(
                TEST_OWNER,
                Entry(
                    id=eid,
                    type=EntryType.INTENTION,
                    source="personal",
                    tags=["handoff"],
                    created=now_utc(),
                    expires=None,
                    data={
                        "goal": f"Task {i}",
                        "state": "pending",
                        "deliver_at": None,
                        "urgency": "high" if i < 3 else "normal",
                    },
                ),
            )
            store.update_intention_state(TEST_OWNER, eid, "fired")

        briefing = generate_briefing(store, TEST_OWNER)
        fired = briefing.get("fired_intentions", [])
        assert len(fired) == 5
        assert briefing["evaluation"]["intentions_fired"] == 15
        # Strict slot check: high-urgency entries occupy the first three slots.
        # A count-only assertion would also pass if the sort key flipped
        # direction (high-urgency entries at the end instead of slots 0-2).
        assert [f["urgency"] for f in fired[:3]] == ["high", "high", "high"]
        assert all(f["urgency"] == "normal" for f in fired[3:])

    def test_briefing_summary_reports_total_fired_count_not_capped(self, store):
        """compose_summary must report the full fired count, not the capped
        displayed list length. Regression guard: prior implementation used
        len(fired_intentions) which is capped, silently under-reporting
        backlogs of more fired handoffs."""
        for i in range(15):
            eid = make_id()
            store.add(
                TEST_OWNER,
                Entry(
                    id=eid,
                    type=EntryType.INTENTION,
                    source="personal",
                    tags=["handoff"],
                    created=now_utc(),
                    expires=None,
                    data={
                        "goal": f"Task {i}",
                        "state": "pending",
                        "deliver_at": None,
                    },
                ),
            )
            store.update_intention_state(TEST_OWNER, eid, "fired")

        briefing = generate_briefing(store, TEST_OWNER)
        assert briefing["evaluation"]["intentions_fired"] == 15
        assert len(briefing["fired_intentions"]) == 5
        assert "15 intentions ready" in briefing["summary"]
        assert " 5 intentions ready" not in briefing["summary"]

    def test_briefing_shortens_long_goals(self, store):
        """The list and the mention stay short, and say how to get the rest."""
        for i in range(12):
            entry = Entry(
                id=make_id(),
                type=EntryType.INTENTION,
                source="personal",
                tags=["handoff"],
                created=now_utc(),
                expires=None,
                data={
                    "goal": "Buy milk"
                    if i == 0
                    else f"Handoff {i}.\n\n" + "All the details. " * 200,
                    "state": "fired",
                    "urgency": {0: "high", 1: "high"}.get(i, "normal"),
                },
            )
            store.add(TEST_OWNER, entry)

        briefing = generate_briefing(store, TEST_OWNER)
        fired = briefing["fired_intentions"]
        by_goal = {one["goal"][:10]: one for one in fired}
        assert "goal_cut" not in by_goal["Buy milk"]
        long = by_goal["Handoff 1."]
        assert long["goal_cut"] is True
        assert long["goal"].startswith("Handoff 1. All the details. All")
        assert all(len(one["goal"]) <= 100 for one in fired)
        assert "get_intentions(entry_id=" in briefing["fired_intentions_note"]
        assert "Use state='fired' and its source." in briefing["fired_intentions_note"]
        assert "7 more: get_intentions(" in briefing["fired_intentions_note"]
        mention = briefing["suggested_mention"]
        assert mention == f"INTENTION: {fired[0]['goal']} (11 more intentions ready)"

    def test_briefing_with_many_long_handoffs_stays_short(self, store):
        """Every session reads it, so what's added to it costs everyone (#677)."""
        for i in range(10):
            data = {
                "goal": f"SHUTDOWN handoff {i}, dev-mcp-awareness. " + "All the details. " * 200,
                "state": "fired",
                "urgency": "normal",
            }
            entry = Entry(
                id=make_id(),
                type=EntryType.INTENTION,
                source="mcp-awareness-project",
                tags=["handoff", "wip", "self-handoff", "mcp-awareness", "dev", "shutdown"],
                created=now_utc(),
                expires=None,
                data=data,
            )
            store.add(TEST_OWNER, entry)
        briefing = generate_briefing(store, TEST_OWNER)
        for one in briefing["fired_intentions"]:
            assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\dZ", one["updated"])
        # About 650 tokens: IDs and times take more of them than words do
        assert len(to_reply(briefing)) <= 2050

    def test_briefing_always_tells_the_servers_own_notices(self, store):
        """They're first, whole, and in the mention, however many others are more urgent."""
        notice = "Tell the user: a key was made. " + "a-long-name " * 30 + "If not, act at once."
        for i in range(14):
            store.add(
                TEST_OWNER,
                Entry(
                    id=make_id(),
                    type=EntryType.INTENTION,
                    source="awareness-server" if i < 2 else "project",
                    tags=[],
                    created=now_utc(),
                    expires=None,
                    data={
                        "goal": f"{notice} {i}" if i < 2 else f"Handoff {i}",
                        "state": "fired",
                        "urgency": "high",
                    },
                ),
            )
        briefing = generate_briefing(store, TEST_OWNER)
        first = [one["goal"] for one in briefing["fired_intentions"][:2]]
        assert sorted(first) == [f"{notice} 0", f"{notice} 1"]
        mention = briefing["suggested_mention"]
        assert all(goal in mention for goal in first)
        assert mention.count("Handoff") == 1
        assert mention.endswith("(11 more intentions ready)")

    def test_the_servers_notices_leave_room_for_others(self, store):
        """Nobody has to close the notices, so they pile up. Reminders still show."""

        def add(source: str, goal: str, urgency: str) -> None:
            data = {"goal": goal, "state": "fired", "urgency": urgency}
            store.add(
                TEST_OWNER,
                Entry(
                    id=make_id(),
                    type=EntryType.INTENTION,
                    source=source,
                    tags=[],
                    created=now_utc(),
                    expires=None,
                    data=data,
                ),
            )

        for i in range(12):
            add("awareness-server", f"Notice {i}", "high")
        add("personal", "Take the medicine", "high")
        briefing = generate_briefing(store, TEST_OWNER)
        goals = [one["goal"] for one in briefing["fired_intentions"]]
        assert len(goals) == 5
        assert goals[-1] == "Take the medicine"
        assert "Take the medicine" in briefing["suggested_mention"]
        assert (
            "8 more, 8 of them from the server itself: get_intentions("
            in briefing["fired_intentions_note"]
        )

        for i in range(8):
            add("personal", f"Later {i}", "low")
        briefing = generate_briefing(store, TEST_OWNER)
        goals = [one["goal"] for one in briefing["fired_intentions"]]
        assert [goal.startswith("Notice") for goal in goals] == [True] * 2 + [False] * 3
        assert goals[2] == "Take the medicine"
        assert "16 more, 10 of them from the server itself: " in briefing["fired_intentions_note"]
        assert briefing["suggested_mention"].endswith(
            "(18 more intentions ready, 10 of them from the server itself)"
        )

    @pytest.mark.parametrize(
        ("notices", "reminders", "expected"),
        [
            (0, 0, ["Handoff 7", "Handoff 6", "Handoff 5", "Handoff 4", "Handoff 3"]),
            (0, 1, ["Handoff 7", "Handoff 6", "Handoff 5", "Handoff 4", "Reminder 0"]),
            (0, 3, ["Handoff 7", "Handoff 6", "Handoff 5", "Reminder 2", "Reminder 1"]),
            (3, 3, ["Notice 2", "Notice 1", "Handoff 7", "Reminder 2", "Reminder 1"]),
        ],
    )
    def test_handoffs_leave_room_for_the_users_reminders(self, store, notices, reminders, expected):
        """An older reminder for the user fell out of the list with many handoffs (#684)."""
        for kind, count, source, tags in (
            ("Reminder", reminders, "personal", ["health"]),
            ("Handoff", 8, "project", ["handoff", "dev"]),
            ("Notice", notices, "awareness-server", []),
        ):
            for i in range(count):
                entry = Entry(
                    id=make_id(),
                    type=EntryType.INTENTION,
                    source=source,
                    tags=tags,
                    created=now_utc(),
                    expires=None,
                    data={"goal": f"{kind} {i}", "state": "fired", "urgency": "normal"},
                )
                store.add(TEST_OWNER, entry)
        briefing = generate_briefing(store, TEST_OWNER)
        assert [one["goal"] for one in briefing["fired_intentions"]] == expected
        left = 8 + reminders + notices - 5
        assert f"{left} more" in briefing["fired_intentions_note"]

    def test_reminders_that_are_kept_stay_in_order(self, store):
        """By urgency, and only the exact tag counts as a handoff."""
        for goal, urgency, tags in (
            ("Low", "low", ["handoff-notes"]),
            ("High", "high", ["health"]),
            *((f"Handoff {i}", "normal", ["dev", "handoff"]) for i in range(8)),
        ):
            entry = Entry(
                id=make_id(),
                type=EntryType.INTENTION,
                source="personal",
                tags=tags,
                created=now_utc(),
                expires=None,
                data={"goal": goal, "state": "fired", "urgency": urgency},
            )
            store.add(TEST_OWNER, entry)
        briefing = generate_briefing(store, TEST_OWNER)
        goals = [one["goal"] for one in briefing["fired_intentions"]]
        assert goals == ["High", "Handoff 7", "Handoff 6", "Handoff 5", "Low"]
        assert briefing["suggested_mention"].startswith("INTENTION: High")

    def test_the_newest_of_those_due_at_once_come_first(self, store):
        """After some days away, the newest notices are the ones to see, not the oldest."""
        for source, kind in (("awareness-server", "Notice"), ("personal", "Task")):
            for i in range(6):
                created = now_utc() - timedelta(days=6 - i)
                entry = Entry(
                    id=make_id(),
                    type=EntryType.INTENTION,
                    source=source,
                    tags=[],
                    created=created,
                    expires=None,
                    data={
                        "goal": f"{kind} {i}",
                        "state": "pending",
                        "deliver_at": created.isoformat(),
                        "urgency": "normal",
                    },
                )
                store.add(TEST_OWNER, entry)
        for _ in range(2):
            fired = generate_briefing(store, TEST_OWNER)["fired_intentions"]
            assert [one["goal"] for one in fired] == [
                "Notice 5",
                "Notice 4",
                "Task 5",
                "Task 4",
                "Task 3",
            ]

    @pytest.mark.parametrize(("length", "cut"), [(600, False), (601, True)])
    def test_the_servers_notices_have_a_limit_too(self, store, length, cut):
        store.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.INTENTION,
                source="awareness-server",
                tags=[],
                created=now_utc(),
                expires=None,
                data={"goal": "n" * length, "state": "fired"},
            ),
        )
        (one,) = generate_briefing(store, TEST_OWNER)["fired_intentions"]
        assert len(one["goal"]) == 600
        assert ("goal_cut" in one) is cut

    def test_briefing_has_no_note_when_everything_is_shown(self, store):
        for goal in ("Buy milk", "Call the dentist"):
            store.add(
                TEST_OWNER,
                Entry(
                    id=make_id(),
                    type=EntryType.INTENTION,
                    source="personal",
                    tags=[],
                    created=now_utc(),
                    expires=None,
                    data={"goal": goal, "state": "fired"},
                ),
            )
        briefing = generate_briefing(store, TEST_OWNER)
        assert "fired_intentions_note" not in briefing
        assert briefing["suggested_mention"].endswith("(1 more intention ready)")

    def test_briefing_no_intentions_when_none_pending(self, store):
        """Briefing doesn't include intentions when none exist."""
        briefing = generate_briefing(store, TEST_OWNER)
        assert briefing.get("fired_intentions") is None
        assert briefing["pending_intentions"] == 0
        assert briefing["evaluation"]["intentions_pending"] == 0
        assert briefing["evaluation"]["intentions_fired"] == 0

    def test_briefing_future_intention_not_fired(self, store):
        """Future intentions don't fire in the briefing."""
        from datetime import timedelta

        future = now_utc() + timedelta(hours=1)
        store.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.INTENTION,
                source="personal",
                tags=[],
                created=now_utc(),
                expires=None,
                data={
                    "goal": "Future task",
                    "state": "pending",
                    "deliver_at": future.isoformat(),
                },
            ),
        )
        briefing = generate_briefing(store, TEST_OWNER)
        assert briefing.get("fired_intentions") is None
        assert briefing["pending_intentions"] == 1
        assert briefing["evaluation"]["intentions_fired"] == 0

    def test_batch_queries_match_per_source(self, store):
        """Batch-query briefing produces identical output to per-source queries."""
        store.upsert_status(TEST_OWNER, "nas", ["infra"], {"metrics": {"cpu": 50}, "ttl_sec": 3600})
        store.upsert_status(TEST_OWNER, "ci", ["cicd"], {"metrics": {}, "ttl_sec": 3600})
        store.upsert_alert(
            TEST_OWNER,
            "nas",
            ["infra"],
            "cpu-1",
            {
                "alert_id": "cpu-1",
                "level": "warning",
                "alert_type": "threshold",
                "message": "CPU at 96%",
                "resolved": False,
            },
        )
        store.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.SUPPRESSION,
                source="ci",
                tags=["cicd"],
                created=now_utc(),
                expires=None,
                data={"metric": "build", "reason": "expected"},
            ),
        )
        store.add(
            TEST_OWNER,
            Entry(
                id=make_id(),
                type=EntryType.PATTERN,
                source="nas",
                tags=["infra"],
                created=now_utc(),
                expires=None,
                data={
                    "effect": "disk spike during backup",
                    "conditions": {"hour_range": "02:00-04:00"},
                },
            ),
        )
        briefing = generate_briefing(store, TEST_OWNER)
        assert briefing["attention_needed"] is True
        assert briefing["active_alerts"] == 1
        assert set(briefing["sources"].keys()) == {"nas", "ci"}
        assert briefing["sources"]["nas"]["status"] == "warning"
        assert briefing["sources"]["ci"]["status"] == "ok"
