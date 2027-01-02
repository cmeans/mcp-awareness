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

"""Briefing generation, pattern/suppression application, escalation evaluation.

The collator digests the raw store into a compact, agent-optimized briefing.
It applies patterns and suppressions so the agent doesn't have to — the
briefing is pre-filtered. Raw data remains available via drill-down resources.
"""

from __future__ import annotations

import re
import string
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from . import caller
from .schema import SERVER_SOURCE, Entry, severity_rank, shorten, to_iso
from .store import Store

_URGENCY_RANK = {"low": 0, "normal": 1, "high": 2}
# Every session reads the briefing, so it has to stay short when there are many
# reminders (#677): a few of them, and only the start of each.
_MAX_FIRED_IN_BRIEFING = 5
# How many of those the server's own notices leave to the others, if there are that many.
_KEPT_FOR_OTHERS = 3
# And how many the handoffs between agents leave to the user's reminders (#684). There can be
# many handoffs, and an agent finds its own with get_intentions.
_KEPT_FOR_REMINDERS = 2
_GOAL = 100
# The server's own notices say at the end what to do, so they get more room.
_NOTICE_GOAL = 600
# The same for alerts (#683): the start of each message, and not every source. The worst come
# first, and the rest is counted.
_HEADLINE = 200
_NAME = 60
_MAX_SOURCES_IN_BRIEFING = 20
_MAX_SOURCES_NAMED = 5
_WORST_FIRST = ("critical", "warning", "stale", "ok")

# Pattern conditions that must equal the alert's own values. The specific ones are enough
# to match an alert; the broad ones cover many, so the pattern's effect must match too.
_SPECIFIC_FIELDS = ("alert_id", "metric")
_ALERT_FIELDS = ("source", "alert_type", *_SPECIFIC_FIELDS)

# Every condition the collator reads; it ignores any other.
PATTERN_CONDITIONS = (*_ALERT_FIELDS, "day_of_week", "hour_range")

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

# Words in a pattern's effect or an alert that say nothing about which alert it is.
_STOP_WORDS = frozenset(
    ("suppress", "ignore", "skip", "the", "a", "an", "on", "in", "for", "and", "or", "is", "at")
)

# Words that don't count as shared, but do count towards the length of an effect, so
# "high memory for 10 minutes" isn't half matched by "high". Words that
# don't start with a letter (10, 1.5, 10:00, 5m) are treated alike.
_FILLER_WORDS = frozenset(
    (
        *("to", "of", "with", "from", "by", "as", "be", "been", "are", "was", "were", "has"),
        *("have", "it", "its", "this", "that", "these", "no", "not", "will", "should", "may"),
        *(
            "when",
            "while",
            "if",
            "do",
            "but",
            "above",
            "below",
            "over",
            "under",
            "after",
            "before",
            "during",
            "until",
            "than",
            "then",
            "every",
        ),
        *("expect", "expected", "alert", "alerts"),
        *("second", "seconds", "minute", "minutes", "min", "hour", "hours", "day", "days"),
        *("week", "weeks", "month", "months"),
    )
)


def _suppression_tags_match(s_tags: list[str], alert: Entry) -> bool:
    """Check if suppression tags match the alert via tags or content keywords."""
    # Direct tag overlap
    if any(t in alert.tags for t in s_tags):
        return True
    # Check suppression tags against alert content (alert_id, message)
    alert_data = alert.data
    content_fields = [
        alert_data.get("alert_id", "").lower(),
        alert_data.get("message", "").lower(),
        alert_data.get("metric", "").lower(),
    ]
    for tag in s_tags:
        tag_lower = tag.lower()
        if any(tag_lower in field for field in content_fields if field):
            return True
    return False


