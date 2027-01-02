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

"""MCP tool handlers for the awareness service.

All ``@mcp.tool`` registrations live here.  The module is imported by
``server.py`` **after** the ``mcp`` instance is created, so the decorators
bind to the live MCPServer object.

Mutable state (``store``, ``mcp``, ``_generate_embedding``, etc.) is accessed
via ``_srv.<name>`` so that test monkeypatching on ``server_mod`` is visible
at call time.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import functools
import json
import logging
import math
import threading
import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any, NamedTuple, NoReturn, TypeVar

from . import approvals
from . import server as _srv
from .collator import PATTERN_CONDITIONS, WEEKDAYS, generate_briefing, valid_hour_range
from .embeddings import EmbeddingProvider, has_usable_length
from .helpers import (
    DEFAULT_QUERY_LIMIT,
    MAX_QUERY_LIMIT,
    VALID_ALERT_LEVELS,
    VALID_ALERT_TYPES,
    VALID_URGENCY,
    _error_response,
    _paginate,
    _parse_entry_type,
    _timed,
    _validate_enum,
    _validate_pagination,
    _validate_timestamp,
    json_text,
    to_reply,
)
from .language import (
    ISO_639_1_TO_REGCONFIG,
    SIMPLE,
    compose_detection_text,
    detect_language_iso,
    resolve_language,
)
from .schema import Entry, EntryType, make_id, now_utc, shorten, to_iso
from .store import NotRestored, SearchResults
from .validation import EntryTypeMismatchError

logger = logging.getLogger(__name__)


def _check_unsupported_language(text: str, resolved: str) -> None:
    """Fire an info alert when lingua detects a language not in the regconfig mapping.

    Only fires when: resolved == 'simple' (fallback) AND lingua detected a specific
    language that has no regconfig. This signals demand for a language the server
    doesn't support, informing the Phase 3 reactivation decision.

    Note: this runs detection a second time, after resolve_language(). The cost
    is bounded, because detection reads only the start of the text, and passing
    the raw ISO code through resolve_language would complicate its API for a
    rare case.
    """
    if resolved != SIMPLE:
        return
    iso = detect_language_iso(text)
    if iso is None or iso in ISO_639_1_TO_REGCONFIG:
        return
    alert_id = f"unsupported-language-{iso}"
    try:
        alert = _srv.store.upsert_alert(
            _srv._owner_id(),
            source="mcp-awareness",
            tags=["language", "unsupported"],
            alert_id=alert_id,
            data={
                "alert_id": alert_id,
                "level": "info",
                "alert_type": "structural",
                "message": f"Detected language '{iso}' has no Postgres regconfig — "
                f"entry stored with 'simple' fallback. If this language appears "
                f"frequently, consider adding support in a future release.",
                "resolved": False,
                "detected_iso": iso,
            },
        )
        _srv._generate_embedding(alert)
    except Exception:
        logger.debug("Failed to fire unsupported-language alert for %s", iso, exc_info=True)


# ---------------------------------------------------------------------------
# Read tools (mirrors of resources, for MCP clients that only support tools)
# ---------------------------------------------------------------------------


@_srv.mcp.tool()
@_timed
async def get_briefing() -> str:
    """Get the awareness briefing. Call this at conversation start.
    Returns a compact summary (~200 tokens all-clear, ~650 with many reminders).
    If attention_needed is true, mention the suggested_mention or compose
    your own from the source headlines. If false, nothing to report.
    Pre-filtered through patterns and suppressions — no further processing needed.
    Also fires any pending intentions whose `deliver_at` has passed and
    lists currently-fired intentions, at most 5, each with the start of its
    goal. If one has `goal_cut`, read it in full before acting on it:
    `get_intentions(entry_id=...)`. Lists at most 20 sources, the worst first, each
    with the start of its worst alert; `sources_note` counts the others.
    This tool always returns structured JSON. If you receive an unstructured
    error, the failure is in the transport or platform layer, not in awareness."""
    return to_reply(generate_briefing(_srv.store, _srv._owner_id()))


@_srv.mcp.tool()
@_timed
async def get_alerts(
    source: str | None = None,
    since: str | None = None,
    mode: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
) -> str:
    """Get active alerts, optionally filtered by source.
    Drill-down from briefing — call when briefing shows attention_needed
    and you want alert details. Returns full alert entries with diagnostics.
    To close an alert, call report_alert with its source and alert_id.
    since: ISO 8601 timestamp — only return alerts updated after this time.
    mode: omit for full entries, 'list' for metadata only, with alert_id, level and alert_type.
    Use limit/offset for pagination (e.g., limit=10, offset=0 for first page).
    A page has at most 200 entries; has_more says if there are more.
    This tool always returns structured JSON. If you receive an unstructured
    error, the failure is in the transport or platform layer, not in awareness."""
    pv = _validate_pagination(limit, offset)
    if isinstance(pv, str):
        _error_response(
            "invalid_parameter",
            pv,
            retryable=False,
            param="limit" if "limit" in pv else "offset",
            value=limit if "limit" in pv else offset,
        )
    limit, offset = pv
    assert limit is not None  # _validate_pagination guarantees a default
    since_dt = _validate_timestamp(since, "since")
    alerts = _srv.store.get_active_alerts(
        _srv._owner_id(), source, since=since_dt, limit=limit + 1, offset=offset
    )
    if mode == "list":
        page = _paginate([a.to_list_dict() for a in alerts], limit, offset)
    else:
        _srv._log_reads(alerts[:limit], "get_alerts")
        page = _paginate([a.to_dict() for a in alerts], limit, offset)
    return to_reply(page)


@_srv.mcp.tool()
@_timed
async def get_status(source: str) -> str:
    """Get full status for a specific source including metrics and inventory.
    Call when the briefing indicates issues with a source or user asks
    about a specific system. This tool always returns structured JSON.
    If you receive an unstructured error, the failure is in the transport
    or platform layer, not in awareness."""
    entry = _srv.store.get_latest_status(_srv._owner_id(), source)
    if entry:
        return to_reply(entry.to_dict())
    _error_response(
        "not_found",
        f"No status found for source: '{source}'",
        retryable=False,
        param="source",
        value=source,
    )


@_srv.mcp.tool()
@_timed
async def get_knowledge(
    source: str | None = None,
    tags: list[str] | None = None,
    entry_type: str | None = None,
    include_history: str | None = None,
    since: str | None = None,
    until: str | None = None,
    learned_from: str | None = None,
    created_after: str | None = None,
    created_before: str | None = None,
    hint: str | None = None,
    mode: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
    language: str | None = None,
    include_expired: bool = False,
) -> str:
    """List knowledge entries: learned patterns, historical context, preferences, notes.
    This lists by source, tags, type or date. To find something by topic, use search.
    Knowledge belongs to the system, not any specific agent. Call when you need
    context about a system's normal behavior, operational patterns, or stored notes.
    Filter by source, tags, and/or entry_type to reduce response size.
    entry_type: 'note', 'pattern', 'context', 'preference', 'intention', 'schema',
    'record', 'status', 'alert' or 'suppression'. Without it, only notes, patterns,
    context and preferences are returned; ask for any other type by name. For
    structured data, get_stats lists the schemas, and entry_type='record'
    returns the records.
    include_history: omit or 'false' to strip change history, 'true' to include,
    'only' to return only entries with change history.
    since: ISO 8601 timestamp — only return entries updated after this time.
    Useful for catching up on recent changes (e.g., since='2026-03-23T06:00:00Z').
    until: ISO 8601 timestamp — only return entries updated before this time.
    Combine with since for date ranges (e.g., "what happened in March?", with
    include_expired=true).
    include_expired: entries past their 'expires' time are left out, because they're
    out of date. Pass true to get them too, as for questions about the past.
    An empty reply with 'expired_left_out' means that only expired entries match.
    learned_from: filter by the platform the writer said it was (e.g., 'claude-code',
    'claude.ai', 'conversation'). Useful when multiple platforms write entries.
    To see who really wrote an entry, read its created_by and updated_by: the agent
    or app that created it and last changed it, as the server knows it from the
    sign-in. basis 'server' means the server did it itself, such as firing an
    intention. If one is missing, the server doesn't know; updated_by is also
    missing when the entry was never changed (updated is null).
    created_after: ISO 8601 timestamp — filter by creation time (not last update).
    created_before: ISO 8601 timestamp — filter by creation time (not last update).
    Use created_after/created_before when you care about when knowledge was first
    recorded, not when it was last modified.
    hint: natural language phrase to re-rank results by semantic similarity.
    Requires an embedding provider. Tag/source filters still apply — hint just
    reorders the entries on the requested page (limit/offset) so the most
    relevant appear first; it doesn't move entries between pages. Example:
    get_knowledge(tags=["finance"], hint="retirement savings", limit=10) returns
    the 10 newest finance entries, with the page's retirement-related ones first.
    With hint, 'similarity' only gives the order within one page: don't compare it
    between pages. 'cosine_similarity' says how close the meaning is (1 = same) and
    can be compared; it's missing if the entry has no embedding. If no entry has either
    score, the hint wasn't applied (the embedding provider may be down) and the page
    is in date order.
    mode: omit for full entries, 'list' for metadata only (id, type, source,
    description, tags, created, updated, read_count, last_read, logical_key,
    expires, created_by and updated_by if there are any, plus short type-specific
    fields: goal (shortened)/state for intentions, key/value/scope for preferences,
    alert_id/level/alert_type/metric for alerts, metric/suppress_level for suppressions,
    schema_ref/schema_version for records — no content or changelog). Use
    'list' to orient before pulling full entries. Only full entries count as
    reads.
    Use limit/offset for pagination (e.g., limit=10, offset=0 for first page).
    A page has at most 200 entries; has_more says if there are more.
    language: optional ISO 639-1 code to filter entries by their stored language
    (e.g., language='fr' returns only French entries). Useful for "show me all
    entries in language X" queries.
    Results are sorted by most recently updated first (or by relevance if hint is set).
    This tool always returns JSON with a status field or an entry list.
    If you receive an unstructured error, the failure is in the transport
    or platform layer, not in awareness."""
    pv = _validate_pagination(limit, offset)
    if isinstance(pv, str):
        _error_response(
            "invalid_parameter",
            pv,
            retryable=False,
            param="limit" if "limit" in pv else "offset",
            value=limit if "limit" in pv else offset,
        )
    limit, offset = pv
    assert limit is not None  # _validate_pagination guarantees a default
    since_dt = _validate_timestamp(since, "since")
    until_dt = _validate_timestamp(until, "until")
    created_after_dt = _validate_timestamp(created_after, "created_after")
    created_before_dt = _validate_timestamp(created_before, "created_before")
    et = _parse_entry_type(entry_type)
    from .language import ISO_639_1_TO_REGCONFIG, SIMPLE, iso_to_regconfig

    lang_regconfig: str | None = None
    if language:
        normalized = language.strip().lower()
        if normalized == SIMPLE:
            lang_regconfig = SIMPLE
        elif normalized not in ISO_639_1_TO_REGCONFIG:
            _error_response(
                "invalid_parameter",
                f"Unknown language code: '{language}'. Use ISO 639-1 codes "
                f"(e.g., 'en', 'fr', 'de'). Use language='simple' to filter "
                f"entries with no detected language.",
                retryable=False,
                param="language",
                value=language,
            )
        else:
            lang_regconfig = iso_to_regconfig(language)
    find = functools.partial(
        _srv.store.get_knowledge,
        _srv._owner_id(),
        tags=tags,
        include_history=include_history,
        since=since_dt,
        until=until_dt,
        source=source,
        entry_type=et,
        learned_from=learned_from,
        created_after=created_after_dt,
        created_before=created_before_dt,
        language=lang_regconfig,
    )
    entries = find(limit=limit + 1, offset=offset, include_expired=include_expired)
    if not entries and not offset and not include_expired and find(limit=1, include_expired=True):
        return to_reply({**_paginate([], limit, offset), "expired_left_out": True})
    # Semantic re-ranking: if hint is provided and embeddings are available,
    # re-order the page by the hybrid search's score. That score depends only on
    # an entry's rank within the page, so each entry also gets its cosine, which
    # can be compared between pages (#479).
    hint_scores: dict[str, dict[str, float]] = {}
    if hint and entries:
        provider = _srv._get_embedding_provider()
        hint_vec = (await _embed_query(provider, hint)).vector if provider.model_name else None
        if hint_vec is not None:
            try:
                # Score exactly this page's entries, however many other
                # entries would match the hint better (#428). The extra row
                # fetched for has_more belongs to the next page: it stays last.
                page_entries, next_page = entries[:limit], entries[limit:]
                ranked = await _off_loop(
                    _srv.store.hybrid_search,
                    _srv._owner_id(),
                    embedding=hint_vec,
                    model=provider.model_name,
                    query_text=hint,
                    limit=len(page_entries),
                    ids=[e.id for e in page_entries],
                    include_expired=True,  # the page is already chosen
                )
                scores = {hit.entry.id: hit.score for hit in ranked.hits}
                # Best first. Ties keep their order, and so do the entries the search
                # didn't return (no embedding and no word match), at the end.
                page_entries.sort(key=lambda e: scores.get(e.id, -1.0), reverse=True)
                for hit in ranked.hits:
                    hint_scores[hit.entry.id] = {"similarity": round(hit.score, 4)}
                    if hit.cosine is not None:
                        hint_scores[hit.entry.id]["cosine_similarity"] = hit.cosine
                entries = page_entries + next_page
            except Exception:  # pragma: no cover
                logger.debug("Hint re-ranking failed", exc_info=True)

    if mode == "list":
        read_counts = _srv.store.get_read_counts(_srv._owner_id(), [e.id for e in entries])
        result_items = []
        for e in entries:
            d = e.to_list_dict()
            counts = read_counts.get(e.id, {})
            d["read_count"] = counts.get("read_count", 0)
            d["last_read"] = counts.get("last_read")
            d.update(hint_scores.get(e.id, {}))
            result_items.append(d)
        page = _paginate(result_items, limit, offset)
        return to_reply(page)
    # Only full mode returns content, so only it counts as a read (#425).
    # Log after re-ranking so we track exactly what's returned.
    _srv._log_reads(entries[:limit], "get_knowledge")
    items = []
    for e in entries:
        d = e.to_dict(history=True)  # the store left it out if it wasn't asked for
        d.update(hint_scores.get(e.id, {}))
        items.append(d)
    page = _paginate(items, limit, offset)
    return to_reply(page)


@_srv.mcp.tool()
@_timed
async def get_suppressions() -> str:
    """Get active alert suppressions with expiry times and escalation settings.
    The briefing already applies suppressions — call this to show the user
    what's currently being suppressed."""
    entries = _srv.store.get_active_suppressions(_srv._owner_id())
    return to_reply([e.to_dict() for e in entries])


