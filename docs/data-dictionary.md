<!-- SPDX-License-Identifier: AGPL-3.0-or-later | Copyright (C) 2026 Chris Means -->
# Data Dictionary

All data in mcp-awareness is stored in a single `entries` table using a common envelope pattern. Every record — whether it's a system status report, an alert, a piece of knowledge, or a preference — shares the same columns. The `type` field determines the semantics, and the `data` column holds type-specific fields.

## Table: `users`

| Column | Type | Nullable | Description |
|--------|------|----------|-------------|
| `id` | TEXT | No | Primary key. Owner identifier (e.g., `"cmeans"`, `"alice"`). |
| `email` | TEXT | Yes | Email address as provided by the user (for display, contact). |
| `canonical_email` | TEXT | Yes | Normalized email for uniqueness checks. UNIQUE constraint. See normalization rules below. |
| `email_verified` | BOOLEAN | No | Whether the email has been verified. Default: `FALSE`. |
| `phone` | TEXT | Yes | Phone number in E.164 format (e.g., `"+14155551234"`). NOT unique — shared lines exist. |
| `phone_verified` | BOOLEAN | No | Whether the phone has been verified. Default: `FALSE`. |
| `password_hash` | TEXT | Yes | argon2id hash. Nullable — OAuth-only users skip this. |
| `display_name` | TEXT | Yes | Human-readable name. |
| `timezone` | TEXT | Yes | IANA timezone (e.g., `"America/Chicago"`). Default: `"UTC"`. Used for notification scheduling. |
| `preferences` | JSONB | No | Extensible user settings (notification prefs, etc.). Default: `{}`. |
| `oauth_subject` | TEXT | Yes | OAuth `sub` claim from the identity provider. Used for provider-agnostic user lookup. |
| `oauth_issuer` | TEXT | Yes | OAuth issuer URL (e.g., `https://your-domain.authkit.app`). Identifies which provider issued the token. |
| `created` | TIMESTAMPTZ | No | When the user was created. Default: `now()`. |
| `updated` | TIMESTAMPTZ | Yes | Last update timestamp. `NULL` until first update. |
| `deleted` | TIMESTAMPTZ | Yes | Soft deletion timestamp. `NULL` means active. |

### Indexes

| Index | Columns | Type | Purpose |
|-------|---------|------|---------|
| `ix_users_oauth_identity` | `oauth_issuer`, `oauth_subject` | Unique (partial) | One OAuth identity per provider. `WHERE oauth_issuer IS NOT NULL`. |
| `ix_users_oauth_subject` | `oauth_subject` | B-tree (partial) | Fast lookup on every authenticated request. `WHERE oauth_subject IS NOT NULL`. |

### Email normalization (`canonical_email`)

The `canonical_email` column is computed on write to prevent trivial multi-account abuse:
1. Lowercase the entire address
2. Strip `+tag` from the local part (e.g., `user+test@gmail.com` → `user@gmail.com`) — universal, de facto standard
3. Strip dots from the local part for `gmail.com` / `googlemail.com` only (e.g., `u.s.e.r@gmail.com` → `user@gmail.com`)
4. Normalize `googlemail.com` → `gmail.com`

The UNIQUE constraint is on `canonical_email`, not `email`. Users see and use their original email; normalization is invisible.

## Table: `entries`