def is_suppressed(alert: Entry, suppressions: list[Entry]) -> bool:
    """Check if an alert is suppressed, respecting escalation overrides.

    A suppression matches an alert if:
    - suppression source is empty (global) or matches the alert source
    - suppression metric is None or matches the alert metric
    - suppression tags is empty or overlaps with alert tags

    Escalation override: if the alert level exceeds the suppression's
    suppress_level, that suppression is bypassed. Another one can still match.
    """
    alert_data = alert.data
    alert_level = alert_data.get("level", "warning")
    alert_metric = alert_data.get("metric")

    for s in suppressions:
        if s.is_expired():
            continue
        s_data = s.data

        # Source match
        if s.source and s.source != alert.source:
            continue

        # Metric match
        s_metric = s_data.get("metric")
        if s_metric and s_metric != alert_metric:
            continue

        # Tag match — check against alert tags AND alert content (alert_id, message)
        # so that a suppression tagged "qbittorrent" matches an alert about qbittorrent
        # even if the alert's structural tags are ["infra", "nas", "docker"]
        s_tags = s.tags
        if s_tags and not _suppression_tags_match(s_tags, alert):
            continue

        # Matched — check escalation override
        suppress_level = s_data.get("suppress_level", "warning")
        escalated = s_data.get("escalation_override", True) and severity_rank(
            alert_level
        ) > severity_rank(suppress_level)
        if not escalated:
            return True

    return False  # No matching suppression


def matches_pattern(alert: Entry, patterns: list[Entry]) -> bool:
    """Check if an alert matches a learned pattern (expected anomaly).

    The alert must equal the pattern in every alert field its conditions name (source,
    alert_type, alert_id, metric); a null or blank one doesn't count as named. Unless they
    name alert_id or metric, the words of its effect must match too: a source or
    alert_type alone would hide unrelated alerts. The time conditions (day_of_week,
    hour_range) must hold in every case.
    """
    now = datetime.now(UTC)

    for p in patterns:
        # Conditions written straight to the database may not be an object.
        conditions = p.data.get("conditions")
        if not isinstance(conditions, dict):
            conditions = {}
        named = {f: conditions[f] for f in _ALERT_FIELDS if conditions.get(f) not in (None, "")}

        if not _fields_match(named, alert):
            continue
        if not any(f in named for f in _SPECIFIC_FIELDS) and not _effect_matches_alert(
            str(p.data.get("effect") or ""), alert.data
        ):
            continue

        # Evaluate conditions — all must match
        if not _conditions_match(conditions, now):
            continue

        return True

    return False


def _fields_match(named: dict[str, Any], alert: Entry) -> bool:
    """Check that an alert has exactly the value a pattern names for each field."""
    return all(
        (alert.source if field == "source" else alert.data.get(field)) == value
        for field, value in named.items()
    )


def _words(text: str) -> set[str]:
    """The words of a text that can tell alerts apart: lowercase, no punctuation around
    them, split at hyphens and dashes but not at underscores (cpu_pct is one word)."""
    parts = re.split(r"[\s\-\u2013\u2014]+", text.lower())
    return {w for part in parts if (w := part.strip(string.punctuation))} - _STOP_WORDS


def _effect_matches_alert(effect: str, alert_data: dict[str, Any]) -> bool:
    """Check if a pattern's effect string is relevant to an alert, by shared words.

    One word in common isn't enough: a false match hides a real alert. The alert has to
    share two of the effect's words, or at least half of them.
    """
    effect_words = _words(effect)
    if not effect_words:
        return False
    fields = ("alert_id", "alert_type", "metric", "message")
    alert_words = _words(" ".join(str(alert_data.get(f) or "") for f in fields))
    shared = sum(1 for w in effect_words & alert_words if w not in _FILLER_WORDS and w[0].isalpha())
    return shared >= 2 or (shared == 1 and len(effect_words) <= 2)


def valid_hour_range(value: Any) -> bool:
    """Whether a pattern's hour_range is usable: two hours from 0 to 24."""
    return (
        isinstance(value, list)
        and len(value) == 2
        and all(type(h) in (int, float) and 0 <= h <= 24 for h in value)
    )


def _conditions_match(conditions: dict[str, Any], now: datetime) -> bool:
    """Whether the time conditions hold now. A null one counts as not given.

    One that can't be read doesn't hold: the alert shows, instead of staying hidden at
    every hour.
    """
    day = conditions.get("day_of_week")
    if day is not None and str(day).lower() != WEEKDAYS[now.weekday()]:
        return False
    hours = conditions.get("hour_range")
    if hours is None:
        return True
    if not valid_hour_range(hours):
        return False
    start, end = hours
    if start > end:  # overnight: [22, 6] is 10 PM to 6 AM
        return bool(now.hour >= start or now.hour < end)
    return bool(start <= now.hour < end)