# ---------------------------------------------------------------------------
# Write tools
# ---------------------------------------------------------------------------


def _refuse_blank_source(source: str) -> None:
    """The briefing names a problem by its source."""
    if not source.strip():
        _error_response(
            "invalid_parameter",
            "source is blank. Name the system that this is about. Nothing was saved.",
            retryable=False,
            param="source",
            value=source,
        )


@_srv.mcp.tool()
@_timed
async def report_status(
    source: str,
    tags: list[str],
    metrics: dict[str, Any],
    inventory: dict[str, Any] | None = None,
    ttl_sec: int = 120,
) -> str:
    """Report current system status. Called periodically by edge processes.
    If TTL expires without refresh, the source is marked stale in the briefing.
    Each source has one active status entry — new reports replace the previous one."""
    _refuse_blank_source(source)
    data: dict[str, Any] = {"metrics": metrics, "ttl_sec": ttl_sec}
    if inventory:
        data["inventory"] = inventory
    entry = _srv.store.upsert_status(_srv._owner_id(), source, tags, data)
    _srv._generate_embedding(entry)
    return to_reply({"status": "ok", "id": entry.id, "source": source})


@_srv.mcp.tool()
@_timed
async def report_alert(
    source: str,
    tags: list[str],
    alert_id: str,
    level: str,
    alert_type: str,
    message: str,
    details: dict[str, Any] | None = None,
    diagnostics: dict[str, Any] | None = None,
    resolved: bool = False,
    metric: str | None = None,
) -> str:
    """Report an alert or resolve an existing one. Diagnostics should be
    captured at detection time — evidence may be transient. Use resolved=True
    to mark an existing alert as resolved, with the source and alert_id that
    get_alerts returns (not its id). If the reply's action is 'nothing_to_resolve',
    no alert was closed. Alert levels: 'warning', 'critical'.
    Alert types: 'threshold', 'structural', 'baseline'.
    metric: the metric the alert is about (e.g. 'cpu_pct'), so a suppression or a
    learned pattern can name it. Leaving it out of a later report keeps it; "" clears it."""
    if not resolved:  # an old one with a blank source can still be closed
        _refuse_blank_source(source)
    _validate_enum(level, "level", VALID_ALERT_LEVELS)
    _validate_enum(alert_type, "alert_type", VALID_ALERT_TYPES)
    if resolved and _srv.store.get_alert(_srv._owner_id(), source, alert_id) is None:
        return to_reply(_nothing_to_resolve(source, alert_id))
    data: dict[str, Any] = {
        "alert_id": alert_id,
        "level": level,
        "alert_type": alert_type,
        "message": message,
        "resolved": resolved,
    }
    if metric is not None:
        data["metric"] = metric
    if details:
        data["details"] = details
    if diagnostics:
        data["diagnostics"] = diagnostics
    entry = _srv.store.upsert_alert(_srv._owner_id(), source, tags, alert_id, data)
    _srv._generate_embedding(entry)
    action = "resolved" if resolved else "reported"
    return to_reply({"status": "ok", "id": entry.id, "action": action, "alert_id": alert_id})


def _nothing_to_resolve(source: str, alert_id: str) -> dict[str, Any]:
    """Not an error: a monitor may report the end of something it never reported."""
    reply: dict[str, Any] = {
        "status": "ok",
        "action": "nothing_to_resolve",
        "alert_id": alert_id,
        "message": "No alert has this source and alert_id. Nothing was saved or closed.",
    }
    # Without a source, the store would return the alerts of all sources
    alerts = _srv.store.get_active_alerts(_srv._owner_id(), source, limit=11) if source else []
    if not alerts:
        reply["message"] += " This source has no open alerts: get_alerts(mode='list') has all."
    else:
        reply["message"] += " To close one of open_alerts, use its alert_id."
        if len(alerts) > 10:
            reply["message"] += " These are the newest 10: get_alerts has the others."
        reply["open_alerts"] = [
            {
                "alert_id": alert.data.get("alert_id"),
                "level": alert.data.get("level"),
                "message": shorten(alert.data.get("message", ""), 100)[0],
            }
            for alert in alerts[:10]
        ]
    return reply


MAX_LINKS = 50


def _links(related_ids: list[str] | None, entry: Entry | None = None) -> dict[str, Any]:
    """The data field with an entry's links, or nothing if none were given.

    An ID that isn't an entry is refused, because its link would never be found.
    One that `entry`, the entry being changed, already has is kept: it was purged.
    """
    if related_ids is None:
        return {}
    ids = list(dict.fromkeys(related_ids))
    if len(ids) > MAX_LINKS:
        _refuse_links(f"An entry can have {MAX_LINKS} links at most, and this has {len(ids)}.")
    if entry and entry.id in ids:
        _refuse_links("An entry can't be linked to itself.")
    kept = entry.data.get("related_ids", []) if entry else []
    new = [i for i in ids if i not in kept]
    if missing := _srv.store.find_missing_ids(_srv._owner_id(), new):
        shown = ", ".join(repr(i[:100]) for i in missing)
        _refuse_links(f"No entry has this ID: {shown}. Use an entry's id, not its logical_key.")
    return {"related_ids": ids}


def _links_by_key(
    related_ids: list[str] | None, source: str, logical_key: str | None
) -> dict[str, Any]:
    """_links for a save that changes the entry with this logical_key, if there is one."""
    if related_ids is None or not logical_key:
        return _links(related_ids)
    entry = _srv.store.get_entry_by_logical_key(_srv._owner_id(), source, logical_key)
    return _links(related_ids, entry)


def _refuse_links(problem: str) -> NoReturn:
    _error_response(
        "invalid_parameter", f"{problem} Nothing was saved.", retryable=False, param="related_ids"
    )


@_srv.mcp.tool()
@_timed
async def learn_pattern(
    source: str,
    tags: list[str],
    description: str,
    conditions: dict[str, Any] | None = None,
    effect: str | None = None,
    learned_from: str = "conversation",
    language: str | None = None,
    related_ids: list[str] | None = None,
) -> str:
    """Record an if/then operational rule that the alert collator uses for matching.
    Use ONLY when there is a clear condition -> effect relationship:
    e.g., 'When qBittorrent restarts on Fridays, expect high CPU for 10 minutes'.
    The conditions and effect fields decide which alerts the briefing leaves out as
    expected — they are not just metadata, and a pattern that matches too much hides
    real alerts.
    source: the source of the alerts it's about, or "" for every source.
    conditions: name the alert with "alert_id" and/or "metric"; "alert_type" and
    "source" can narrow it further. Every one named must equal the alert's exactly.
    Limit when it applies with "day_of_week" ("friday") and "hour_range" ([2, 6], UTC).
    Other keys, and null or blank values, do nothing and come back in
    ignored_conditions. Example:
    {"alert_id": "qbittorrent_stopped", "day_of_week": "friday"}.
    effect: what to expect. If conditions names neither alert_id nor metric, effect's
    words must match the alert too: it must share two of them, or half. Prefer naming
    the alert.
    NOT for general facts, project notes, or personal knowledge — use remember for those.
    Quick test: does it have a "when X happens, expect Y"? -> learn_pattern. Otherwise -> remember.
    related_ids: ids (not logical_keys) of up to 50 entries this one builds on or
    belongs with. get_related finds them.
    Any agent can write; any agent can read. Knowledge is portable across platforms.

    Returns:
        JSON: {"status": "ok", "id": "<uuid>"}, plus "ignored_conditions": [...]
        if conditions had keys that do nothing.

    If you receive an unstructured error, the failure is in the transport
    or platform layer, not in awareness."""
    links = _links(related_ids)
    day = (conditions or {}).get("day_of_week")
    if day is not None:
        _validate_enum(str(day).lower(), "conditions.day_of_week", WEEKDAYS)
    hours = (conditions or {}).get("hour_range")
    if hours is not None and (not valid_hour_range(hours) or hours[0] == hours[1]):
        _error_response(
            "invalid_parameter",
            "Invalid conditions.hour_range: give two different hours from 0 to 24 in UTC, such as "
            "[2, 6], or [22, 6] for overnight.",
            retryable=False,
            param="conditions.hour_range",
            value=hours,
        )
    now = now_utc()
    _data = {"description": description, "effect": effect}
    text_for_detect = compose_detection_text("pattern", _data)
    resolved_lang = resolve_language(explicit=language, text_for_detection=text_for_detect)
    _check_unsupported_language(text_for_detect, resolved_lang)
    entry = Entry(
        id=make_id(),
        type=EntryType.PATTERN,
        source=source,
        tags=tags,
        created=now,
        expires=None,
        data={
            "description": description,
            "conditions": conditions or {},
            "effect": effect or "",
            "learned_from": learned_from,
            **links,
        },
        language=resolved_lang,
    )
    _srv.store.add(_srv._owner_id(), entry)
    _srv._generate_embedding(entry)
    reply: dict[str, Any] = {"status": "ok", "id": entry.id}
    ignored = sorted(
        k for k, v in (conditions or {}).items() if k not in PATTERN_CONDITIONS or v in (None, "")
    )
    if ignored:
        reply["ignored_conditions"] = ignored
    return to_reply(reply)


