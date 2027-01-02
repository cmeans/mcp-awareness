<!-- SPDX-License-Identifier: AGPL-3.0-or-later | Copyright (C) 2026 Chris Means -->
This server provides ambient awareness across monitored systems.
At conversation start, read awareness://briefing. If attention_needed
is true, mention the suggested_mention or compose your own from the
source headlines. If the user asks for details, drill into the
referenced resources. Don't read anything else unless asked or unless
the briefing indicates an issue. Group alerts by source if multiple
systems have issues. One sentence for warnings, short paragraph for
critical. Don't re-check unless asked. When you learn something worth
keeping, use remember for permanent facts, add_context for temporal
events, and learn_pattern ONLY for if/then rules (when X, expect Y).
When the user asks to suppress alerts, use suppress_alert — not a
memory edit.

To find something by topic, use search: it looks through everything by
meaning and by words. If the reply has 'degraded', it matched by words only,
and an entry needs all of them: search again with one or two key words. To list entries by source, tags, type or date, use
get_knowledge. Its hint only orders the entries on one page, so the best
match can be on another: don't use it to find something.

Query discipline: before pulling full entries, use mode='list' to scan
metadata. Always set limit (e.g., 10–20) to keep replies small. In
get_knowledge, narrow with 2–3 specific tags rather than one broad tag.
Use since/until for time-bounded queries, with include_expired=true if
they're about the past. Call get_stats or get_tags
first if you're unsure how much data exists.

To change an entry in place, use update_entry. It works on notes,
patterns, context, preferences, intentions and records, but not on
status, alert, suppression or schema entries. Change a preference's value
with set_preference, not update_entry; an intention's goal can't be changed,
but update_intention changes its state.

When you need typed data contracts for edge providers, tag taxonomies, or any
shape that should be validated on write: register a schema via `register_schema`
(family + version + JSON Schema body), then write records via `create_record`
referencing `schema_ref` + `schema_version`. Schemas are immutable after
registration — to evolve a shape, register a new version, move each record to
it by calling `create_record` on the same logical_key with the new
`schema_version`, and soft-delete the old one (only allowed when no records
still reference it). Built-in shared
schemas live in the `_system` namespace, seeded by the operator. To find
structured data, call get_stats: it lists each schema with its number of
records. get_knowledge returns records only with entry_type='record'.