def _names(sources: list[str]) -> str:
    """The first few, and how many more there are."""
    more = len(sources) - _MAX_SOURCES_NAMED
    named = ", ".join(shorten(source, _NAME)[0] for source in sources[:_MAX_SOURCES_NAMED])
    return named + (f" and {more} more" if more > 0 else "")


def compose_summary(briefing: dict[str, Any]) -> str:
    """Generate a one-line summary for the briefing."""
    sources = briefing.get("sources", {})
    total = len(sources)
    upcoming = briefing.get("upcoming", [])

    if not briefing.get("attention_needed"):
        return f"All clear across {total} source{'s' if total != 1 else ''}."

    parts = []
    criticals = [s for s, d in sources.items() if d.get("status") == "critical"]
    warnings = [s for s, d in sources.items() if d.get("status") == "warning"]
    stales = [s for s, d in sources.items() if d.get("status") == "stale" or d.get("stale")]

    if criticals:
        parts.append(f"{len(criticals)} critical on {_names(criticals)}")
    if warnings:
        parts.append(f"{len(warnings)} warning on {_names(warnings)}")
    if stales:
        parts.append(f"{_names(stales)} stale")
    if upcoming:
        parts.append(f"{len(upcoming)} upcoming item{'s' if len(upcoming) != 1 else ''}")

    fired = briefing.get("fired_intentions", [])
    if fired:
        total = briefing.get("evaluation", {}).get("intentions_fired", len(fired))
        parts.append(f"{total} intention{'s' if total != 1 else ''} ready")

    return ". ".join(parts) + "." if parts else f"All clear across {total} sources."


def _from_server(hidden: int) -> str:
    """How many of the intentions left out are the server's own: they can be about security."""
    return f", {hidden} of them from the server itself" if hidden else ""


def compose_mention(briefing: dict[str, Any], hidden_notices: int = 0) -> str:
    """Generate a suggested mention the agent can use or rephrase.

    The sources are in order already, the worst first."""
    sources = briefing.get("sources", {})
    upcoming = briefing.get("upcoming", [])
    parts = []

    concerning = [info for info in sources.values() if info.get("headline")]
    for info in concerning[:_MAX_SOURCES_NAMED]:
        label = {"critical": "CRITICAL", "stale": "STALE"}.get(info.get("status", ""), "FYI")
        parts.append(f"{label}: {info['headline']}")
    if (more := len(concerning) - _MAX_SOURCES_NAMED) > 0:
        critical = sum(one["status"] == "critical" for one in concerning[_MAX_SOURCES_NAMED:])
        also = f", {critical} of them critical" if critical else ""
        parts.append(f"({more} more source{'s' if more > 1 else ''} with a problem{also})")

    for item in upcoming:
        summary = item.get("summary", "")
        if summary:
            parts.append(summary)

    # The server's own notices, which come first in the list, and the most urgent of the
    # others. The list has the rest.
    fired = [one for one in briefing.get("fired_intentions", []) if one.get("goal")]
    notices = [one for one in fired if one.get("source") == SERVER_SOURCE]
    named = notices + [one for one in fired if one not in notices][:1]
    parts.extend(f"INTENTION: {one['goal']}" for one in named)
    total = briefing.get("evaluation", {}).get("intentions_fired", len(fired))
    if named and (more := total - len(named)) > 0:
        plural = "s" if more > 1 else ""
        parts.append(f"({more} more intention{plural} ready{_from_server(hidden_notices)})")

    return " ".join(parts)