# The tool that updates each type of entry by logical_key, for type_mismatch hints.
_UPSERT_TOOL_FOR_TYPE = {"note": "remember", "record": "create_record"}


def _type_mismatch_error(e: EntryTypeMismatchError, source: str, logical_key: str) -> NoReturn:
    """Translate an EntryTypeMismatchError into a structured type_mismatch error."""
    tool = _UPSERT_TOOL_FOR_TYPE.get(e.entry_type)
    hint = f"use {tool} to update it, or" if tool else "use"
    _error_response(
        "type_mismatch",
        (
            f"Entry {source}/{logical_key} is a {e.entry_type}, so a {e.requested_type}"
            f" can't overwrite it; {hint} a different logical_key"
        ),
        retryable=False,
        entry_id=e.entry_id,
        entry_type=e.entry_type,
        requested_type=e.requested_type,
    )


def _unusable_schema_error(e: Exception, schema_ref: str, schema_version: str) -> NoReturn:
    """Translate a SchemaReferenceError into a structured invalid_schema error."""
    _error_response(
        "invalid_schema",
        f"Can't check content against schema {schema_ref}:{schema_version}. {e}"
        " Register a new version of the schema, then save the record with create_record,"
        " naming that schema_version.",
        retryable=False,
        schema_ref=schema_ref,
        schema_version=schema_version,
    )


def _unfinished_check_error(e: Exception, schema_ref: str, schema_version: str) -> NoReturn:
    """Translate a CheckLimitError or ChecksBusyError into a structured error."""
    from mcp_awareness.bounded_check import ChecksBusyError

    logger.warning(
        "Schema check not finished: owner=%r schema=%r version=%r: %s",
        _srv._owner_id(),
        schema_ref,
        schema_version,
        e,
    )
    if isinstance(e, ChecksBusyError):
        _error_response("unavailable", f"{e} Nothing was saved.", retryable=True)
    _error_response(
        "check_limit_exceeded",
        f"{e} Nothing was saved. The schema or the content is too large or complex to"
        " check: make it smaller or simpler. If the server was busy, trying again once"
        " can also work.",
        retryable=False,
        schema_ref=schema_ref,
        schema_version=schema_version,
    )


@_srv.mcp.tool()
@_timed
async def remember(
    source: str,
    tags: list[str],
    description: str,
    content: str | dict[str, Any] | list[Any] | None = None,
    content_type: str = "text/plain",
    learned_from: str = "conversation",
    logical_key: str | None = None,
    language: str | None = None,
    related_ids: list[str] | None = None,
) -> str:
    """Store permanent knowledge — facts that will still be true in 30 days.
    This is the default tool for recording what you learn. Use it for personal facts,
    project notes, design decisions, config snapshots, preferences, or anything
    worth knowing long-term.
    Quick test: still true in 30 days? -> remember. Happening now, will become stale?
    -> add_context. Has a "when X, expect Y" rule? -> learn_pattern.
    description is a short summary; content is the optional payload (text, JSON, etc.).
    content_type is a MIME type (default text/plain). Set learned_from to your platform.
    logical_key is an optional identifier for upsert behavior — if a note with the
    same source + logical_key exists, it will be updated in place (with changelog
    tracking) instead of creating a duplicate. Use for living documents like
    project status notes. If that source + logical_key belongs to another type
    of entry (a record, say), nothing is written and a type_mismatch error
    names the entry and its type.
    related_ids: ids (not logical_keys) of up to 50 entries this one builds on or
    belongs with. get_related finds them.
    An update without related_ids keeps the links; [] removes them.

    Returns:
        JSON: {"status": "ok", "id": "<uuid>"} for normal calls.
        When logical_key is provided, additionally includes
        "action": "created" | "updated" — presence of the field signals
        the upsert path was taken; "updated" means logical_key matched
        an existing entry.

    If you receive an unstructured error, the failure is in the transport
    or platform layer, not in awareness."""
    now = now_utc()
    data: dict[str, Any] = {
        "description": description,
        "learned_from": learned_from,
        **_links_by_key(related_ids, source, logical_key),
    }
    if content is not None:
        # Pydantic may deserialize JSON strings into dicts/lists before our
        # str type hint is checked. Serialize back to ensure content is always a string.
        if not isinstance(content, str):
            content = json_text(content)
        data["content"] = content
        data["content_type"] = content_type
    text_for_detect = compose_detection_text("note", data)
    resolved_lang = resolve_language(explicit=language, text_for_detection=text_for_detect)
    _check_unsupported_language(text_for_detect, resolved_lang)
    entry = Entry(
        id=make_id(),
        type=EntryType.NOTE,
        source=source,
        tags=tags,
        created=now,
        expires=None,
        data=data,
        logical_key=logical_key,
        language=resolved_lang,
    )
    if logical_key:
        try:
            result, created = _srv.store.upsert_by_logical_key(
                _srv._owner_id(), source, logical_key, entry
            )
        except EntryTypeMismatchError as e:
            _type_mismatch_error(e, source, logical_key)
        _srv._generate_embedding(result)
        action = "created" if created else "updated"
        return to_reply({"status": "ok", "id": result.id, "action": action})
    _srv.store.add(_srv._owner_id(), entry)
    _srv._generate_embedding(entry)
    return to_reply({"status": "ok", "id": entry.id})


@_srv.mcp.tool()
@_timed
async def register_schema(
    source: str,
    tags: list[str],
    description: str,
    family: str,
    version: str,
    schema: dict[str, Any],
    learned_from: str = "conversation",
    language: str | None = None,
) -> str:
    """Register a new JSON Schema entry for later use by records.

    Validates the schema body against JSON Schema Draft 2020-12 meta-schema
    on write. The schema must contain everything it refers to: a $ref may only
    point inside it, such as "#/$defs/name". Family + version are combined into
    the entry's logical_key (family:version); each version is a separate
    entry. Schemas are absolutely immutable once registered — to change one, register a new
    version and (if no records reference the old one) delete it.

    Returns:
        JSON: {"status": "ok", "id": "<uuid>", "logical_key": "<family:version>"}

    If you receive an unstructured error, the failure is in the transport
    or platform layer, not in awareness."""
    import psycopg.errors
    from jsonschema import exceptions as jse

    from mcp_awareness.bounded_check import CheckLimitError, ChecksBusyError, check_schema_body
    from mcp_awareness.validation import compose_schema_logical_key

    # Validate inputs
    if not family:
        _error_response(
            "invalid_parameter",
            "family must be a non-empty string",
            retryable=False,
            param="family",
        )
    if not version:
        _error_response(
            "invalid_parameter",
            "version must be a non-empty string",
            retryable=False,
            param="version",
        )

    # Meta-schema validation
    try:
        await check_schema_body(_srv._owner_id(), schema)
    except (CheckLimitError, ChecksBusyError) as e:
        _unfinished_check_error(e, family, version)
    except jse.SchemaError as e:
        _error_response(
            "invalid_schema",
            f"Can't register this schema (JSON Schema Draft 2020-12): {e.message}",
            retryable=False,
        )
    except Exception as e:
        _error_response(
            "validation_error", f"Unexpected schema validation error: {e}", retryable=False
        )

    logical_key = compose_schema_logical_key(family, version)

    now = now_utc()
    data: dict[str, Any] = {
        "family": family,
        "version": version,
        "schema": schema,
        "description": description,
        "learned_from": learned_from,
    }
    text_for_detect = compose_detection_text("schema", data)
    resolved_lang = resolve_language(explicit=language, text_for_detection=text_for_detect)
    _check_unsupported_language(text_for_detect, resolved_lang)

    entry = Entry(
        id=make_id(),
        type=EntryType.SCHEMA,
        source=source,
        tags=tags,
        created=now,
        expires=None,
        data=data,
        logical_key=logical_key,
        language=resolved_lang,
    )

    try:
        _srv.store.add(_srv._owner_id(), entry)
    except psycopg.errors.UniqueViolation:
        # Surface the structured fields promised by the error-code table
        # (design doc §Error codes): logical_key and existing_id. existing_id
        # is best-effort — if the lookup fails for any reason we still return
        # a useful error rather than raising over the original error.
        _existing = _srv.store.find_schema(_srv._owner_id(), logical_key)
        _existing_id = _existing.id if _existing is not None else None
        _error_response(
            "schema_already_exists",
            f"Schema {logical_key} already exists in source {source!r}",
            retryable=False,
            logical_key=logical_key,
            existing_id=_existing_id,
        )

    _srv._generate_embedding(entry)
    return to_reply({"status": "ok", "id": entry.id, "logical_key": logical_key})


