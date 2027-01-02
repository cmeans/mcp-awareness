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

"""Entry types, validation, and common envelope for the awareness store."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from .language import SIMPLE


class EntryType(str, Enum):  # noqa: UP042 — StrEnum would change str(EntryType.X)
    STATUS = "status"
    ALERT = "alert"
    PATTERN = "pattern"
    SUPPRESSION = "suppression"
    CONTEXT = "context"
    PREFERENCE = "preference"
    NOTE = "note"
    INTENTION = "intention"
    SCHEMA = "schema"
    RECORD = "record"


# Valid states for the INTENTION lifecycle
INTENTION_STATES = {"pending", "fired", "active", "completed", "snoozed", "cancelled"}


SEVERITY_RANK = {
    "info": 0,
    "warning": 1,
    "critical": 2,
}


def severity_rank(level: str) -> int:
    return SEVERITY_RANK.get(level, -1)


def make_id() -> str:
    return str(uuid.uuid4())


def now_utc() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(UTC)


def parse_iso(s: str) -> datetime:
    # Python 3.10 doesn't support 'Z' suffix in fromisoformat — normalize to +00:00
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    # Always return timezone-aware datetimes — naive inputs assumed UTC
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def to_iso(dt: datetime) -> str:
    """Convert a datetime to ISO 8601 string for JSON serialization."""
    return dt.isoformat()


def ensure_dt(val: str | datetime) -> datetime:
    """Coerce a string or datetime to a timezone-aware datetime."""
    if isinstance(val, datetime):
        return val
    return parse_iso(val)


def ensure_dt_optional(val: str | datetime | None) -> datetime | None:
    """Coerce a string/datetime/None to a timezone-aware datetime or None."""
    if val is None:
        return None
    return ensure_dt(val)


# Keep backward compat for any code still calling now_iso()
def now_iso() -> str:
    return now_utc().isoformat()


# What the server itself tells the user, such as that a key was made. Any agent can save
# entries with this source too, so it decides only how they're shown.
SERVER_SOURCE = "awareness-server"

# The most characters of an intention's goal in lists.
SHORT_GOAL = 200


def shorten(text: Any, limit: int = SHORT_GOAL) -> tuple[str, bool]:
    """The start of a text, on one line, and whether anything was left out."""
    text = "" if text is None else str(text)
    if len(text) <= limit:
        return text, False
    line = " ".join(text.split())
    if len(line) <= limit:
        return line, False
    start = line[: limit - 1]
    if line[limit - 1] != " ":
        # Not in the middle of a word, unless that leaves out a lot: not every language has spaces.
        words = start.rpartition(" ")[0]
        start = words if len(words) >= limit * 3 // 4 else start
    return start.rstrip() + "…", True


@dataclass
class Entry:
    """Common envelope for all awareness store entries."""

    id: str
    type: EntryType
    source: str
    tags: list[str]
    created: datetime
    updated: datetime | None = None
    expires: datetime | None = None
    data: dict[str, Any] = field(default_factory=dict)
    logical_key: str | None = None
    language: str = SIMPLE
    # Who created it and who changed it last, as {"id", "basis"}: see caller.py.
    # Set by the database, so ignored when writing. None if not known.
    created_by: dict[str, str] | None = None
    updated_by: dict[str, str] | None = None

    def _add_writers(self, d: dict[str, Any]) -> None:
        if self.created_by is not None:
            d["created_by"] = self.created_by
        if self.updated_by is not None:
            d["updated_by"] = self.updated_by

    def to_dict(self, *, history: bool = False) -> dict[str, Any]:
        """The whole entry, without its change history unless *history* is set.

        The history holds every old version of the text, so it can be far bigger than
        the entry itself (#598).
        """
        data = self.data
        if not history and "changelog" in data:
            data = {key: value for key, value in data.items() if key != "changelog"}
        d: dict[str, Any] = {
            "id": self.id,
            "type": self.type.value if isinstance(self.type, EntryType) else self.type,
            "source": self.source,
            "tags": self.tags,
            "created": to_iso(self.created),
            "updated": to_iso(self.updated) if self.updated else None,
            "expires": to_iso(self.expires) if self.expires else None,
            "data": data,
        }
        if self.logical_key is not None:
            d["logical_key"] = self.logical_key
        if self.language != SIMPLE:
            d["language"] = self.language
        self._add_writers(d)
        return d

    def to_list_dict(self) -> dict[str, Any]:
        """Lightweight metadata-only representation — no content or changelog.

        Type-aware: uses message for alerts and reason for suppressions as the
        description, and adds the short fields that say what an entry is:
        goal (shortened)+state for intentions, key+value+scope for preferences,
        alert_id+level (+metric when set) for alerts,
        metric (when set)+suppress_level for suppressions,
        schema_ref+schema_version for records. Also expires, if the entry does,
        logical_key, and who created and last changed the entry, when known.
        """
        entry_type = self.type.value if isinstance(self.type, EntryType) else self.type
        # Type-aware description extraction
        desc = self.data.get("description", "")
        if not desc and entry_type == "alert":
            desc = self.data.get("message", "")
        if not desc and entry_type == "suppression":
            desc = self.data.get("reason", "")
        d: dict[str, Any] = {
            "id": self.id,
            "type": entry_type,
            "source": self.source,
            "tags": self.tags,
            "description": desc,
            "created": to_iso(self.created),
            "updated": to_iso(self.updated) if self.updated else None,
        }
        # Short type-specific fields: goal/state, key/value/scope, alert_id/level/alert_type/metric,
        # metric/suppress_level, schema_ref/schema_version
        if entry_type == "intention":
            d["goal"], cut = shorten(self.data.get("goal", ""))
            if cut:
                d["goal_cut"] = True
            d["state"] = self.data.get("state", "pending")
        elif entry_type == "preference":
            d["key"] = self.data.get("key", "")
            d["value"] = self.data.get("value", "")
            d["scope"] = self.data.get("scope", "global")
        elif entry_type == "alert":
            d["alert_id"] = self.data.get("alert_id")  # what report_alert closes it by
            d["level"] = self.data.get("level")
            d["alert_type"] = self.data.get("alert_type")
            if self.data.get("metric"):
                d["metric"] = self.data["metric"]
        elif entry_type == "suppression":
            # A whole-source suppression has no metric: leave the key out.
            if self.data.get("metric") is not None:
                d["metric"] = self.data["metric"]
            d["suppress_level"] = self.data.get("suppress_level")
        elif entry_type == "record":
            d["schema_ref"] = self.data.get("schema_ref")
            d["schema_version"] = self.data.get("schema_version")
        if self.expires or entry_type == "suppression":
            d["expires"] = to_iso(self.expires) if self.expires else None
        if self.logical_key is not None:
            d["logical_key"] = self.logical_key
        self._add_writers(d)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Entry:
        return cls(
            id=d["id"],
            type=EntryType(d["type"]),
            source=d["source"],
            tags=d.get("tags", []),
            created=ensure_dt(d["created"]),
            updated=ensure_dt_optional(d.get("updated")),
            expires=ensure_dt_optional(d.get("expires")),
            data=d.get("data", {}),
            logical_key=d.get("logical_key"),
            language=d.get("language", SIMPLE),
        )

    def is_expired(self) -> bool:
        if not self.expires:
            return False
        return datetime.now(UTC) >= self.expires

    def is_stale(self) -> bool:
        """For status entries: check if TTL has expired since last update."""
        if self.type != EntryType.STATUS:
            return False
        ttl = self.data.get("ttl_sec")
        if ttl is None:
            return False
        return self.age_sec > float(ttl)

    @property
    def age_sec(self) -> float:
        ref = self.updated or self.created
        return (datetime.now(UTC) - ref).total_seconds()