def generate_briefing(store: Store, owner_id: str) -> dict[str, Any]:
    """Generate a compact briefing from the raw store.

    This is the core collation logic. For each source with a status or an open alert, it:
    1. Filters alerts through active suppressions
    2. Filters alerts through learned patterns
    3. Determines its status (ok/warning/critical), and whether that's out of date (stale)
    Then it lists the intentions that are due, and composes a summary line and suggested mention.
    """
    now = datetime.now(UTC)
    briefing: dict[str, Any] = {
        "generated": now.isoformat(),
        "staleness_sec": 0,
        "sources": {},
        "active_alerts": 0,
        "active_suppressions": 0,
        "upcoming": [],
        "attention_needed": False,
    }

    # Evaluation trace — tracks what the collator checked and dismissed
    eval_alerts_checked = 0
    eval_suppressed = 0
    eval_pattern_matched = 0
    eval_stale_sources = 0

    # Batch-fetch all data in 4 queries (fixed cost regardless of source count)
    all_statuses = store.get_all_statuses(owner_id)
    all_alerts = store.get_all_active_alerts(owner_id)
    all_suppressions = store.get_all_active_suppressions(owner_id)
    all_patterns = store.get_all_patterns(owner_id)
    global_suppressions = all_suppressions.get("", [])
    global_patterns = all_patterns.get("", [])

    latest: dict[str, float] = {}  # when each source with a problem last had news
    # Also the sources that have alerts but never sent a status (#678)
    for source in dict.fromkeys([*store.get_sources(owner_id), *all_alerts]):
        status = all_statuses.get(source)
        # Alerts with level info are the server's own notes for whoever runs it, such as about
        # a language without full search. Nobody else can do anything about them.
        alerts = [a for a in all_alerts.get(source, []) if a.data.get("level") != "info"]
        suppressions = all_suppressions.get(source, []) + global_suppressions
        patterns = all_patterns.get(source, []) + global_patterns

        eval_alerts_checked += len(alerts)

        # Apply suppressions — filter out suppressed alerts
        pre_suppression = len(alerts)
        active_alerts = [a for a in alerts if not is_suppressed(a, suppressions)]
        eval_suppressed += pre_suppression - len(active_alerts)

        # Apply learned patterns — filter out expected anomalies
        pre_pattern = len(active_alerts)
        active_alerts = [a for a in active_alerts if not matches_pattern(a, patterns)]
        eval_pattern_matched += pre_pattern - len(active_alerts)

        if status is None and not active_alerts:
            continue  # nothing is known about it but alerts that are suppressed or expected

        # Determine source status
        if any(a.data.get("level") == "critical" for a in active_alerts):
            source_status = "critical"
        elif active_alerts:
            source_status = "warning"
        else:
            source_status = "ok"

        name = shorten(source, _NAME)[0]
        source_entry: dict[str, Any] = {
            "status": source_status,
            "last_report": to_iso(status.updated or status.created) if status else None,
        }

        if active_alerts:
            top_alert = max(
                active_alerts,
                key=lambda a: severity_rank(a.data.get("level", "warning")),
            )
            message = str(top_alert.data.get("message") or "").strip() or (
                f"{name} has an alert without a message: {top_alert.data.get('alert_id')}"
            )
            source_entry["headline"] = shorten(message, _HEADLINE)[0]
            if len(active_alerts) > 1:
                source_entry["headline"] += f" (+{len(active_alerts) - 1} more)"
            source_entry["drill_down"] = f"awareness://alerts/{quote(source, safe='')}"
            briefing["active_alerts"] += len(active_alerts)
            briefing["attention_needed"] = True

        # Its status is out of date (TTL expired). That doesn't hide its alerts.
        if status and status.is_stale():
            eval_stale_sources += 1
            silent = f"{name} has not reported in {int(status.age_sec)}s"
            if active_alerts:
                source_entry["stale"] = True
                source_entry["headline"] += f" ({silent})"
            else:
                source_entry["status"] = "stale"
                source_entry["headline"] = silent
                source_entry["drill_down"] = f"awareness://status/{quote(source, safe='')}"
            briefing["attention_needed"] = True

        briefing["sources"][source] = source_entry
        if source_entry["status"] != "ok":
            news = active_alerts or ([status] if status else [])
            latest[source] = max((one.updated or one.created).timestamp() for one in news)

    # The worst first, and then the newest: an alert that nobody ever closed shouldn't
    # push out one from today.
    briefing["sources"] = dict(
        sorted(
            briefing["sources"].items(),
            key=lambda one: (_WORST_FIRST.index(one[1]["status"]), -latest.get(one[0], 0)),
        )
    )

    briefing["active_suppressions"] = store.count_active_suppressions(owner_id)

    # Auto-fire path: pending intentions whose deliver_at has passed transition to "fired"
    auto_fired = store.get_fired_intentions(owner_id)
    with caller.acting_as(caller.SERVER):  # not a change by whoever asked for the briefing
        # The newest last, so that it's still the newest by when it was changed
        for intention in reversed(auto_fired):
            store.update_intention_state(
                owner_id,
                intention.id,
                "fired",
                reason="Delivered via briefing",
                from_state="pending",
            )

    # Surface all intentions in "fired" state — includes auto-fired this call AND
    # handoffs manually transitioned to "fired" by other agents/sessions. These
    # persist in the briefing until the receiving agent moves them to "active"
    # / "completed" / "cancelled" / "snoozed".
    all_fired = store.get_intentions(owner_id, state="fired")
    all_fired.sort(
        key=lambda i: (
            i.source != SERVER_SOURCE,
            -_URGENCY_RANK.get(i.data.get("urgency", "normal"), 1),
            -(i.updated or i.created).timestamp(),
        )
    )
    hidden = 0
    if all_fired:
        notices = [i for i in all_fired if i.source == SERVER_SOURCE]
        others = all_fired[len(notices) :]
        room = _MAX_FIRED_IN_BRIEFING - min(len(others), _KEPT_FOR_OTHERS)
        places = _MAX_FIRED_IN_BRIEFING - len(notices[:room])
        reminders = [i for i in others if "handoff" not in i.tags][:_KEPT_FOR_REMINDERS]
        listed = {i.id for i in reminders}
        listed |= {i.id for i in [i for i in others if i.id not in listed][: places - len(listed)]}
        shown = []
        for i in notices[:room] + [i for i in others if i.id in listed]:
            goal, cut = shorten(
                i.data.get("goal", i.data.get("description", "")),
                _NOTICE_GOAL if i.source == SERVER_SOURCE else _GOAL,
            )
            one = {
                "id": i.id,
                "goal": goal,
                "source": i.source,
                "urgency": i.data.get("urgency", "normal"),
                "updated": (i.updated or i.created).astimezone(UTC).strftime("%Y-%m-%dT%H:%MZ"),
            }
            shown.append(one | {"goal_cut": True} if cut else one)
        briefing["fired_intentions"] = shown
        hidden = len(notices) - sum(one["source"] == SERVER_SOURCE for one in shown)
        notes = []
        if any("goal_cut" in one for one in shown):
            notes.append(
                "goal_cut: before acting on one, read it in full:"
                " get_intentions(entry_id='<id>'). No entry_id? Use state='fired' and its source."
            )
        if len(all_fired) > len(shown):
            notes.append(
                f"{len(all_fired) - len(shown)} more{_from_server(hidden)}:"
                " get_intentions(state='fired', mode='list')."
            )
        if notes:
            briefing["fired_intentions_note"] = " ".join(notes)
        briefing["attention_needed"] = True

    # Count pending intentions (auto-fire transitions removed them from pending)
    pending = store.get_intentions(owner_id, state="pending")
    briefing["pending_intentions"] = len(pending)

    briefing["evaluation"] = {
        "alerts_checked": eval_alerts_checked,
        "suppressed": eval_suppressed,
        "pattern_matched": eval_pattern_matched,
        "stale_sources": eval_stale_sources,
        "surfaced": briefing["active_alerts"],
        "intentions_pending": len(pending),
        "intentions_fired": len(all_fired),
    }
    briefing["summary"] = compose_summary(briefing)

    if briefing["attention_needed"]:
        briefing["suggested_mention"] = compose_mention(briefing, hidden)

    # Last, because the summary counts all of them.
    left_out = list(briefing["sources"].items())[_MAX_SOURCES_IN_BRIEFING:]
    if left_out:
        for source, _ in left_out:
            del briefing["sources"][source]
        statuses = [one["status"] for _, one in left_out]
        counts = [f"{statuses.count(s)} {s}" for s in _WORST_FIRST if s in statuses]
        briefing["sources_note"] = (
            f"{len(left_out)} more: {', '.join(counts)}. All alerts: get_alerts(mode='list')."
            " All statuses: get_knowledge(entry_type='status', mode='list')."
        )

    return briefing