@_srv.mcp.tool()
@_timed
async def create_record(
    source: str,
    tags: list[str],
    description: str,
    logical_key: str,
    schema_ref: str,
    schema_version: str,
    content: Any,
    learned_from: str = "conversation",
    language: str | None = None,
    related_ids: list[str] | None = None,
) -> str:
    """Create or upsert a record validated against a registered schema.

    Resolves the target schema by schema_ref + schema_version (prefers
    caller-owned, falls back to _system). Validates content against the
    schema on write; rejects with a structured validation_failed error
    listing every validation error. Upserts on matching (source, logical_key)
    — same logical_key means update in place with changelog. An upsert may
    name a different schema_version: the content is validated against it,
    the record stores it, and the changelog keeps the old one. It can't
    change schema_ref (schema_ref_mismatch error), and it can't overwrite
    another type of entry, such as a note, with the same source + logical_key
    (type_mismatch error).
    related_ids: ids (not logical_keys) of up to 50 entries this one builds on or
    belongs with. get_related finds them.
    An upsert without related_ids keeps the links; [] removes them.

    Returns:
        JSON: {"status": "ok", "id": "<uuid>", "action": "created" | "updated"}

    If you receive an unstructured error, the failure is in the transport
    or platform layer, not in awareness."""
    from mcp_awareness.bounded_check import CheckLimitError, ChecksBusyError, check_record_content
    from mcp_awareness.validation import (
        SchemaDeletedError,
        SchemaReferenceError,
        SchemaRefMismatchError,
        resolve_schema,
    )

    links = _links_by_key(related_ids, source, logical_key)
    resolved = resolve_schema(_srv.store, _srv._owner_id(), schema_ref, schema_version)
    if resolved is None:
        _error_response(
            "schema_not_found",
            f"No schema {schema_ref}:{schema_version} in your namespace or _system",
            retryable=False,
            schema_ref=schema_ref,
            schema_version=schema_version,
            searched_owners=[_srv._owner_id(), "_system"],
        )

    schema_body = resolved.data["schema"]
    try:
        errors = await check_record_content(_srv._owner_id(), schema_body, content)
    except SchemaReferenceError as e:
        _unusable_schema_error(e, schema_ref, schema_version)
    except (CheckLimitError, ChecksBusyError) as e:
        _unfinished_check_error(e, schema_ref, schema_version)
    except Exception as e:
        _error_response(
            "validation_error",
            f"Unexpected content validation error: {e}",
            retryable=False,
        )

    if errors:
        # Detect truncation sentinel (always last item when present)
        truncated = errors[-1].get("truncated") is True
        total_errors = errors[-1]["total_errors"] if truncated else len(errors)
        validation_errors = errors[:-1] if truncated else errors
        vf_extras: dict[str, Any] = {
            "schema_ref": schema_ref,
            "schema_version": schema_version,
            "validation_errors": validation_errors,
        }
        if truncated:
            vf_extras["truncated"] = True
            vf_extras["total_errors"] = total_errors
        _error_response(
            "validation_failed",
            (
                f"Record content does not conform to schema"
                f" {schema_ref}:{schema_version} ({total_errors} errors)"
            ),
            retryable=False,
            **vf_extras,
        )

    now = now_utc()
    data: dict[str, Any] = {
        "schema_ref": schema_ref,
        "schema_version": schema_version,
        "content": content,
        "description": description,
        "learned_from": learned_from,
        **links,
    }
    text_for_detect = compose_detection_text("record", data)
    resolved_lang = resolve_language(explicit=language, text_for_detection=text_for_detect)
    _check_unsupported_language(text_for_detect, resolved_lang)

    entry = Entry(
        id=make_id(),
        type=EntryType.RECORD,
        source=source,
        tags=tags,
        created=now,
        expires=None,
        data=data,
        logical_key=logical_key,
        language=resolved_lang,
    )

    try:
        saved, created = _srv.store.upsert_by_logical_key(
            _srv._owner_id(), source, logical_key, entry, schema_id=resolved.id
        )
    except SchemaDeletedError:
        _error_response(
            "schema_not_found",
            f"Schema {schema_ref}:{schema_version} was deleted while the record was being saved",
            retryable=True,  # it may have been registered again, or exist in _system
            schema_ref=schema_ref,
            schema_version=schema_version,
        )
    except SchemaRefMismatchError as e:
        _error_response(
            "schema_ref_mismatch",
            (
                f"Record {source}/{logical_key} uses schema {e.schema_ref}; an upsert can"
                f" change its schema_version but not its schema_ref"
                f" (requested {e.requested_schema_ref})"
            ),
            retryable=False,
            entry_id=e.entry_id,
            schema_ref=e.schema_ref,
            requested_schema_ref=e.requested_schema_ref,
        )
    except EntryTypeMismatchError as e:
        _type_mismatch_error(e, source, logical_key)
    _srv._generate_embedding(saved)
    action = "created" if created else "updated"
    return to_reply({"status": "ok", "id": saved.id, "action": action})


def _finite_number(text: str) -> float:
    """Parse a JSON number, refusing NaN and infinite ones, which Postgres can't store."""
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"{text} is not a finite number")
    return value


@_srv.mcp.tool()
@_timed
async def update_entry(
    entry_id: str,
    description: str | None = None,
    tags: list[str] | None = None,
    source: str | None = None,
    content: str | dict[str, Any] | list[Any] | None = None,
    content_type: str | None = None,
    language: str | None = None,
    related_ids: list[str] | None = None,
) -> str:
    """Update an existing entry in place, preserving its ID and creation timestamp.
    Works on note, pattern, context, preference, intention and record entries.
    Record content is re-validated against the record's pinned schema. Text is
    stored as text if the schema accepts it, and read as JSON if not.
    content is for notes, patterns, context and records: a preference's value
    is changed with set_preference, not here, and an intention's goal can't be
    changed (change its state with update_intention). Passing content for a
    preference or an intention returns an invalid_parameter error.
    These can't be updated: status, alert, suppression and schema. Report
    status or an alert again; for a suppression, delete_entry it, then
    suppress_alert again (suppress_alert adds a new one and the old stays
    active); for a schema, register a new version.
    Only provided fields are updated — omit fields to leave them unchanged.
    related_ids (ids of up to 50 entries, not logical_keys) replaces all of the
    entry's links to other entries; [] removes them.
    An entry's expiry can't be changed. 'expired' in the reply means that it's over:
    get_knowledge and search still leave the entry out, so save a new one if it's
    current again.
    Changes are tracked in a changelog array within the entry data.
    Use get_knowledge(include_history='true') to see change history (for an
    intention or a record, also pass its entry_type; for an expired one,
    include_expired=true).
    Returns JSON with status. If you receive an unstructured error, the failure
    is in the transport or platform layer, not in awareness."""
    updates: dict[str, Any] = {}
    if description is not None:
        updates["description"] = description
    if tags is not None:
        updates["tags"] = tags
    if source is not None:
        updates["source"] = source
    if content_type is not None:
        updates["content_type"] = content_type
    if language is not None:
        from .language import iso_to_regconfig

        updates["language"] = iso_to_regconfig(language)
    # Content is normalized below once the entry type is known: RECORD entries
    # keep native JSON shape (dict/list/primitive) so the wire shape matches the
    # create path; other knowledge types stringify non-string content as before.
    if content is None and related_ids is None and not updates:
        _error_response(
            "invalid_parameter",
            "No fields to update — provide at least one of: "
            "description, tags, source, content, content_type, language, related_ids",
            retryable=False,
            param="content",
        )
    # --- New: type-specific branching for schema and record entries ---
    from mcp_awareness.bounded_check import CheckLimitError, ChecksBusyError, check_record_content
    from mcp_awareness.schema import EntryType as _EntryType
    from mcp_awareness.validation import (
        SchemaReferenceError,
        SchemaVersionChangedError,
        resolve_schema,
    )

    _checked_version: str | None = None  # the schema version a record's new content fits
    _existing = _srv.store.get_entry_by_id(_srv._owner_id(), entry_id, history=False)
    updates |= _links(related_ids, _existing)
    if _existing is not None:
        if _existing.type == _EntryType.SCHEMA:
            _error_response(
                "schema_immutable",
                "Schemas cannot be updated. Register a new version instead.",
                retryable=False,
            )
        if _existing.type == _EntryType.PREFERENCE and content is not None:
            _error_response(
                "invalid_parameter",
                "A preference has no content; its value is in 'value'.",
                retryable=False,
                param="content",
                suggestion=(
                    "Use set_preference(key, value, scope) to change a preference's value."
                ),
            )
        if _existing.type == _EntryType.INTENTION and content is not None:
            _error_response(
                "invalid_parameter",
                "An intention has no content; its text is its 'goal', which can't be changed.",
                retryable=False,
                param="content",
                suggestion=(
                    "Use update_intention(entry_id, state) to change an intention's state,"
                    " or remind to create a new intention with a different goal."
                ),
            )
        if _existing.type == _EntryType.RECORD and content is not None:
            _schema_ref = _existing.data["schema_ref"]
            _schema_version = _existing.data["schema_version"]
            _resolved = resolve_schema(_srv.store, _srv._owner_id(), _schema_ref, _schema_version)
            if _resolved is None:
                _error_response(
                    "schema_not_found",
                    f"Cannot re-validate: schema {_schema_ref}:{_schema_version} not found",
                    retryable=False,
                    schema_ref=_schema_ref,
                    schema_version=_schema_version,
                    searched_owners=[_srv._owner_id(), "_system"],
                )
            _schema_body = _resolved.data["schema"]
            _content_to_validate: Any = content
            try:
                _errors = await check_record_content(_srv._owner_id(), _schema_body, content)
                if _errors and isinstance(content, str):
                    # The schema doesn't take this text; a client may have sent JSON as text.
                    with contextlib.suppress(ValueError, RecursionError):
                        _parsed = json.loads(
                            content, parse_constant=_finite_number, parse_float=_finite_number
                        )
                        _parsed_errors = await check_record_content(
                            _srv._owner_id(), _schema_body, _parsed
                        )
                        # Report the errors of whichever reading has the type the schema wants.
                        if not any(
                            e.get("validator") == "type" and e["path"] == "$"
                            for e in _parsed_errors
                        ):
                            _content_to_validate, _errors = _parsed, _parsed_errors
            except SchemaReferenceError as e:
                _unusable_schema_error(e, _schema_ref, _schema_version)
            except (CheckLimitError, ChecksBusyError) as e:
                _unfinished_check_error(e, _schema_ref, _schema_version)
            except Exception as e:
                _error_response(
                    "validation_error",
                    f"Unexpected content validation error: {e}",
                    retryable=False,
                )
            if _errors:
                _truncated = _errors[-1].get("truncated") is True
                _total_errors = _errors[-1]["total_errors"] if _truncated else len(_errors)
                _validation_errors = _errors[:-1] if _truncated else _errors
                _vf_extras: dict[str, Any] = {
                    "schema_ref": _schema_ref,
                    "schema_version": _schema_version,
                    "validation_errors": _validation_errors,
                }
                if _truncated:
                    _vf_extras["truncated"] = True
                    _vf_extras["total_errors"] = _total_errors
                _error_response(
                    "validation_failed",
                    (
                        f"Record content does not conform to schema"
                        f" {_schema_ref}:{_schema_version} ({_total_errors} errors)"
                    ),
                    retryable=False,
                    **_vf_extras,
                )
            # RECORD content is stored as native JSON to match the create path.
            updates["content"] = _content_to_validate
            _checked_version = _schema_version
    # --- end branching ---
    if content is not None and "content" not in updates:
        # Non-record types (note/pattern/context) persist
        # content as a string; stringify non-string payloads for consistency.
        updates["content"] = content if isinstance(content, str) else json_text(content)
    try:
        result = _srv.store.update_entry(_srv._owner_id(), entry_id, updates, _checked_version)
    except SchemaVersionChangedError as e:
        # create_record moved the record while its new content was being checked.
        _error_response(
            "conflict",
            f"Record {entry_id} moved to schema {e.schema_ref}:{e.schema_version} while its new"
            " content was being checked. Nothing was saved. Read it again, then retry.",
            retryable=True,
            entry_id=entry_id,
        )
    if result is None:
        _error_response(
            "not_found",
            f"Entry not found or type is immutable (status/alert/suppression): '{entry_id}'",
            retryable=False,
            param="entry_id",
            value=entry_id,
        )
    _srv._generate_embedding(result)
    reply = {
        "status": "ok",
        "id": result.id,
        "updated": to_iso(result.updated) if result.updated else None,
    }
    if result.is_expired():
        reply["expired"] = to_iso(result.expires)
    return to_reply(reply)


@_srv.mcp.tool()
@_timed
async def get_stats(since: str | None = None) -> str:
    """Get summary statistics: entry counts by type, list of sources, total count.
    The counts include expired entries, which get_knowledge and search leave out.
    Call before get_knowledge to decide whether to pull everything or filter.
    schemas lists each registered schema (family and version, including shared
    built-in ones) with its record_count: how many of your records use it. A schema
    deleted while records still used it stays listed. Get those
    records with get_knowledge(entry_type='record'); each names its schema_ref
    (the family) and schema_version.
    Also returns tool_calls: how often each tool was called, with calls in
    mode='list' and full calls counted separately ('other' counts tools that
    have no mode), and callers: how many calls each agent or app made (null: not
    known). since: ISO 8601 timestamp to count tool calls from
    (default: the last 30 days; calls are kept for 90 days).
    This tool always returns structured JSON. If you receive an unstructured
    error, the failure is in the transport or platform layer, not in awareness."""
    since_dt = _validate_timestamp(since, "since") or now_utc() - timedelta(days=30)
    owner_id = _srv._owner_id()
    stats = _srv.store.get_stats(owner_id)
    stats["tool_calls"] = {
        "since": to_iso(since_dt),
        "tools": _srv.store.get_tool_call_counts(owner_id, since_dt),
        "callers": _srv.store.get_caller_counts(owner_id, since_dt),
    }
    return to_reply(stats)