| Column | Type | Nullable | Description |
|--------|------|----------|-------------|
| `id` | TEXT | No | Primary key. UUID v4, generated via `uuid.uuid4()`. |
| `owner_id` | TEXT | No | Owner identifier. References the user who owns this entry, or `AWARENESS_DEFAULT_OWNER` for one saved without signing in. All queries are scoped by `owner_id`. |
| `type` | TEXT | No | Entry type. One of: `status`, `alert`, `pattern`, `suppression`, `context`, `preference`, `note`, `intention`, `schema`, `record`. |
| `source` | TEXT | No | Origin identifier. Describes the subject, not the owner (e.g., `"personal"`, `"synology-nas"`, `"mcp-awareness-project"`). |
| `created` | TIMESTAMPTZ | No | UTC timestamp. Set once when the entry is first created. |
| `updated` | TIMESTAMPTZ | Yes | UTC timestamp. Updated on every upsert or `update_entry` call. `NULL` until first update. |
| `expires` | TIMESTAMPTZ | Yes | When set, the entry is out of date after this time: `get_knowledge` and `search` leave it out unless `include_expired` is true, and it's eligible for cleanup. `NULL` means permanent (until explicitly deleted). |
| `deleted` | TIMESTAMPTZ | Yes | Timestamp of soft deletion. `NULL` means active. Non-null means trashed — recoverable for at least 30 days, and then removed for good if the user turned on `auto_cleanup`. |
| `tags` | JSONB | No | Array of strings (e.g., `["infra", "nas", "docker"]`). Used for filtering, suppression matching, and knowledge retrieval. Default: `[]`. |
| `data` | JSONB | No | Object with type-specific fields. Structure depends on `type` — see below. Default: `{}`. |
| `logical_key` | TEXT | Yes | Optional key for upsert deduplication. Unique within a source, across types: an upsert onto an entry of another type is rejected with `type_mismatch`. |
| `created_by` | JSONB | Yes | Who created the entry, as `{"id", "basis"}`; see [`entry_events`](#table-entry_events). Set by a trigger, never by the caller. `NULL` if not known, as for every entry from before this column. |
| `updated_by` | JSONB | Yes | Who changed it last, in the same form. Changes whenever `updated` does. `NULL` if it was never changed, or that caller isn't known. Deleting and restoring don't count. |

### Indexes

| Index | Columns | Type | Purpose |
|-------|---------|------|---------|
| `idx_entries_owner` | `owner_id` | B-tree | Filter by owner |
| `idx_entries_owner_type` | `owner_id`, `type` | B-tree | Filter by owner + entry type |
| `idx_entries_owner_source` | `owner_id`, `source` | B-tree | Filter by owner + source |
| `idx_entries_owner_type_source` | `owner_id`, `type`, `source` | B-tree | Combined filter (e.g., all alerts for an owner's source) |
| `idx_entries_tags_gin` | `tags` | GIN | Fast tag containment queries |
| `idx_entries_source_logical_key` | `owner_id`, `source`, `logical_key` | Unique (partial) | Upsert deduplication (WHERE logical_key IS NOT NULL AND deleted IS NULL) |

## Entry types

### `status` — System status reports

Written by edge processes via `report_status`. One active entry per source (upserted). If `ttl_sec` elapses without a refresh, the source is marked stale in the briefing, which still shows its open alerts. A source can have alerts without ever sending a status.

**`data` fields:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `metrics` | object | Yes | Nested metric groups. Structure is source-defined (e.g., `{"cpu": {"usage_pct": 34}, "memory": {"usage_pct": 71}}`). |
| `inventory` | object | No | Current state of managed resources (e.g., `{"docker": {"running": ["plex"], "stopped": []}}`). |
| `ttl_sec` | integer | Yes | Time-to-live in seconds. If no update arrives within this window, the source is considered stale. Default: 120. |

### `alert` — Active alerts

Written by edge processes via `report_alert`. Keyed by `source` + `alert_id` (upserted). Set `resolved: true` to mark an alert as resolved; if there's none with that `source` and `alert_id`, nothing is saved, and the reply's `action` is `nothing_to_resolve`.

**`data` fields:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `alert_id` | string | Yes | Unique identifier within the source (e.g., `"struct-pihole-stopped"`). Used for upsert matching. |
| `level` | string | Yes | Severity: `"warning"` or `"critical"`. Critical alerts break through warning-level suppressions. The server's own notices about languages have `"info"`, and the briefing leaves those out. |
| `alert_type` | string | Yes | Detection method: `"threshold"`, `"structural"`, or `"baseline"`. |
| `message` | string | Yes | Human-readable alert description. Used in briefing summaries and suppression matching. |
| `resolved` | boolean | Yes | `false` = active, `true` = resolved. Resolved alerts are excluded from the briefing. |
| `metric` | string | No | The metric the alert is about (e.g., `"cpu_pct"`). Suppressions and patterns can name it. A later report that leaves it out keeps it; `""` clears it. |
| `details` | object | No | Additional structured context (e.g., affected resources, thresholds). |
| `diagnostics` | object | No | Evidence captured at detection time. Should be recorded when the alert fires — the evidence may be transient. |

### `pattern` — Operational knowledge

Written by agents via `learn_pattern`. Use ONLY for knowledge with conditions and/or effects relevant to the alert collator. For general-purpose knowledge, use `note` instead.

**`data` fields:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `description` | string | Yes | Human-readable description of the operational pattern. |
| `conditions` | object | No | Which alerts this pattern covers, and when. Alert fields: any of `source`, `alert_type`, `alert_id` and `metric`; each one named must equal the alert's. The collator only checks a pattern against alerts from the pattern's own `source`, or from every source if that is `""`. Time (UTC): `{"day_of_week": "friday"}`, `{"hour_range": [2, 6]}`. All must hold; other keys, and null or blank alert fields, are ignored. An `hour_range` that isn't two hours from 0 to 24 never holds. Default: `{}`. |
| `effect` | string | No | What this pattern implies for alerting (e.g., `"suppress qbittorrent_stopped"`). When `conditions` names neither `alert_id` nor `metric`, its words must match the alert too: the alert must share two of them (not counting filler words, numbers and times), or one of an effect of one or two words. Default: `""`. |
| `learned_from` | string | No | Platform that recorded this, as the writer reports it (e.g., `"claude-code"`, `"claude-ai"`). Default: `"conversation"`. |
| `related_ids` | array | No | IDs of entries this one is linked to. See [Entry relationships](#entry-relationships-related_ids). |

### `note` — General-purpose knowledge

Written by agents via `remember`. Permanent unless explicitly deleted. The default choice for storing knowledge — personal facts, project notes, skill backups, config snapshots, anything that doesn't need conditions/effects for alert matching.

**`data` fields:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `description` | string | Yes | Short summary of what this note contains. |
| `content` | string | No | Optional payload — the actual data. Can be plain text, JSON, markdown, etc. |
| `content_type` | string | No | MIME type of the content (e.g., `"text/plain"`, `"application/json"`, `"text/markdown"`). Default: `"text/plain"`. |
| `learned_from` | string | No | Platform that recorded this, as the writer reports it. Default: `"conversation"`. |
| `related_ids` | array | No | IDs of entries this one is linked to. See [Entry relationships](#entry-relationships-related_ids). |
| `changelog` | array | No | Change history, when it's asked for. It's stored in [`entry_history`](#table-entry_history); only the edits that a release before 0.24 made are still here, until the next one that's recorded there. Each element: `{"updated": "<timestamp>", "changed": {"<field>": "<old_value>"}}`. |

### `intention` — Goals with conditions

Written by agents via `remind`. Intentions have a lifecycle: they start `pending`, fire when conditions are met (currently time-based via `deliver_at`), and complete when the user acts on them. The collator evaluates pending intentions during briefing generation. Lists show at most 200 characters of a `goal`, and the briefing at most 100 (600 for notices from the server itself). The briefing lists 5 intentions; those tagged `handoff` (exactly that) leave 2 of the places to others, if there are that many.

**`data` fields:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `goal` | string | Yes | What outcome is desired (e.g., "pick up milk", "tell Mom about insurance"). |
| `state` | string | Yes | Lifecycle state: `pending`, `active`, `fired`, `completed`, `snoozed`, `cancelled`. |
| `deliver_at` | string | No | ISO 8601 timestamp — when to surface this intention. Required for time-based triggers. |
| `constraints` | string | No | Preferences or requirements (e.g., "organic, budget-conscious"). |
| `urgency` | string | No | `"low"`, `"normal"`, or `"high"`. Default: `"normal"`. |
| `recurrence` | string | No | Reserved for future use. Currently only one-shot (`null`) is supported. |
| `state_reason` | string | No | Explanation for the current state (e.g., "completed at Mariano's", "not today"). |
| `learned_from` | string | No | Platform that created this, as the writer reports it. Default: `"conversation"`. |
| `related_ids` | array | No | IDs of entries this one is linked to. See [Entry relationships](#entry-relationships-related_ids). |
| `changelog` | array | No | State transition history, stored in [`entry_history`](#table-entry_history) like a note's. Each element: `{"updated": "<timestamp>", "changed": {"state": "<old_state>"}}`. |

### `suppression` — Alert suppressions

Written by agents via `suppress_alert`. Time-limited — always has an `expires` timestamp. Suppressions filter alerts out of the briefing. Critical alerts can break through warning-level suppressions via escalation override.

**`data` fields:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `metric` | string | No | Specific metric to suppress (e.g., `"cpu_pct"`). `null` means match by tags/source. With no source, tags or metric, it hides alerts from every source: `suppress_alert` makes one only with `everything=true`. |
| `suppress_level` | string | Yes | Maximum alert level to suppress: `"warning"` or `"critical"`. Default: `"warning"`. |
| `escalation_override` | boolean | Yes | If `true`, critical alerts break through even when the suppression matches. Default: `true`. |
| `reason` | string | No | Why the suppression was created. Default: `""`. |

### `context` — Time-limited knowledge

Written by agents via `add_context`. Always has an `expires` timestamp (default: 30 days). Use for events, temporary situations, or facts that lose relevance over time.

**`data` fields:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `description` | string | Yes | Human-readable description of the context. |
| `learned_from` | string | No | Platform that recorded this, as the writer reports it. Default: `"conversation"`. Missing in entries saved by v0.22.1 and earlier. |
| `related_ids` | array | No | IDs of entries this one is linked to. See [Entry relationships](#entry-relationships-related_ids). |

### `preference` — User preferences

Written by agents via `set_preference`. Keyed by `key` + `scope` (upserted). Portable across agent platforms.

**`data` fields:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `key` | string | Yes | Preference name (e.g., `"alert_verbosity"`, `"check_frequency"`). |
| `value` | string | Yes | Preference value (e.g., `"one_sentence_warnings"`, `"first_turn_only"`). |
| `scope` | string | Yes | Scope of the preference. Default: `"global"`. |
| `learned_from` | string | No | Platform that recorded this, as the writer reports it. Default: `"conversation"`. Missing in entries saved by v0.22.1 and earlier. |
| `related_ids` | array | No | IDs of entries this one is linked to, set with `update_entry`. See [Entry relationships](#entry-relationships-related_ids). |

### `schema` — JSON Schema definitions

Written by operators or agents via `register_schema`. Immutable after registration. Schema body lives in `data.schema`; family + version in `data.family` + `data.version`; `logical_key` derived as `{family}:{version}`. Used by `record` entries for typed validation. `get_stats` lists each schema with its number of records; `get_knowledge` returns schemas and records only when `entry_type` names them.

**`data` fields:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `family` | string | Yes | Schema family identifier (e.g., `schema:edge-manifest`, `schema:config`). Used as the reference key. |
| `version` | string | Yes | Schema version (user-chosen semantic or sequential, e.g., `"1.0.0"`, `"1"`). |
| `schema` | object | Yes | JSON Schema Draft 2020-12 body. Defines the validation rules and structure. |
| `description` | string | No | Human-readable description of what this schema validates. |
| `learned_from` | string | No | Platform that registered the schema, as the writer reports it (e.g., `"claude-code"`, `"operator"`). Default: `"conversation"`. |

### `record` — Validated data entries

Written by agents via `create_record`. Content in `data.content`; pinned schema reference in `data.schema_ref` + `data.schema_version` (exact version, no "latest" aliasing). Re-validated on content update via `update_entry`.

**`data` fields:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `schema_ref` | string | Yes | Target schema family (e.g., `schema:edge-manifest`). Used to look up the schema definition. Fixed once the record exists: a `create_record` upsert naming another family is rejected with `schema_ref_mismatch`. |
| `schema_version` | string | Yes | Target schema version (exact pin, e.g., `"1.0.0"`). Pinned at write time; determines which schema is used for validation on updates. A `create_record` upsert with another version validates against that version and stores it; the previous version is recorded in `changelog`. |
| `content` | any | Yes | Validated payload — any JSON value (object, array, string, number, boolean, null). Must conform to the pinned schema. |
| `description` | string | No | Human-readable description of what this record represents. |
| `learned_from` | string | No | Platform that created the record, as the writer reports it (e.g., `"claude-code"`, edge provider name). Default: `"conversation"`. |
| `related_ids` | array | No | IDs of entries this one is linked to. See [Entry relationships](#entry-relationships-related_ids). |

## Lifecycle

- **Upsert behavior:** `status` entries are upserted by `source`. `alert` entries by `source` + `alert_id`. `preference` entries by `key` + `scope`. Other types always insert new rows.
- **Soft delete:** `delete_entry` sets the `deleted` timestamp. Entry remains in the database for 30 days, recoverable via `restore_entry`. A restored entry gets its `expires` back, unless that has passed: then it has none. Bulk deletes require `confirm=True` (dry-run by default).
- **Expiry:** An expired entry stays in the database, unless the user turned on `auto_cleanup`. `get_knowledge` and `search` leave it out by default and return it with `include_expired=true`. `get_related` and `get_unread` return it, with its `expires`.
- **Auto-purge:** For users who turned on the `auto_cleanup` preference, expired entries (`expires < now`) and old soft-deleted entries are cleaned up by `_cleanup_expired`, which runs on a background thread triggered by write operations, debounced to at most every 10 seconds. Cleanup never blocks the request. **Note:** auto-purge performs a hard `DELETE`. Expired entries bypass the trash entirely.
- **Staleness:** Status entries with `ttl_sec` are marked stale in the briefing if no update arrives within the TTL window. The entry itself is not deleted.
- **In-place updates:** `update_entry` changes `description`, `tags`, `source`, `content`, `content_type`, `language` and `related_ids` on `note`, `pattern`, `context`, `preference`, `intention` and `record` entries. Record content is re-validated against the pinned schema. `content` is refused on `preference` and `intention` entries: a preference's `value` is changed with `set_preference`, and an intention's `goal` can't be changed (`update_intention` changes its `state`). `status`, `alert`, `suppression` and `schema` entries can't be updated this way: status and alerts are replaced by reporting them again, and a schema changes only by registering a new version.
- **Change tracking:** `update_entry` keeps the previous field values in [`entry_history`](#table-entry_history), and replies show them as the `changelog` array in `data`. Use `get_knowledge(include_history="true")` to see changes (for intentions and records, also pass `entry_type`), or `include_history="only"` to find entries that have been modified.
- **Hard deletes:** The API only performs soft deletes. Manual SQL `DELETE` statements bypass the trash — that data is gone permanently. Back up regularly.
- **Read/action cleanup:** The `reads`, `read_totals` and `actions` tables use `ON DELETE CASCADE` on `entry_id`. This means read and action records are automatically removed when an entry is **hard deleted** (auto-purge or manual SQL). Soft delete (`delete_entry`) does **not** cascade — `read_totals` and `actions` rows stay for trashed entries until they're purged, and single reads are deleted after 7 days anyway.

## Table: `reads`

Auto-populated when `get_knowledge`, `get_alerts`, `search` (and its `semantic_search` alias) or `get_related` return full entries: one row per returned entry, unless the same caller read that entry in the last hour. Rows are deleted after 7 days by the background cleanup, in batches; the totals stay in [`read_totals`](#table-read_totals). Calls with `mode='list'` return metadata only and write no rows, so they don't change `read_count` or `last_read`. Fire-and-forget — read log failures never block tool responses.

| Column | Type | Nullable | Description |
|--------|------|----------|-------------|
| `id` | SERIAL | No | Auto-incrementing primary key. |
| `owner_id` | TEXT | No | Owner identifier. Denormalized from the entry for direct query scoping and RLS. |
| `entry_id` | TEXT | No | References `entries(id)` with `ON DELETE CASCADE`. |
| `timestamp` | TIMESTAMPTZ | No | When the read occurred. Default: `now()`. |
| `platform` | TEXT | Yes | Who read it: the registered agent whose key was used, or the app that signed the user in. The name comes from the sign-in. `NULL`: not known, or read before this was recorded. |
| `tool_used` | TEXT | Yes | Which tool triggered the read (e.g., `"get_knowledge"`). |

### Indexes

| Index | Columns | Type | Purpose |
|-------|---------|------|---------|
| `idx_reads_owner` | `owner_id` | B-tree | Filter by owner |
| `idx_reads_entry` | `entry_id` | B-tree | Look up reads for a specific entry |
| `idx_reads_timestamp` | `timestamp` | B-tree | Time-range queries |

## Table: `read_totals`

How often each entry was read by whom, and when last. It gives `read_count` and `last_read` in lists, `get_unread` goes by it, and it's how a repeated read is recognized. The trigger `reads_count` on `reads` adds every new row there. Deleting rows from `reads` doesn't change it.

| Column | Type | Nullable | Description |
|--------|------|----------|-------------|
| `entry_id` | TEXT | No | References `entries(id)` with `ON DELETE CASCADE`. |
| `owner_id` | TEXT | No | Who read it. It differs from the entry's owner for shared `_system` entries. |
| `reader` | TEXT | No | `platform` of the reads it counts, or `''` if that's `NULL`. |
| `read_count` | BIGINT | No | Logged reads. Until 2027, each repeated read counted too. |
| `last_read` | TIMESTAMPTZ | No | The last logged read. |

The primary key is `entry_id, owner_id, reader`. RLS: enabled and forced, with `owner_isolation` and `owner_insert` policies on `owner_id`, like `reads`.

## Table: `actions`

Agent-reported records of concrete actions taken because of an entry. Permanent audit trail.

| Column | Type | Nullable | Description |
|--------|------|----------|-------------|
| `id` | SERIAL | No | Auto-incrementing primary key. |
| `owner_id` | TEXT | No | Owner identifier. Denormalized from the entry for direct query scoping and RLS. |
| `entry_id` | TEXT | No | References `entries(id)` with `ON DELETE CASCADE`. |
| `timestamp` | TIMESTAMPTZ | No | When the action was recorded. Default: `now()`. |
| `platform` | TEXT | Yes | Which platform reported the action (e.g., `"claude-code"`). |
| `action` | TEXT | No | What was done (e.g., `"created GitHub issue #42"`). |
| `detail` | TEXT | Yes | Optional structured reference (PR URL, issue number, etc.). |
| `tags` | JSONB | No | Tags for filtered queries. Default: copied from referenced entry. |

### Indexes

| Index | Columns | Type | Purpose |
|-------|---------|------|---------|
| `idx_actions_owner` | `owner_id` | B-tree | Filter by owner |
| `idx_actions_entry` | `entry_id` | B-tree | Look up actions for a specific entry |
| `idx_actions_timestamp` | `timestamp` | B-tree | Time-range queries |
| `idx_actions_tags_gin` | `tags` | GIN | Fast tag containment queries |

## Table: `tool_calls`

One row per MCP tool call, for every tool. `get_stats` reads it as counts and reply sizes, per tool and per caller (`tool_calls` section). Written on a background thread — logging failures never fail or delay the call. Rows older than 90 days are deleted by the background cleanup, for every owner (no `auto_cleanup` opt-in needed).

| Column | Type | Nullable | Description |
|--------|------|----------|-------------|
| `id` | BIGSERIAL | No | Auto-incrementing primary key. |
| `owner_id` | TEXT | No | Owner who made the call. Used for query scoping and RLS. |
| `tool` | TEXT | No | Tool name (e.g., `"get_knowledge"`). |
| `mode` | TEXT | Yes | `"list"` or `"full"` for tools with a `mode` parameter (a call without `mode='list'` is `"full"`); `NULL` for tools without one. |
| `timestamp` | TIMESTAMPTZ | No | When the call ended (before `reply_characters` was added: when it began). Default: `now()`. |
| `platform` | TEXT | Yes | Who made the call: the registered agent whose key was used, or the app that signed the user in. The name comes from the sign-in, as in `entries.created_by`. `NULL`: not known (an unnamed token, no sign-in, or a call from before this was recorded). `reads.platform` isn't filled in. |
| `reply_characters` | INTEGER | Yes | How many characters of text the reply had. A token is about four. The text counts once, though the reply also carries a copy of it as structured content. `NULL`: the call failed, or it's from before this was recorded. |

### Indexes

| Index | Columns | Type | Purpose |
|-------|---------|------|---------|
| `idx_tool_calls_owner_timestamp` | `owner_id, timestamp` | B-tree | Per-owner counts over a time range, and retention cleanup |

RLS: enabled and forced, with `owner_isolation` and `owner_insert` policies on `owner_id`, like `reads` and `actions`. A third policy, `cleanup_lookup`, here and on `reads`, lets a transaction that has set `app.cleanup` read every owner's rows: the background cleanup looks up that way whose old rows to delete. On `entries` it shows only the `auto_cleanup` preferences.

## Table: `agents`

One row per agent, script or service a user registered with `mcp-awareness-agent add` or on the site. Rows are disabled, not deleted, so a name always means the same agent; only `mcp-awareness-user delete` removes them, with the user. `export` includes them.

| Column | Type | Nullable | Description |
|--------|------|----------|-------------|
| `id` | TEXT | No | Primary key: a permanent UUID. |
| `owner_id` | TEXT | No | User the agent acts for. Used for query scoping and RLS. |
| `name` | TEXT | No | Name the user chose. Unique per user. |
| `kind` | TEXT | No | `"human"`, `"ai-agent"`, `"service"` or `"script"`. |
| `created` | TIMESTAMPTZ | No | When it was registered. Default: `now()`. |
| `disabled` | TIMESTAMPTZ | Yes | When it was disabled, which stops all its keys; `NULL` if enabled. |

### Indexes

| Index | Columns | Type | Purpose |
|-------|---------|------|---------|
| `agents_pkey` | `id` | B-tree (unique) | Checking a key's agent |
| `agents_owner_id_name_key` | `owner_id, name` | B-tree (unique) | One agent per name; listing |
| `agents_owner_id_id_key` | `owner_id, id` | B-tree (unique) | Keeps a key and its agent under the same user |

RLS: enabled and forced, with `owner_isolation` and `owner_insert` policies on `owner_id`, like `tool_calls`.

## Table: `agent_keys`

One row per named key made with `mcp-awareness-token create` or on the site. Only a hash of the key is stored. A key is accepted only while its row is neither revoked nor expired and its agent isn't disabled. `mcp-awareness-user export` and `delete` include a user's rows.

| Column | Type | Nullable | Description |
|--------|------|----------|-------------|
| `id` | TEXT | No | Primary key: 12 hex digits, also the middle part of the key (`awareness_<id>_…`). |
| `key_hash` | TEXT | No | SHA-256 hash of the whole key, in hex. Unique. Left out of `export`. |
| `owner_id` | TEXT | No | User whose entries the key opens. Used for query scoping and RLS. |
| `agent_id` | TEXT | No | The agent it belongs to: `agents.id`, of the same user (foreign key on `owner_id, agent_id`). |
| `created` | TIMESTAMPTZ | No | When the key was made. Default: `now()`. |
| `expires` | TIMESTAMPTZ | No | When it stops working. |
| `revoked` | TIMESTAMPTZ | Yes | When it was revoked; `NULL` if it wasn't. |
| `last_used` | TIMESTAMPTZ | Yes | Last use, updated at most every five minutes; `NULL` if never used. |

### Indexes

| Index | Columns | Type | Purpose |
|-------|---------|------|---------|
| `agent_keys_pkey` | `id` | B-tree (unique) | Revoking a key |
| `agent_keys_key_hash_key` | `key_hash` | B-tree (unique) | The check on each request |
| `idx_agent_keys_owner_agent` | `owner_id, agent_id` | B-tree | Listing a user's keys |

RLS: enabled and forced, with `owner_isolation` and `owner_insert` policies on `owner_id`, like `tool_calls`. A third policy, `key_lookup`, lets a request read the one row whose `key_hash` it presents (`app.key_hash`), because the server must find a key before it knows whose it is.

## Table: `entry_events`

One row per change to an entry: who did what, and when. Triggers on `entries` add them in the same transaction. Statuses have none, because each report replaces the last one; a status's `created_by` says who sent it. Old values aren't here: they're in [`entry_history`](#table-entry_history). Rows are kept until the user is deleted, even after the entry is purged. `mcp-awareness-user export` and `delete` include a user's rows.

| Column | Type | Nullable | Description |
|--------|------|----------|-------------|
| `id` | BIGINT | No | Primary key, in order of change. |
| `owner_id` | TEXT | No | Owner of the entry. Used for query scoping and RLS. |
| `entry_id` | TEXT | No | The entry. Not a foreign key: the row stays when the entry is purged. |
| `timestamp` | TIMESTAMPTZ | No | When it changed. Default: `now()`. |
| `op` | TEXT | No | `create`, `update`, `delete` (moved to the trash), `restore` or `purge` (removed for good). |
| `caller` | JSONB | Yes | Who did it, as `{"id", "basis"}`; `NULL` if not known. |

`basis` says how the server knows the name in `id`:

| `basis` | `id` is |
|---------|---------|
| `key` | The registered agent whose named key was used |
| `oauth-client` | The app that signed the user in, as the OAuth provider names it. Agents that share one sign-in look the same |
| `site` | The user, on the site. `id` is `site` |
| `server` | `mcp-awareness`: the server did it by itself, such as firing an intention that is due |

A caller with an unnamed token, or on a server without sign-in, isn't known.

| Index | Columns | Type | Purpose |
|-------|---------|------|---------|
| `entry_events_pkey` | `id` | B-tree (unique) | Primary key |
| `idx_entry_events_entry` | `owner_id, entry_id, id` | B-tree | An entry's history |

RLS: enabled and forced. A user's rows can be read, added and deleted (for deleting a user), never changed.

## Table: `entry_history`

One row per edit of an entry, with the whole values from before it. `update_entry`, `update_intention` and saving again with the same `logical_key` add them. Nothing limits how many are kept; an entry's rows are deleted when it's deleted for good. `include_history` shows them as `changelog` in the entry's `data`, oldest first. `mcp-awareness-user export` lists them as `entry_history`.

| Column | Type | Nullable | Description |
|--------|------|----------|-------------|
| `id` | BIGINT | No | In order of change. |
| `owner_id` | TEXT | No | Owner of the entry. Used for query scoping and RLS. |
| `entry_id` | TEXT | No | The entry. Foreign key to `entries.id`, `ON DELETE CASCADE`. |
| `change` | JSONB | No | `{"updated": "<timestamp>", "changed": {"<field>": <old value>}}`. The old value is `null` if the entry didn't have the field. |

Releases before 0.24 kept this in the entry itself, in `data.changelog`. An entry's old versions move here with its next edit that adds a row. Until then, they're read from there. `set_preference` adds none: it replaces the value without keeping the old one.

| Index | Columns | Type | Purpose |
|-------|---------|------|---------|
| `entry_history_pkey` | `entry_id, id` | B-tree (unique) | Primary key, and an entry's history |

RLS: enabled and forced. A user's rows can be read, added and deleted, never changed.

## Table: `approval_requests`

What agents asked the user to approve, and the answers. Being built: nothing uses it unless `AWARENESS_APPROVALS=true`, and the only action is a harmless test. Rows are kept until the user is deleted. `mcp-awareness-user export` and `delete` include a user's rows.

| Column | Type | Nullable | Description |
|--------|------|----------|-------------|
| `id` | TEXT | No | Primary key. |
| `owner_id` | TEXT | No | Owner. Used for query scoping and RLS. |
| `number` | INTEGER | No | The owner's 1st, 2nd, 3rd request, and so on: what people see. Unique per owner. |
| `action` | TEXT | No | What was asked for. The wording shown comes from the server's code, not from the agent. |
| `state` | TEXT | No | `waiting`, `approved`, `declined` or `canceled`. A waiting request past `expires` is shown as `expired`. |
| `created` | TIMESTAMPTZ | No | When it was made. Default: `now()`. |
| `expires` | TIMESTAMPTZ | No | When it can no longer be approved: 24 hours after it was made. |
| `requested_by` | JSONB | Yes | Who asked, as `{"id", "basis"}`; see [`entry_events`](#table-entry_events). `NULL` if not known. |
| `decided` | TIMESTAMPTZ | Yes | When it was approved, declined or canceled. |
| `decided_by` | JSONB | Yes | Who answered, in the same form. |

| Index | Columns | Type | Purpose |
|-------|---------|------|---------|
| `approval_requests_pkey` | `id` | B-tree (unique) | Primary key |
| `approval_requests_owner_id_number_key` | `owner_id, number` | B-tree (unique) | An owner's requests, newest first |

RLS: enabled and forced. A user's rows can be read and deleted (for deleting a user), added only as `waiting`, and changed only while `state` is `waiting`: an answer is final.

## Table: `site_sessions`

Who is signed in on the site, one row per browser. Used only if `AWARENESS_SITE_URL` is set. A row is deleted when the user signs out, when they sign in again in the same browser, or at one of their sign-ins after it expired. `mcp-awareness-user export` includes a user's rows without the hash; `delete` deletes them.

| Column | Type | Nullable | Description |
|--------|------|----------|-------------|
| `token_hash` | TEXT | No | Primary key. SHA-256 hash of the browser's cookie. The cookie itself isn't stored. |
| `owner_id` | TEXT | No | Who is signed in. |
| `created` | TIMESTAMPTZ | No | When they signed in. Default: `now()`. |
| `expires` | TIMESTAMPTZ | No | When the sign-in ends: 7 days later. |
| `authenticated` | TIMESTAMPTZ | Yes | When the sign-in provider checked who the user is. NULL if that isn't known. Setting up codes needs a recent one. |

| Index | Columns | Type | Purpose |
|-------|---------|------|---------|
| `site_sessions_pkey` | `token_hash` | B-tree (unique) | The check on each request |
| `idx_site_sessions_owner` | `owner_id` | B-tree | Deleting a user's expired sessions |

RLS: enabled and forced. A user's rows can be read, added and deleted, never changed. A request can also read or delete the one row whose hash it presents, because the server has to find a session before it knows whose it is.

## Table: `one_time_codes`

The codes a user approves requests with on the site, one row per user. Used only if `AWARENESS_SITE_CODES_KEY` is set. `mcp-awareness-user export` says only whether codes are set up; `reset-codes` and `delete` delete the row.

| Column | Type | Nullable | Description |
|--------|------|----------|-------------|
| `owner_id` | TEXT | No | Primary key. Whose codes they are. |
| `secret` | TEXT | Yes | What the authenticator app's codes are made from, encrypted (AES-256-GCM) with a key that isn't in the database. NULL until codes are set up. |
| `last_step` | BIGINT | No | The 30-second step of the last code used. Codes from that step or earlier no longer work. Default: `0`. |
| `backup_codes` | JSONB | No | Keyed hashes (HMAC-SHA-256) of the backup codes that are left. Default: `[]`. |
| `pending_secret` | TEXT | Yes | The new app's secret while it's being set up, encrypted in the same way. |
| `pending_expires` | TIMESTAMPTZ | Yes | When that setup ends: 30 minutes after it began. |
| `wrong_tries` | INTEGER | No | Wrong codes in a row. Default: `0`. |
| `locked_until` | TIMESTAMPTZ | Yes | After five wrong codes: until when none is accepted. |

RLS: enabled and forced, with the usual policy: only the user's own row.

## Table: `embeddings`

Stores vector embeddings for semantic search. One embedding per entry per model.

| Column | Type | Nullable | Default | Description |
|--------|------|----------|---------|-------------|
| `id` | `SERIAL` | NO | auto | Row ID |
| `owner_id` | `TEXT` | NO | — | Owner identifier. Denormalized for direct query scoping and RLS. |
| `entry_id` | `TEXT` | NO | — | FK → `entries.id` (`ON DELETE CASCADE`) |
| `model` | `TEXT` | NO | — | Embedding model name (e.g., `granite-embedding:278m`) |
| `dimensions` | `INTEGER` | NO | — | Vector dimension count (e.g., 768) |
| `text_hash` | `TEXT` | NO | — | SHA-256 of embedded text (staleness detection) |
| `embedding` | `VECTOR(N)` | NO | — | pgvector embedding (N = `AWARENESS_EMBEDDING_DIMENSIONS`, default 768) |
| `created` | `TIMESTAMPTZ` | NO | `now()` | When this embedding was generated |

**Constraints:** `UNIQUE (entry_id, model)` — one embedding per entry per model, upsert on conflict.

### Indexes

| Index | Columns | Type | Purpose |
|-------|---------|------|---------|
| `idx_embeddings_owner` | `owner_id` | B-tree | Filter by owner |
| `idx_embeddings_entry` | `entry_id` | B-tree | Look up embeddings for a specific entry |
| `idx_embeddings_vector_hnsw` | `embedding` | HNSW (`vector_cosine_ops`) | Approximate nearest neighbor search. No query uses it since #426 made `search` scan exactly (#429) |

### Notes

- Embeddings are generated fire-and-forget on write (never blocks the response)
- Suppression entries are not embedded (short-lived, not worth searching)
- The `text_hash` column enables detection of stale embeddings after entry updates. The hash is a SHA-256 digest of the string produced by `compose_embedding_text()` in `embeddings.py`. A background check, after a start and then at most hourly while the server is used, compares it with a hash of the entry's current text and re-embeds the entry if they differ. `backfill_embeddings` does the same on demand. Because the hash is derived from the composed text, any change to `compose_embedding_text()` (new fields, reordered fields, different separators) invalidates **all** stored hashes and triggers a one-time mass re-embedding. This is by design — embeddings always reflect the current composition logic
- `ON DELETE CASCADE` ensures embeddings are cleaned up when entries are deleted
- Requires `AWARENESS_EMBEDDING_PROVIDER=ollama` to activate (optional)
- **Dimension constraint**: The `VECTOR` column dimension is configured via `AWARENESS_EMBEDDING_DIMENSIONS` (default: 768, matching `granite-embedding:278m`). The inline DDL uses this value at table creation time. The initial Alembic migration hardcodes 768 — existing deployments that need a different dimension require a new migration. The dimension must match the embedding model's output size.

## Table: `session_registry`

Stores active MCP sessions for cross-node persistence and recovery. Feature-gated by `AWARENESS_SESSION_DATABASE_URL`. When the session database is unreachable, the server degrades gracefully to in-memory session state.

| Column | Type | Nullable | Description |
|--------|------|----------|-------------|
| `session_id` | TEXT | No | Primary key. MCP session identifier (uuid4 hex). |
| `owner_id` | TEXT | No | Owner from JWT `sub` claim (or default owner for unauthenticated connections). |
| `node` | TEXT | Yes | Node name that created the session (`AWARENESS_SESSION_NODE_NAME`, defaults to hostname). |
| `protocol_version` | TEXT | Yes | MCP protocol version negotiated during `initialize`. |
| `capabilities` | JSONB | No | Client capabilities from the `initialize` request. Default: `{}`. |
| `client_info` | JSONB | No | Client info (name, version) from the `initialize` request. Default: `{}`. |
| `created_at` | TIMESTAMPTZ | No | When the session was first registered. Default: `now()`. |
| `last_seen` | TIMESTAMPTZ | No | Last request time. Debounced — updated at most once per 30 seconds. Default: `now()`. |
| `expires_at` | TIMESTAMPTZ | No | Sliding expiry timestamp. Extended by `AWARENESS_SESSION_TTL` seconds on each touch. |

### Lifecycle

- Sessions are registered on MCP `initialize` and touched on every subsequent request.
- Touch is debounced to avoid write amplification on high-frequency clients.
- Expired sessions (`expires_at < now()`) are cleaned up by the background `_cleanup_expired` thread.
- When a request arrives with an unknown session ID, the middleware checks `session_redirects` for a cross-node recovery mapping before re-initializing.

## Table: `session_redirects`

Short-lived redirect table used during rolling deploys and cross-node session recovery. When a node re-initializes a session originally created on another node, it records a mapping from the old session ID to the new one.

| Column | Type | Nullable | Description |
|--------|------|----------|-------------|
| `old_session_id` | TEXT | No | Primary key. The session ID the client is presenting. |
| `new_session_id` | TEXT | No | The replacement session ID assigned by the recovering node. |
| `created_at` | TIMESTAMPTZ | No | When the redirect was created. Default: `now()`. |
| `expires_at` | TIMESTAMPTZ | No | Grace period expiry (default: 5 minutes after creation). Expired redirects are auto-purged. |

### Notes

- Redirects are consumed by the ASGI middleware when a client presents a session ID not in `session_registry`.
- The client is transparently re-initialized with the new session ID; the redirect is recorded for audit purposes.
- Short expiry (5 min) limits storage overhead. Clients that reconnect after the grace period are re-initialized fresh.

## Conventions

### Entry relationships (`related_ids`)

An entry can be linked to others. Their IDs are in `related_ids`, in its `data`:

```json
{
  "description": "Decided to go Postgres-only",
  "related_ids": ["abc-123", "def-456"]
}
```

- **Setting links:** `remember`, `learn_pattern`, `add_context`, `remind` and `create_record` take `related_ids` when saving. `update_entry` replaces the whole list, and `[]` removes it. Saving again over a `logical_key` without `related_ids` keeps the links. Earlier links stay in the `changelog`.
- **Limits:** every ID has to be one of the owner's entries (one in the trash counts), or nothing is saved. At most 50 links per entry.
- **Finding them:** `get_related` returns the entries this one names, and those that name it (`data->'related_ids' @> '["entry-id"]'::jsonb`). It leaves out entries in the trash, and links work again once the entry is restored. An ID whose entry was purged stays in the list and finds nothing, and the list can still be saved again.

Use cases: decision → context, intention → action, note → note ("see also").

## Backend details

- **Version:** PostgreSQL 17 recommended (matches RDS support, pgvector 0.8.1)
- **Driver:** psycopg (sync) — matches the synchronous Store protocol. Auto-healing connection property with 30s health check debounce — dead connections reconnect transparently after Postgres restarts.
- **Tags/data stored as:** JSONB columns, queried via `jsonb_array_elements_text()` and GIN-indexed `@>` containment
- **GIN index** on `tags` column for fast tag containment queries
- **pgvector extension:** Installed via `pgvector/pgvector:pg17` Docker image. Used by the `embeddings` table for vector similarity search.
- **WAL level:** `wal_level=logical` configured for Debezium CDC readiness and logical replication
- **Replication slots:** `max_replication_slots=4` for future replication/CDC
- **Background cleanup:** Daemon thread with its own psycopg connection, debounced (10s), with alive-check guard to prevent thread accumulation
- **Connection string:** Configured via `AWARENESS_DATABASE_URL`. Accepts URL format (`postgresql://user:pass@host:5432/db`) or psycopg DSN format (`host=X dbname=Y user=Z password=W`). If using DSN format in an env file sourced by the shell, **the value must be quoted** to prevent space-splitting (e.g., `AWARENESS_DATABASE_URL="host=db dbname=awareness user=u password=p"`)
- **Docker image:** `pgvector/pgvector:pg17` (PostgreSQL 17 with pgvector pre-installed)
- **Schema migrations:** Managed by Alembic (raw SQL, no ORM). Migration files in `alembic/versions/`. Run `mcp-awareness-migrate` or `alembic upgrade head`. Version tracked in `alembic_version` table.

### RDS compatibility

The PostgreSQL backend is designed for a clean migration path to AWS RDS:

- **All extensions used are RDS-compatible:** pgvector, pg_trgm, btree_gin, pg_cron
- **TimescaleDB intentionally avoided** (not available on RDS due to license restrictions)
- **Logical replication** supported via `wal_level=logical` (RDS parameter group setting)
- **Migration:** `pg_dump` / `pg_restore` with `CREATE EXTENSION` statements
- **No unlogged tables, no large objects** — replication-safe by design

---

Part of the [<img src="../docs/branding/awareness-logo-32.svg" alt="Awareness logo — a stylized eye with radiating signal lines" height="20"> Awareness](https://github.com/cmeans/mcp-awareness) ecosystem. © 2026 Chris Means