@_srv.mcp.tool()
@_timed
async def get_tags() -> str:
    """Get all tags in use with usage counts, sorted by count descending.
    The counts include expired entries, which get_knowledge and search leave out.
    Use this to discover existing tags before creating new ones — prevents
    tag drift (e.g., 'infrastructure' vs 'infra'). This tool always returns
    structured JSON. If you receive an unstructured error, the failure is in
    the transport or platform layer, not in awareness."""
    return to_reply(_srv.store.get_tags(_srv._owner_id()))


@_srv.mcp.tool()
@_timed
async def suppress_alert(
    source: str | None = None,
    tags: list[str] | None = None,
    metric: str | None = None,
    level: str = "warning",
    duration_minutes: int = 60,
    escalation_override: bool = True,
    reason: str = "",
    everything: bool = False,
) -> str:
    """Suppress alerts. Structured, time-limited, with escalation override.
    Not a plain-text memory edit — survives across agent platforms.
    Use this when the user says things like 'stop bugging me about disk I/O'.
    Name what to suppress with source, tags or metric. If you give several, an alert
    has to fit each. For tags, one is enough, and it can also be a word in the
    alert's id, message or metric: a short or common one hides too much.
    everything: true hides alerts from every source. Only if the user asks for
    that, as in 'no alerts tonight', and without source, tags or metric.
    Escalation override means critical alerts still break through, unless level is
    critical. All active suppressions count, so adding a narrower one doesn't bring
    alerts back: delete_entry the old one (get_suppressions has its id)."""
    _validate_enum(level, "level", VALID_ALERT_LEVELS)
    if duration_minutes < 1:
        _error_response(
            "invalid_parameter",
            "duration_minutes must be at least 1",
            retryable=False,
            param="duration_minutes",
            value=duration_minutes,
        )
    # Blank ones don't count. The others stay as given: alerts are matched exactly.
    source = source if source and source.strip() else ""
    metric = metric if metric and metric.strip() else None
    tags = tags or []
    if not all(tag.strip() for tag in tags):  # a blank one would match every alert
        _error_response(
            "invalid_parameter",
            "A tag is blank. Nothing was suppressed.",
            retryable=False,
            param="tags",
            value=tags,
        )
    if everything == bool(source or tags or metric):
        _error_response(
            "invalid_parameter",
            (
                "everything=true can't be combined with source, tags or metric."
                if everything
                else "Name what to suppress: give source, tags or metric. To hide alerts from"
                " every source, which the user has to ask for, set everything=true."
            )
            + " Nothing was suppressed.",
            retryable=False,
        )
    now = now_utc()
    expires = now + timedelta(minutes=duration_minutes)
    entry = Entry(
        id=make_id(),
        type=EntryType.SUPPRESSION,
        source=source,
        tags=tags,
        created=now,
        expires=expires,
        data={
            "metric": metric,
            "suppress_level": level,
            "escalation_override": escalation_override,
            "reason": reason,
        },
    )
    _srv.store.add(_srv._owner_id(), entry)
    return to_reply({"status": "ok", "id": entry.id, "expires": to_iso(expires)})


@_srv.mcp.tool()
@_timed
async def add_context(
    source: str,
    tags: list[str],
    description: str,
    expires_days: int = 30,
    learned_from: str = "conversation",
    language: str | None = None,
    related_ids: list[str] | None = None,
) -> str:
    """Record something happening now that will become stale — auto-expires
    after the specified duration (default 30 days).
    Use for current events, milestones, temporary states, or anything with
    a natural shelf life: 'sdb replaced, RAID rebuilding', 'PR #45 merged',
    'Alice moving this week', 'construction on Ashland through April'.
    Quick test: still true in 30 days? -> remember instead. Happening now,
    will become stale? -> add_context. Any agent on any platform can read this.
    Set learned_from to your platform.
    related_ids: ids (not logical_keys) of up to 50 entries this one builds on or
    belongs with. get_related finds them."""
    links = _links(related_ids)
    if expires_days < 1:
        _error_response(
            "invalid_parameter",
            "expires_days must be at least 1",
            retryable=False,
            param="expires_days",
            value=expires_days,
        )
    now = now_utc()
    expires = now + timedelta(days=expires_days)
    text_for_detect = compose_detection_text("context", {"description": description})
    resolved_lang = resolve_language(explicit=language, text_for_detection=text_for_detect)
    _check_unsupported_language(text_for_detect, resolved_lang)
    entry = Entry(
        id=make_id(),
        type=EntryType.CONTEXT,
        source=source,
        tags=tags,
        created=now,
        expires=expires,
        data={"description": description, "learned_from": learned_from, **links},
        language=resolved_lang,
    )
    _srv.store.add(_srv._owner_id(), entry)
    _srv._generate_embedding(entry)
    return to_reply({"status": "ok", "id": entry.id, "expires": to_iso(expires)})


@_srv.mcp.tool()
@_timed
async def set_preference(
    key: str,
    value: str,
    scope: str = "global",
    learned_from: str = "conversation",
) -> str:
    """Set a presentation preference. Portable across agent platforms.
    Use this for preferences like alert_verbosity='one_sentence_warnings'
    or check_frequency='first_turn_only'. These are portable —
    any agent on any platform reads the same preferences.
    Set learned_from to your platform.

    Returns:
        JSON: {"status": "ok", "id": "<uuid>", "key": "<key>", "scope": "<scope>"}
        key + scope form the compound upsert handle and are retained so
        callers can confirm which preference was acted on. The stored
        value is not echoed back."""
    entry = _srv.store.upsert_preference(
        _srv._owner_id(),
        key=key,
        scope=scope,
        tags=[],
        data={"key": key, "value": value, "scope": scope, "learned_from": learned_from},
    )
    _srv._generate_embedding(entry)
    return to_reply({"status": "ok", "id": entry.id, "key": key, "scope": scope})


@_srv.mcp.tool()
@_timed
async def delete_entry(
    source: str | None = None,
    entry_type: str | None = None,
    entry_id: str | None = None,
    tags: list[str] | None = None,
    confirm: bool = False,
) -> str:
    """Soft-delete entries (moves to trash, recoverable for 30 days). Two modes:
    - By entry_id: trash a single specific entry (no confirm needed). Takes no filters.
    - By tags, source or both, and entry_type if given: trash all entries matching
      ALL of them. Source alone trashes EVERYTHING from that source.
    For bulk deletes, set confirm=True. Without it, a dry-run count
    is returned so the user can verify before committing.
    Use when the user says 'forget that', 'delete the pattern about X',
    or 'remove everything about Y'. If the user turned on auto_cleanup, trashed
    entries are removed for good after 30 days.
    Returns JSON with status and count. If you receive an unstructured
    error, the failure is in the transport or platform layer, not in awareness."""
    filters = {"source": source, "entry_type": entry_type, "tags": tags}
    if entry_id:
        if given := [name for name, value in filters.items() if value]:
            _error_response(
                "invalid_parameter",
                f"entry_id names one entry, so leave out: {', '.join(given)}. Nothing was deleted.",
                retryable=False,
            )
        from mcp_awareness.schema import EntryType
        from mcp_awareness.validation import SchemaInUseError

        _candidate = _srv.store.get_entry_by_id(_srv._owner_id(), entry_id, history=False)
        if (
            _candidate is not None
            and _candidate.type == EntryType.SCHEMA
            and _candidate.logical_key is not None
        ):
            try:
                _srv.store.soft_delete_schema(_srv._owner_id(), entry_id, _candidate.logical_key)
            except SchemaInUseError as e:
                _error_response(
                    "schema_in_use",
                    f"Cannot delete schema {_candidate.logical_key}:"
                    f" {e.total_count} record(s) reference it",
                    retryable=False,
                    referencing_records=e.referencing_records,
                    total_count=e.total_count,
                )
        else:
            _srv.store.soft_delete_by_id(_srv._owner_id(), entry_id)
        return to_reply(
            {
                "status": "acknowledged",
                "entry_id": entry_id,
                "recoverable_days": 30,
                "note": "If the entry was not found, no action was taken.",
            }
        )
    # Skipping an empty one would delete more than was asked for.
    blank = [n for n, v in {"entry_id": entry_id, **filters}.items() if v is not None and not v]
    if blank:
        _error_response(
            "invalid_parameter",
            f"Empty: {', '.join(blank)}. Give a value or leave it out. Nothing was deleted.",
            retryable=False,
        )
    et = _parse_entry_type(entry_type)
    if tags:
        shown = {"tags": tags, "source": source, "entry_type": entry_type}
        # NOTE: bulk-delete by tags does NOT check whether a schema is in use;
        # a schema referenced by live records can be soft-deleted here, unlike the
        # single-id path above. Tracked as a follow-up — see issue #288.
        if not confirm:
            matching = _srv.store.get_entries(
                _srv._owner_id(), entry_type=et, source=source, tags=tags
            )
            return to_reply(
                {
                    "status": "dry_run",
                    "would_trash": len(matching),
                    **shown,
                    "message": "Set confirm=True to move to trash. Show the user this count first.",
                }
            )
        count = _srv.store.soft_delete_by_tags(_srv._owner_id(), tags, source, et)
        return to_reply(
            {
                "status": "ok",
                "trashed": count,
                **shown,
                "recoverable_days": 30,
            }
        )
    if not source:
        _error_response(
            "invalid_parameter",
            "Provide entry_id, tags, or source",
            retryable=False,
        )
    # NOTE: bulk-delete by source (± entry_type) does NOT check
    # whether a schema is in use; schemas referenced by live records can still be
    # soft-deleted here, unlike the single-id path above. Tracked by issue #288.
    if not confirm:
        entries = _srv.store.get_entries(_srv._owner_id(), entry_type=et, source=source)
        return to_reply(
            {
                "status": "dry_run",
                "would_trash": len(entries),
                "source": source,
                "entry_type": entry_type,
                "message": "Set confirm=True to move to trash. Show the user this count first.",
            }
        )
    count = _srv.store.soft_delete_by_source(_srv._owner_id(), source, et)
    return to_reply(
        {
            "status": "ok",
            "trashed": count,
            "source": source,
            "entry_type": entry_type,
            "recoverable_days": 30,
        }
    )


# The most entries a reply of restore_entry names in each list.
_RESTORED_NAMED = 50


def _why_not_restored(entry: NotRestored) -> dict[str, Any]:
    """Says why an entry stays in the trash, and what to do about it."""
    why: dict[str, Any] = {"entry_id": entry.entry_id, "code": entry.reason}
    if entry.reason == "logical_key_in_use":
        why["message"] = (
            "Another entry has its source and logical_key now."
            " To get this one back, delete the other one first, then restore this one by its"
            " entry_id. Ask the user which to keep."
        )
        why["live_entry_id"] = entry.other_id
    elif entry.reason == "replaced":
        why["message"] = (
            "The same alert was reported again, or the same preference set again, and there"
            " can be only one. To get this one back, delete the other one first, then restore"
            " this one by its entry_id."
        )
        why["live_entry_id"] = entry.other_id
    elif entry.reason == "schema_not_found":
        why["message"] = f"Its schema {entry.schema} was deleted. " + (
            "Restore the schema first."
            if entry.other_id
            else "Register the schema again first, with register_schema."
        )
        why["schema_entry_id"] = entry.other_id
    else:
        why["message"] = "This suppression has ended. To hide the alerts again, use suppress_alert."
    return why


@_srv.mcp.tool()
@_timed
async def restore_entry(
    entry_id: str | None = None,
    tags: list[str] | None = None,
) -> str:
    """Restore soft-deleted entries from the trash. Two modes:
    - By entry_id: restore a single specific entry.
    - By tags: restore all trashed entries matching ALL given tags (AND logic).
    Call get_deleted first to see what's in the trash.
    A restored entry stays for good, unless it had an expiry date of its own: the
    'expires' in get_deleted is when it can leave the trash, and doesn't count anymore.
    An entry whose own expiry date has passed comes back without one: 'expiry_removed'
    names it. An entry stays in the trash if its logical_key was used again, if the
    same alert or preference exists again, if it's a record whose schema was deleted,
    or if it's a suppression that has ended. By entry_id that's an error; by tags
    the others are restored, and 'not_restored' says which ones weren't, and why."""
    if entry_id is not None and tags:
        _error_response(
            "invalid_parameter",
            "Give entry_id or tags, not both. Nothing was restored.",
            retryable=False,
        )
    if entry_id:
        restored = _srv.store.restore_by_id(_srv._owner_id(), entry_id)
        if restored.not_restored:
            why = _why_not_restored(restored.not_restored[0])
            _error_response(
                why.pop("code"),
                why.pop("message") + " Nothing was restored.",
                retryable=False,
                **why,
            )
        reply: dict[str, Any] = {
            "status": "ok" if restored.ids else "not_found",
            "restored": len(restored.ids),
            "entry_id": entry_id,
        }
    elif tags:
        restored = _srv.store.restore_by_tags(_srv._owner_id(), tags)
        reply = {"status": "ok", "restored": len(restored.ids), "tags": tags}
        if restored.not_restored:
            reply["not_restored_count"] = len(restored.not_restored)
            reply["not_restored"] = [
                _why_not_restored(entry) for entry in restored.not_restored[:_RESTORED_NAMED]
            ]
    else:
        _error_response("invalid_parameter", "Provide entry_id or tags", retryable=False)
    if restored.expiry_removed:
        reply["expiry_removed_count"] = len(restored.expiry_removed)
        reply["expiry_removed"] = restored.expiry_removed[:_RESTORED_NAMED]
    return to_reply(reply)


@_srv.mcp.tool()
@_timed
async def get_deleted(
    since: str | None = None,
    mode: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
    include_history: str | None = None,
) -> str:
    """List all entries in the trash (soft-deleted, recoverable).
    Returns entries with their IDs so they can be restored via restore_entry.
    If the user turned on auto_cleanup, they're removed for good after 30 days.
    since: ISO 8601 timestamp — only return entries deleted after this time.
    mode: omit for full entries, 'list' for metadata only. In the list, an
        intention's long goal is shortened (`goal_cut`); full entries have all of it.
    include_history: 'true' to include each entry's change history in full entries;
        omit or 'false' to leave it out.
    Use limit/offset for pagination, at most 200 entries at once."""
    if include_history is not None:
        _validate_enum(include_history, "include_history", {"true", "false"})
    pv = _validate_pagination(limit, offset)
    if isinstance(pv, str):
        _error_response(
            "invalid_parameter",
            pv,
            retryable=False,
            param="limit" if "limit" in pv else "offset",
            value=limit if "limit" in pv else offset,
        )
    limit, offset = pv
    assert limit is not None  # _validate_pagination guarantees a default
    since_dt = _validate_timestamp(since, "since")
    history = include_history == "true" and mode != "list"
    entries = _srv.store.get_deleted(
        _srv._owner_id(), since=since_dt, limit=limit + 1, offset=offset, history=history
    )
    if mode == "list":
        page = _paginate([e.to_list_dict() for e in entries], limit, offset)
    else:
        page = _paginate([e.to_dict(history=history) for e in entries], limit, offset)
    return to_reply(page)


# ---------------------------------------------------------------------------
# Read / action tracking tools
# ---------------------------------------------------------------------------


@_srv.mcp.tool()
@_timed
async def acted_on(
    entry_id: str,
    action: str,
    platform: str | None = None,
    detail: str | None = None,
    tags: list[str] | None = None,
) -> str:
    """Record that you took a concrete action because of an awareness entry.
    Call this when you use an entry to do something: implement a feature,
    create an issue, answer a question, make a decision.
    entry_id: the entry that motivated the action.
    action: what you did (e.g., 'created GitHub issue #24', 'used for context').
    platform: your platform name (e.g., 'claude-code', 'claude.ai').
    detail: optional structured reference (PR URL, issue number, etc.).
    tags: optional — defaults to copying tags from the referenced entry.

    Returns:
        JSON: {"status": "ok", "id": "<action_record_id>",
               "entry_id": "<source_entry_id>", "action": "<action_label>",
               "timestamp": "<iso8601>"}
        action is the caller-supplied effect label (the substance of the
        action record, not echoed payload). entry_id is retained as the
        primary handle linking the action back to its source entry.

    If you receive an unstructured error, the failure is in the transport
    or platform layer, not in awareness."""
    result = _srv.store.log_action(
        _srv._owner_id(),
        entry_id=entry_id,
        action=action,
        platform=platform,
        detail=detail,
        tags=tags,
    )
    if result.get("status") == "error":
        return to_reply(result)
    return to_reply(
        {
            "status": "ok",
            "id": result["id"],
            "entry_id": result["entry_id"],
            "action": result["action"],
            "timestamp": result["timestamp"],
        }
    )


def _limit_or_default(limit: int | None) -> int:
    """For tools without offset: no upper limit, because has_more couldn't be followed."""
    if limit is None:
        return DEFAULT_QUERY_LIMIT
    if limit < 0:
        _error_response(
            "invalid_parameter",
            "limit must be non-negative",
            retryable=False,
            param="limit",
            value=limit,
        )
    return limit


@_srv.mcp.tool()
@_timed
async def get_reads(
    entry_id: str | None = None,
    since: str | None = None,
    platform: str | None = None,
    limit: int | None = None,
) -> str:
    """Get read history for entries. Shows which entries have been accessed,
    when, and by which tool. Use to investigate consumption patterns or
    verify that knowledge is being used. Only calls that return full entries
    are logged; mode='list' calls aren't, and neither is the same agent reading
    the same entry again within an hour. Single reads are kept for 7 days; an
    entry's read_count and last_read (mode='list') stay.
    platform: who read it, as the server knows it from the sign-in: the agent
    whose key was used, or the app the user signed in with.
    All params optional. No params = recent reads across all entries.
    This tool always returns structured JSON."""
    limit = _limit_or_default(limit)
    since_dt = _validate_timestamp(since, "since")
    reads = _srv.store.get_reads(
        _srv._owner_id(), entry_id=entry_id, since=since_dt, platform=platform, limit=limit + 1
    )
    page = _paginate(reads, limit, None)
    return to_reply(page)


@_srv.mcp.tool()
@_timed
async def get_actions(
    entry_id: str | None = None,
    since: str | None = None,
    platform: str | None = None,
    tags: list[str] | None = None,
    limit: int | None = None,
) -> str:
    """Get action history — what agents did because of awareness entries.
    The audit trail for knowledge-to-action causality.
    Filter by entry_id, time, platform, or tags.
    This tool always returns structured JSON."""
    limit = _limit_or_default(limit)
    since_dt = _validate_timestamp(since, "since")
    actions = _srv.store.get_actions(
        _srv._owner_id(),
        entry_id=entry_id,
        since=since_dt,
        platform=platform,
        tags=tags,
        limit=limit + 1,
    )
    page = _paginate(actions, limit, None)
    return to_reply(page)


@_srv.mcp.tool()
@_timed
async def get_unread(since: str | None = None, limit: int | None = None) -> str:
    """Get entries with zero reads — cleanup candidates and dead knowledge.
    Expired entries are included: 'expires' says when.
    Only calls that return full entries count as reads, so an entry that is
    only ever scanned with mode='list' is unread.
    An agent's repeated read of an entry within an hour isn't logged, so an entry
    read minutes ago can look unread if since is less than an hour or two back.
    since: optional — only consider reads after this timestamp, so
    'unread in the last 30 days' is possible even if something was read
    6 months ago.
    limit: max entries to return (default 100, at most 200). has_more says if there
    are more; they come up once you've read or deleted these.
    Returns entry metadata (list mode format).
    This tool always returns structured JSON."""
    limit = _limit_or_default(limit)
    limit = min(limit, MAX_QUERY_LIMIT)
    since_dt = _validate_timestamp(since, "since")
    entries = _srv.store.get_unread(_srv._owner_id(), since=since_dt, limit=limit + 1)
    page = _paginate([e.to_list_dict() for e in entries], limit, None)
    return to_reply(page)


@_srv.mcp.tool()
@_timed
async def get_activity(
    since: str | None = None,
    platform: str | None = None,
    limit: int | None = None,
) -> str:
    """Get combined read + action activity feed, chronologically.
    Shows all engagement with the store — reads and actions interleaved.
    Only calls that return full entries are logged as reads, an agent's repeated
    reads of an entry once an hour. Reads are kept for 7 days.
    Useful for inter-agent coordination ('what did other agents access?')
    and auditing.
    This tool always returns structured JSON."""
    limit = _limit_or_default(limit)
    since_dt = _validate_timestamp(since, "since")
    activity = _srv.store.get_activity(
        _srv._owner_id(), since=since_dt, platform=platform, limit=limit + 1
    )
    page = _paginate(activity, limit, None)
    return to_reply(page)


# ---------------------------------------------------------------------------
# Intention tools
# ---------------------------------------------------------------------------


@_srv.mcp.tool()
@_timed
async def remind(
    goal: str,
    source: str,
    tags: list[str],
    deliver_at: str | None = None,
    constraints: str | None = None,
    urgency: str = "normal",
    recurrence: str | None = None,
    learned_from: str = "conversation",
    language: str | None = None,
    related_ids: list[str] | None = None,
) -> str:
    """Create a todo, reminder, or planned action — anything the user intends to do.
    Use this for tasks, errands, goals, follow-ups, and scheduled work. Intentions
    have a lifecycle: pending -> fired -> active -> completed/snoozed/cancelled.
    goal: what needs to happen (e.g., 'pick up milk', 'review PR #47', 'call dentist').
    deliver_at: ISO 8601 timestamp — when to surface this. Three modes:
      • Future ISO  → auto-fires when that time passes (next briefing call after the
        deadline transitions pending -> fired and surfaces it).
      • Current/past ISO  → auto-fires on the very next briefing call. Use this for
        self-handoffs and any "I want this surfaced now" case — it's the single-step
        path; no follow-up update_intention call required. Tag a handoff to an agent
        "handoff", so that many of them don't crowd the user's reminders out of the
        briefing.
      • Omitted (None)  → open-ended todo. Stays pending until an agent explicitly
        transitions it via update_intention(state='fired') (or 'active'/'completed'
        /'cancelled'/'snoozed') when ready to act.
    `get_briefing` is the trigger that both fires due intentions and surfaces
    fired ones. It shows the first 100 characters of a goal, so start with what it's
    about. get_intentions(entry_id=...) returns all of it.
    constraints: optional preferences or requirements (e.g., 'organic, budget-conscious').
    urgency: 'low', 'normal', or 'high'. High-urgency intentions surface more prominently.
    recurrence: reserved for future use. Currently only one-shot intentions are supported.
    related_ids: ids (not logical_keys) of up to 50 entries this one builds on or
    belongs with. get_related finds them.
    This tool always returns structured JSON."""
    _validate_enum(urgency, "urgency", VALID_URGENCY)
    now = now_utc()
    deliver_at_dt = _validate_timestamp(deliver_at, "deliver_at")
    text_for_detect = compose_detection_text("intention", {"goal": goal})
    resolved_lang = resolve_language(explicit=language, text_for_detection=text_for_detect)
    _check_unsupported_language(text_for_detect, resolved_lang)
    entry = Entry(
        id=make_id(),
        type=EntryType.INTENTION,
        source=source,
        tags=tags,
        created=now,
        expires=None,
        data={
            "goal": goal,
            "state": "pending",
            "deliver_at": to_iso(deliver_at_dt) if deliver_at_dt else None,
            "constraints": constraints,
            "urgency": urgency,
            "recurrence": recurrence,
            "learned_from": learned_from,
            **_links(related_ids),
        },
        language=resolved_lang,
    )
    _srv.store.add(_srv._owner_id(), entry)
    _srv._generate_embedding(entry)
    return to_reply({"status": "ok", "id": entry.id, "state": "pending"})


@_srv.mcp.tool()
@_timed
async def get_intentions(
    state: str | None = None,
    source: str | None = None,
    tags: list[str] | None = None,
    mode: str | None = None,
    limit: int | None = None,
    entry_id: str | None = None,
    offset: int | None = None,
) -> str:
    """Get intentions, optionally filtered by state, source, tags, or ID.
    Valid states: 'pending', 'fired', 'active', 'completed', 'snoozed', 'cancelled'.
    `get_briefing` lists up to 5 fired intentions, with long goals shortened.
    entry_id: only this intention, to read its whole goal. Use the other filters
    for other states ('active', 'pending', 'snoozed') or a source or tags.
    Pending intentions without `deliver_at` are not auto-fired by `get_briefing` —
    surface them via state='pending' when you want to act on the open-ended backlog.
    mode: omit for full entries, 'list' for metadata only, with long goals
    shortened (`goal_cut`). For earlier states, use
    get_knowledge(entry_type='intention', include_history='true').
    Use limit/offset for pagination (e.g., limit=10, offset=0 for first page).
    A page has at most 200 entries; has_more says if there are more.
    This tool always returns structured JSON."""
    pv = _validate_pagination(limit, offset)
    if isinstance(pv, str):
        _error_response(
            "invalid_parameter",
            pv,
            retryable=False,
            param="limit" if "limit" in pv else "offset",
            value=limit if "limit" in pv else offset,
        )
    limit, offset = pv
    assert limit is not None  # _validate_pagination guarantees a default
    entries = _srv.store.get_intentions(
        _srv._owner_id(),
        state=state,
        source=source,
        tags=tags,
        limit=limit + 1,
        entry_id=entry_id,
        offset=offset,
    )
    if mode == "list":
        page = _paginate([e.to_list_dict() for e in entries], limit, offset)
    else:
        page = _paginate([e.to_dict() for e in entries], limit, offset)
    return to_reply(page)


@_srv.mcp.tool()
@_timed
async def update_intention(
    entry_id: str,
    state: str,
    reason: str | None = None,
) -> str:
    """Transition an intention to a new state.
    Valid states: 'fired', 'active', 'completed', 'snoozed', 'cancelled'.
    reason: optional explanation (e.g., 'completed at Mariano\\'s', 'not today').
    Use 'active' when you've started working on it, 'completed' when done,
    'snoozed' to defer, 'cancelled' to permanently dismiss.

    Returns:
        JSON: {"status": "ok", "id": "<entry_id>"}
        id is the caller-supplied entry_id, retained as the lookup handle
        (not a server-generated id). The new state is not echoed back —
        the caller already knows what they sent, and validation errors
        surface as structured errors before the store is touched."""
    from .schema import INTENTION_STATES

    _validate_enum(state, "state", INTENTION_STATES)
    result = _srv.store.update_intention_state(_srv._owner_id(), entry_id, state, reason)
    if result is None:
        _error_response(
            "not_found",
            "Intention not found",
            retryable=False,
            param="entry_id",
            value=entry_id,
        )
    return to_reply({"status": "ok", "id": entry_id})


# How long a search waits for its query to be embedded. Long enough for Ollama to
# load the model, and it covers name lookups, which have no timeout of their own.
QUERY_EMBEDDING_TIMEOUT = 10.0
# After a search finds the provider unavailable, how long later searches skip it
# instead of each waiting to find out. Any embedding that works ends it early.
QUERY_EMBEDDING_RETRY = 30.0
# Their own threads, so that neither waits behind the other or behind sign-ins,
# which use the default executor.
_query_pool = concurrent.futures.ThreadPoolExecutor(4, thread_name_prefix="query-embed")
_backfill_pool = concurrent.futures.ThreadPoolExecutor(2, thread_name_prefix="backfill")
_T = TypeVar("_T")
# Fewer than the store's database connections, so searches can't use them all.
_search_pool = concurrent.futures.ThreadPoolExecutor(4, thread_name_prefix="search")
_backfills_running: set[str] = set()  # owners with a backfill running, under _index_lock
BACKFILL_MAX_LIMIT = 500


def _embed_query_blocking(
    provider: EmbeddingProvider, query: str, abandoned: threading.Event
) -> list[float] | None:
    """Embed a search query, or return None (and log why) if the result is unusable.

    Raises ConnectionError if the provider is unavailable. Once the search has
    stopped waiting (`abandoned`), a failure is only logged at DEBUG.
    """
    if not provider.is_available():
        raise ConnectionError(f"{provider.model_name} is unavailable")
    try:
        vector = provider.embed([query])[0]
        if len(vector) == provider.dimensions and has_usable_length(vector):
            _srv._embedding_recovered()
            return vector
        if len(vector) == provider.dimensions:
            problem = "its values are all zero, not finite, or too large or small to compare"
        else:
            problem = (
                f"{len(vector)} values; AWARENESS_EMBEDDING_DIMENSIONS is {provider.dimensions}"
            )
        logger.warning("Query embedding is unusable (%s); searching by words only", problem)
    except Exception:
        if abandoned.is_set():
            logger.debug("Query embedding failed after its search gave up", exc_info=True)
        else:
            logger.warning("Query embedding failed; searching by words only", exc_info=True)
    return None


class _QueryEmbedding(NamedTuple):
    vector: list[float] | None
    timed_out: bool = False


async def _off_loop(search: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
    """Run a store search in a worker thread, so other requests don't wait for it.

    A search compares the query with every embedding that passes its filters, which
    takes long enough to notice when several run at once.
    """
    return await asyncio.get_running_loop().run_in_executor(
        _search_pool, functools.partial(search, *args, **kwargs)
    )


async def _embed_query(provider: EmbeddingProvider, query: str) -> _QueryEmbedding:
    """Embed a search query without holding up other requests.

    A provider that is unavailable is skipped by later searches for a while. One
    that is only slow isn't: this search gives up (`timed_out`), and the next one
    tries again.
    """
    now = time.monotonic()
    with _srv._index_lock:
        retry_at = _srv._query_retry_at
        if now < retry_at:
            return _QueryEmbedding(None)
        if retry_at:  # after an outage, one search at a time finds out if it's over
            _srv._query_retry_at = now + QUERY_EMBEDDING_TIMEOUT
    abandoned = threading.Event()
    future = asyncio.get_running_loop().run_in_executor(
        _query_pool, _embed_query_blocking, provider, query, abandoned
    )
    failure: Exception
    try:
        return _QueryEmbedding(await asyncio.wait_for(future, QUERY_EMBEDDING_TIMEOUT))
    except ConnectionError:
        failure = _srv._ProviderBroken("unavailable")
    except TimeoutError as exc:
        abandoned.set()
        logger.warning(
            "Query embedding took more than %d s; searching by words only",
            QUERY_EMBEDDING_TIMEOUT,
        )
        if not retry_at:
            return _QueryEmbedding(None, timed_out=True)
        failure = exc
    with _srv._index_lock:
        _srv._query_retry_at = time.monotonic() + QUERY_EMBEDDING_RETRY
    _srv._health_failed("embeddings", failure)
    logger.warning(
        "Embedding model %s is unavailable; searching by words only, trying it again in %d s",
        provider.model_name,
        QUERY_EMBEDDING_RETRY,
    )
    return _QueryEmbedding(None)


@_srv.mcp.tool()
@_timed
async def search(
    query: str,
    source: str | None = None,
    tags: list[str] | None = None,
    entry_type: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 10,
    mode: str | None = None,
    language: str | None = None,
    min_similarity: float | None = None,
    include_expired: bool = False,
) -> str:
    """Find knowledge by topic: searches all entries by meaning and by words.
    This is the way to find something, such as what is known about a subject or the
    answer to a question. To list entries by source, tags, type or date instead, use
    get_knowledge.
    Example: search(query="retirement planning") finds entries
    about 401k, pension, financial goals — even if not tagged that way.
    Combines with filters: source, tags, entry_type, since, until.
    include_expired: entries past their 'expires' time are left out, because they're
    out of date. Pass true to search them too, as for questions about the past.
    'expired_left_out' in a reply means that one of those matches and nothing current
    does: search again with include_expired=true before saying there is no record.
    Returns entries sorted by relevance with similarity scores.
    If the query can't be embedded, results match by words only and the reply has a
    'degraded' object that says why: try other words.
    language: rarely needed. By default the query is stemmed in each entry's own
    language, so 'activated' finds 'activate' in entries with a detected language.
    A supported ISO 639-1 code (e.g., 'en') stems the query in that language only;
    unsupported codes are ignored. 'simple' doesn't stem the query, so it's mainly
    for entries with no detected language.
    mode: omit for full entries, 'list' for metadata only + scores. Full entries come
    without their change history: get_knowledge(include_history='true') has it (for
    an intention or a record, also pass its entry_type; for an expired one,
    include_expired=true).
    limit: at most 100. 'has_more' is usually true: it means lower-ranked candidates
    were left out, not that they're relevant. There is no offset, so to see more,
    raise limit or narrow the search with filters.
    created_by and updated_by say who wrote an entry: see get_knowledge.
    Scores: 'similarity' only ranks results within one search. 'cosine_similarity'
    says how close the meaning is (1 = same); it's missing if the entry has no
    embedding or the reply is 'degraded'.
    min_similarity: relevance cutoff from 0 to 1. It drops nothing: each result whose
    cosine_similarity (not 'similarity') is below it gets
    'below_cutoff': true, unless it contains every word of the query (a word match
    is never marked). Omit it to use the server's own cutoff, if it has one; pass 0
    for none. With a cutoff, the reply has a 'relevance' object: the cutoff
    (min_similarity), below_cutoff (how many results on this page are marked) and
    none_reached (true when no entry the search considered, on this page or past it,
    reached the cutoff or matched every word). A result that reaches it can rank
    below marked ones, so when every result on the page is marked but none_reached
    is false, raise the limit. Marked results are often unrelated, but not always: matches in
    another language often score below the cutoff. So when none_reached is true,
    read the results before saying there is no record, and use any that answer the
    question."""
    from .language import iso_to_regconfig

    limit = max(1, min(limit, 100))
    since_dt = _validate_timestamp(since, "since")
    until_dt = _validate_timestamp(until, "until")
    et = _parse_entry_type(entry_type)
    # None matches each entry in its own language. Unknown codes do the same.
    query_language: str | None = iso_to_regconfig(language)
    if query_language == SIMPLE and (language or "").strip().lower() != SIMPLE:
        query_language = None
    if min_similarity is not None and not 0 <= min_similarity <= 1:
        _error_response(
            "invalid_parameter",
            "min_similarity must be from 0 to 1",
            retryable=False,
            param="min_similarity",
            value=str(min_similarity),
        )
    provider = _srv._get_embedding_provider()
    configured = bool(provider.model_name)
    query_embedding = await _embed_query(provider, query) if configured else None
    embedding = query_embedding.vector if query_embedding else None
    if embedding is not None:
        _srv._embedding_worked(_srv._owner_id())

    cutoff = min_similarity
    if cutoff is None:
        cutoff = _srv.SEARCH_MIN_SIMILARITY.get(provider.model_name)
    if cutoff == 0 or embedding is None:
        # Without a query embedding no result has a score to compare.
        cutoff = None
    find = functools.partial(
        _off_loop,
        _srv.store.hybrid_search,
        _srv._owner_id(),
        embedding=embedding,
        model=provider.model_name,
        query_text=query,
        query_language=query_language,
        entry_type=et,
        source=source,
        tags=tags,
        since=since_dt,
        until=until_dt,
    )

    def matched(found: SearchResults) -> bool:
        if cutoff is None:
            return bool(found.hits)
        return found.any_word_match or (
            found.best_cosine is not None and found.best_cosine >= cutoff
        )

    results = await find(limit=limit + 1, include_expired=include_expired)
    if mode != "list":
        _srv._log_reads([hit.entry for hit in results.hits[:limit]], "search")
    items = []
    for hit in results.hits:
        d = hit.entry.to_list_dict() if mode == "list" else hit.entry.to_dict()
        d["similarity"] = round(hit.score, 4)
        if hit.cosine is not None:
            d["cosine_similarity"] = hit.cosine
        if (
            cutoff is not None
            and not hit.word_match
            and (hit.cosine is None or hit.cosine < cutoff)
        ):
            d["below_cutoff"] = True
        items.append(d)
    page = _paginate(items, limit, None)
    if cutoff is not None:
        below = sum(1 for d in page["entries"] if d.get("below_cutoff"))
        page["relevance"] = {
            "min_similarity": cutoff,
            "below_cutoff": below,
            "none_reached": not matched(results),
        }
    if (
        not include_expired
        and not matched(results)
        and matched(await find(limit=1, include_expired=True))
    ):
        page["expired_left_out"] = True
    if embedding is None:
        if not configured:
            reason = "embeddings_not_configured"
            advice = "This server has no embedding provider, so retrying won't change that."
        elif query_embedding and query_embedding.timed_out:
            reason = "embeddings_timeout"
            advice = (
                "The embedding provider is slow right now, so trying again may take "
                f"{QUERY_EMBEDDING_TIMEOUT:g} seconds and still match by words only."
            )
        else:
            reason = "embeddings_unavailable"
            advice = "This may be temporary: try again later."
        page["degraded"] = {
            "reason": reason,
            "message": "Matched by words only, not by meaning, so related entries may be "
            "missing. No result has a cosine_similarity, so no cutoff applies. " + advice,
        }
    return to_reply(page)


@_srv.mcp.tool()
@_timed
async def semantic_search(
    query: str,
    source: str | None = None,
    tags: list[str] | None = None,
    entry_type: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 10,
    mode: str | None = None,
    language: str | None = None,
    min_similarity: float | None = None,
    include_expired: bool = False,
) -> str:
    """Deprecated alias for search. Use search() instead.
    This tool will be removed in a future release."""
    result: str = await search(
        query=query,
        source=source,
        tags=tags,
        entry_type=entry_type,
        since=since,
        until=until,
        limit=limit,
        mode=mode,
        language=language,
        min_similarity=min_similarity,
        include_expired=include_expired,
    )
    return result


def _backfill(oid: str, limit: int) -> str:
    provider = _srv._get_embedding_provider()
    if not provider.model_name:
        _error_response(
            "unavailable",
            "Backfill requires an embedding provider. Set AWARENESS_EMBEDDING_PROVIDER=ollama.",
            retryable=False,
        )
    if not provider.is_available():
        _error_response(
            "unavailable",
            "The embedding provider is configured, but it isn't answering properly or doesn't "
            f"have the model '{provider.model_name}'. If it's only down for now, try again later.",
            retryable=True,
        )

    missing = _srv.store.get_entries_without_embeddings(oid, provider.model_name, limit=limit)
    # One more than needed, to know whether any are left.
    stale = _srv.store.get_stale_embeddings(oid, provider.model_name, limit=limit + 1)
    try:
        missing_failed = _srv._embed_entries(oid, missing)
        stale_failed = _srv._embed_entries(oid, stale[:limit])
    except _srv._ProviderBroken as exc:
        _error_response(
            "unavailable", f"The embedding provider isn't working: {exc}", retryable=True
        )
    still_missing = _srv.store.get_entries_without_embeddings(
        oid, provider.model_name, limit=1 + len(missing_failed)
    )
    return to_reply(
        {
            "status": "ok",
            "new_embeddings": len(missing) - len(missing_failed),
            "refreshed_embeddings": len(stale[:limit]) - len(stale_failed),
            "failed": len(missing_failed) + len(stale_failed),
            "remaining": len({e.id for e in still_missing} - missing_failed) + len(stale[limit:]),
        }
    )


@_srv.mcp.tool()
@_timed
async def backfill_embeddings(
    limit: int = 50,
) -> str:
    """Generate embeddings for entries that don't have one yet.
    Also re-embeds entries whose content changed since their last embedding.
    The server also does this by itself in the background, so call this only to
    speed it up, such as right after enabling an embedding provider.
    Returns counts of new and refreshed embeddings. Each call handles up to
    `limit` of each. `remaining` is 0 once there's nothing left to try, otherwise
    at least 1. `failed` counts entries that can't be embedded; the server log
    says which and why. If the same entries fail on every call, the background
    check still reaches the ones after them.
    `limit` is at most 500. One runs at a time per user.
    Requires an embedding provider (AWARENESS_EMBEDDING_PROVIDER env var)."""
    oid = _srv._owner_id()
    limit = max(1, min(limit, BACKFILL_MAX_LIMIT))
    with _srv._index_lock:
        running = oid in _backfills_running
        _backfills_running.add(oid)
    if running:
        _error_response("unavailable", "Your backfill is already running", retryable=True)

    def finished(_: concurrent.futures.Future[str]) -> None:
        with _srv._index_lock:
            _backfills_running.discard(oid)

    # Done when the work ends, not when this call does: a canceled call leaves it running.
    work = _backfill_pool.submit(_backfill, oid, limit)
    work.add_done_callback(finished)
    return await asyncio.wrap_future(work)


@_srv.mcp.tool()
@_timed
async def get_related(
    entry_id: str,
    mode: str | None = None,
) -> str:
    """Get entries related to a given entry (bidirectional).
    Returns entries that this entry references via related_ids in its data,
    plus entries that reference this entry in their related_ids.
    Use this to explore connections between decisions, context, patterns,
    and intentions. To link entries, set related_ids when you save one (remember,
    learn_pattern, add_context, remind, create_record) or with update_entry.
    Entries in the trash are left out. Expired ones are included: 'expires' says when.
    mode: omit for full entries, 'list' for metadata only. Full entries come without
    their change history: get_knowledge(include_history='true') has it (for an
    intention or a record, also pass its entry_type; for an expired one,
    include_expired=true)."""
    oid = _srv._owner_id()
    entry = _srv.store.get_entry_by_id(oid, entry_id, history=False)
    if entry is None:
        _error_response(
            "not_found",
            f"Entry not found: '{entry_id}'",
            retryable=False,
            param="entry_id",
            value=entry_id,
        )

    # Forward: entries this entry references
    forward_ids: list[str] = entry.data.get("related_ids", [])
    forward = _srv.store.get_entries_by_ids(oid, forward_ids) if forward_ids else []

    # Reverse: entries that reference this entry via JSONB containment
    reverse = _srv.store.get_referencing_entries(oid, entry_id)

    # Deduplicate (an entry could be in both directions), and leave out the entry itself
    seen = {entry_id}
    related = []
    for e in forward + reverse:
        if e.id not in seen:
            seen.add(e.id)
            related.append(e)

    if mode == "list":
        return to_reply([e.to_list_dict() for e in related])
    _srv._log_reads(related, "get_related")
    return to_reply([e.to_dict() for e in related])


# ---------------------------------------------------------------------------
# Approval requests, only with AWARENESS_APPROVALS=true. There is deliberately no
# tool to approve or decline one: that is the user's, on a page agents can't use.
# ---------------------------------------------------------------------------


def _approval_tool(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Offer the tool to clients only if approvals are turned on."""
    return _srv.mcp.tool()(fn) if _srv.APPROVALS else fn


@_approval_tool
@_timed
async def request_approval(action: str) -> str:
    """Ask the user to approve something only they can allow.
    action: what to ask for. Only 'test' exists so far; approving it changes nothing.
    Nothing happens unless the user approves. You can't approve it, and neither can
    another agent. The request expires after 24 hours: use get_approval_requests
    to see the answer.
    Returns: the request as JSON, with its id, number, state and expiry."""
    _validate_enum(action, "action", set(approvals.ACTIONS))
    row = _srv.store.create_approval_request(_srv._owner_id(), action)
    if row is None:
        _error_response(
            "too_many_requests",
            f"{approvals.MAX_WAITING} requests are already waiting for the user",
            retryable=False,
            suggestion="Tell the user. You can cancel requests you made and no longer need",
        )
    return to_reply(approvals.describe(row))


@_approval_tool
@_timed
async def get_approval_requests(
    request_id: str | None = None, limit: int | None = None, offset: int | None = None
) -> str:
    """See what was asked of the user with request_approval, newest first, and the answers.
    request_id: only this request.
    state is waiting, approved, declined, canceled or expired.
    Use limit/offset for pagination, at most 200 requests at once.
    This tool always returns structured JSON."""
    pv = _validate_pagination(limit, offset)
    if isinstance(pv, str):
        _error_response(
            "invalid_parameter",
            pv,
            retryable=False,
            param="limit" if "limit" in pv else "offset",
            value=limit if "limit" in pv else offset,
        )
    limit, offset = pv
    assert limit is not None  # _validate_pagination guarantees a default
    rows = _srv.store.get_approval_requests(
        _srv._owner_id(), request_id, limit=limit + 1, offset=offset or 0
    )
    return to_reply(_paginate([approvals.describe(r) for r in rows], limit, offset))


@_approval_tool
@_timed
async def cancel_approval_request(request_id: str) -> str:
    """Withdraw a request made with request_approval that is still waiting for the user.
    Only cancel a request you made, or one the user tells you to.
    Returns: the request as JSON."""
    row = _srv.store.decide_approval_request(_srv._owner_id(), request_id, "canceled")
    if row is None:
        _error_response(
            "not_waiting",
            f"No waiting request with id {request_id!r}",
            retryable=False,
            param="request_id",
            value=request_id,
            suggestion="get_approval_requests shows each request's state",
        )
    return to_reply(approvals.describe(row))
