<!-- SPDX-License-Identifier: AGPL-3.0-or-later | Copyright (C) 2026 Chris Means -->
<p align="center">
  <img src="docs/branding/awareness-logo-wordmark.svg" alt="awareness" width="400">
</p>

<p align="center">
  <a href="https://github.com/cmeans/mcp-awareness/actions/workflows/ci.yml"><img src="https://github.com/cmeans/mcp-awareness/workflows/CI/badge.svg" alt="CI"></a>
  <a href="https://codecov.io/gh/cmeans/mcp-awareness"><img src="https://codecov.io/gh/cmeans/mcp-awareness/branch/main/graph/badge.svg" alt="codecov"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.11%2B-blue" alt="Python 3.11+"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-blue" alt="License"></a>
  <a href="https://ghcr.io/cmeans/mcp-awareness"><img src="https://img.shields.io/badge/docker-ghcr.io-blue" alt="Docker"></a>
</p>

> **Your AI's memory shouldn't be locked to one app. It should follow you everywhere.**

> [!NOTE]
> Early-stage but actively deployed, in daily use across Claude.ai, Claude Code, and Claude Desktop. See [Current status](#current-status) for what's working and what's planned.

## What this is

`mcp-awareness` is shared memory for every AI you use. Any AI assistant can store and retrieve knowledge through it using the open [Model Context Protocol](https://modelcontextprotocol.io/) (MCP). Self-host it today, or use the managed service when it launches. It works with any MCP-compatible client — Claude (all platforms), Cursor, VS Code, and more.

**The problem:** Every AI platform keeps its own memory silo. What you teach Claude doesn't exist in ChatGPT. Your desktop assistant's context doesn't follow you to mobile. Switch platforms, and you start over.

**The fix:** Externalize that knowledge into a service you control. Tell one AI about your infrastructure, your projects, your preferences — and every AI knows it. Permanently, portably, privately.

### What this looks like in practice

<img src="docs/images/android-briefing-demo.png" alt="Claude on Android surfacing an awareness briefing" width="220" align="right">

This morning, you drafted a plan with Claude on your phone during a commute. Back at your desk, Claude Desktop already had the context — you refined the engineering approach together. You moved to Claude Code for implementation and deployment, updating shared project status so every platform knows what happened. No copy-paste. No "remember what we discussed." The knowledge just follows you.

Tell one AI about your infrastructure, your preferences, or a design decision — and every AI knows it. Correct a mistake on your phone, and your desktop assistant never repeats it. That cross-platform continuity works today.

The store also provides ambient awareness: a collation engine applies learned patterns and suppressions, and your AI receives a compact briefing (~200 tokens if all is clear, ~650 with many reminders) at the start of each conversation. If something needs attention, it says so. If not, silence — and that silence is the product.

<br clear="both">

## How it started

What started as a homelab monitoring experiment turned into a portable knowledge layer for your entire life. The [original LinkedIn post](https://www.linkedin.com/posts/cmeans_mcp-modelcontextprotocol-platformengineering-activity-7440439710315098112-Fstj) tells the origin story.

<details>
<summary>The full origin story</summary>

This project began with a single memory instruction in Claude.ai:

> *"On the first turn of each conversation, call `synology-admin:get_resource_usage`. If CPU > 90%, RAM > 85%, any disk > 90% busy, or network/disk I/O looks abnormally high, briefly mention it as an FYI before responding."*

That worked surprisingly well. Infrastructure awareness surfaced inline during unrelated conversations. The AI applied contextual judgment — it knew the NAS was a seedbox, so it didn't flag normal seeding activity. Conversational tuning worked too: "don't bug me until it's 97%" adjusted behavior immediately.

But it had obvious limits. Diagnostics weren't captured at detection time. There was no structural detection — if a key process stopped, every metric looked *better*, and nothing alerted. Knowledge lived in platform-locked memory. It only worked with one system, on one platform.

</details>

Today it's a portable knowledge store that tracks personal facts, project history, design decisions, and intentions alongside infrastructure monitoring. As edge providers come online, it will extend to calendars, location, health, and more — but the core store and cross-platform continuity work now.

## Core capabilities

### Shared knowledge store

Any AI can write knowledge. Any AI can read it. Knowledge accumulates through conversation, not configuration:

- **`remember`** — store permanent knowledge (still true in 30 days?): personal facts, project notes, design decisions
- **`add_context`** — store temporal knowledge that auto-expires (happening now, will become stale?)
- **`learn_pattern`** — record if/then rules for alert matching (when X happens, expect Y)
- **`update_entry`** — modify entries in place with automatic changelog tracking
- **`get_knowledge`** — retrieve by source, tags, or entry type with optional change history

This is the key differentiator from platform-specific memory: the knowledge belongs to *you*, not to Claude, ChatGPT, or any single tool.

### Cross-platform continuity

Every AI you use shares the same knowledge base. Plan on your phone, implement on your laptop, review from your desktop — context follows automatically. Your AIs can also maintain shared project status, so any platform knows what's been done and what's next.

### Intentions — todos that manage themselves

Create a todo, reminder, or planned action from any platform. Intentions have a lifecycle — pending → fired → active → completed — and agents advance them through conversation. Time-based intentions fire automatically at `deliver_at` timestamps. As signal sources come online (GPS, calendar), intentions will also fire based on location and context.

### Knowledge that outlives you

Over time, your awareness store becomes a living estate document — financial accounts, insurance details, medical info, system access, family contacts. Not because you sat down to write a manual, but because you asked your AI to remember important details as you mentioned them. If you weren't here tomorrow, someone could find what they need.

### Ambient awareness

Your AI receives a compact briefing (~200 tokens if all is clear, ~650 with many reminders) at the start of each conversation. The collation engine applies learned patterns and active suppressions, then decides what to surface. If something needs attention, it mentions it. Otherwise, silence — and that silence is the product, confirming that everything was checked and nothing needs you.

For infrastructure monitoring, three layers of detection apply:

| Layer | Question | Catches |
|-------|----------|---------|
| **Threshold** | "Is this number too high?" | CPU > 90%, disk > 95% full |
| **Baseline** | "Is this abnormal for THIS system?" | Deviation from rolling average |
| **Knowledge** | "Does this match what I expect?" | Process stopped, replication stalled, unexpected quiet |

The third layer is where the value is. Knowledge accumulates through conversation, not YAML.

### Safe data management

Soft delete with 30-day trash retention. Bulk deletes show a dry-run count and require confirmation before committing. Restore from trash at any time. In-place updates track all changes in a changelog. No data is permanently destroyed without a retention period.

### Store introspection

`get_stats` shows entry counts by type and lists all sources — so your AI can decide whether to pull everything or filter first. It lists your registered schemas with their number of records. It also counts how often each tool was called in the last 30 days (or since a time you pass), with list-mode and full calls counted separately, and how many calls each agent or app made. `get_tags` lists all tags with usage counts, preventing tag drift across platforms (e.g., one AI tagging `"infrastructure"` while another uses `"infra"`).

## Architecture

```mermaid
flowchart TB
    subgraph Clients["Any MCP Client"]
        A1["Claude.ai"]
        A2["Claude Code"]
        A3["Claude Desktop"]
        A4["Cursor / VS Code / ..."]
    end

    subgraph Security["Cloudflare Edge"]
        WAF["WAF (path filter)"]
        TLS["TLS + Tunnel"]
    end

    subgraph Signals["Signal Sources (planned)"]
        direction TB
        S1["📅 Calendar"]
        S2["📍 GPS / Location"]
        S3["💬 SMS / Messaging"]
        S4["🏠 Home Assistant"]
        S5["🖥️ NAS / Docker / CI"]
    end

    subgraph Server["mcp-awareness"]
        direction LR
        Store["Store\n(Postgres + pgvector)"]
        Collator["Collator\n• patterns\n• suppressions\n• intentions"]
        Briefing["Briefing\n~200-650 tokens"]
        Store --> Collator --> Briefing
    end

    Clients <-- "MCP\n(stdio or HTTPS)" --> Security
    Security <--> Server
    Signals -- "remember\nadd_context\nremind" --> Server
```

## Quick start

### Try the demo (easiest)

One script, three containers, a public URL. No account needed.

```bash
curl -sSL https://raw.githubusercontent.com/cmeans/mcp-awareness/main/install-demo.sh | bash
```

> **Prefer to review the script first?** [View it on GitHub](https://github.com/cmeans/mcp-awareness/blob/main/install-demo.sh), then download and run locally.

This starts the Awareness server, Postgres, and a Cloudflare quick tunnel. You'll get a public URL and ready-to-paste config snippets for all major MCP clients. The instance comes pre-loaded with demo data — your AI will discover it automatically.

> **Note:** The tunnel URL is ephemeral — it changes on restart. For a stable URL, see the [Deployment Guide](docs/deployment-guide.md).

> **Model matters:** Best experience with Claude Sonnet 4.6 or Opus 4.6. Smaller models (Haiku, GPT-4o-mini) may not follow MCP prompts reliably.

### Local development

```bash
git clone https://github.com/cmeans/mcp-awareness.git
cd mcp-awareness
git checkout "$(git describe --tags --abbrev=0)"   # the latest release, which the Docker image matches
docker compose up -d mcp-awareness
```

The server is running on port 8420. Point any MCP client at `http://localhost:8420/mcp`.

### Connect your AI

**Claude Desktop / Claude Code** (local):
```json
{
  "mcpServers": {
    "awareness": {
      "url": "http://localhost:8420/mcp"
    }
  }
}
```

**Claude.ai** (remote, requires [Deployment Guide](docs/deployment-guide.md) setup):
1. Settings → Connectors → Add custom connector
2. Name: `awareness`
3. URL: `https://your-domain.com/your-secret/mcp`
4. Leave OAuth fields blank

### Configuration

#### Server

| Variable | Default | Description |
|----------|---------|-------------|
| `AWARENESS_TRANSPORT` | `stdio` | Transport: `stdio` or `streamable-http` |
| `AWARENESS_HOST` | `0.0.0.0` | Bind address (HTTP mode) |
| `AWARENESS_PORT` | `8420` | Port (HTTP mode) |
| `AWARENESS_DATABASE_URL` | _(required)_ | PostgreSQL connection string. The Compose files set it for their own Postgres. Accepts URL format (`postgresql://user:pass@host:5432/db`) or psycopg DSN format (`host=X dbname=Y user=Z password=W`). **If using DSN format in an env file, quote the value** — unquoted spaces cause the shell to split it into separate assignments. Example: `AWARENESS_DATABASE_URL="host=db dbname=awareness user=awareness password=secret"` |
| `AWARENESS_MOUNT_PATH` | _(none)_ | Secret path prefix for access control (e.g., `/my-secret`). When set, only `/<secret>/mcp` is served; all other paths return 404. Use with a Cloudflare WAF rule. |

#### Embedding (optional)

| Variable | Default | Description |
|----------|---------|-------------|
| `AWARENESS_EMBEDDING_PROVIDER` | _(none)_ | Set to `ollama` to enable the vector branch of hybrid search. Without it, `search` uses FTS only and `backfill_embeddings` is unavailable. |
| `AWARENESS_EMBEDDING_MODEL` | `granite-embedding:278m` | Ollama model name for embeddings. Must match the model pulled in the Ollama container. |
| `AWARENESS_OLLAMA_URL` | `http://ollama:11434` | Ollama API endpoint. Default works with Docker Compose; change for external Ollama instances. |
| `AWARENESS_EMBEDDING_DIMENSIONS` | `768` | Vector dimensions. Must match the model output. Only change if using a non-default model. |
| `AWARENESS_SEARCH_MIN_SIMILARITY` | _(none)_ | Relevance cutoff for every `search` that doesn't pass its own `min_similarity`, per embedding model: `model=cutoff`, from 0 to 1, comma-separated. Without an entry for the current model, no cutoff is applied. A cutoff marks results below it (`below_cutoff`), unless they contain every word of the query, and never drops one. Entries with no embedding are found only by their words, so they aren't marked; run `backfill_embeddings` so they can be found by meaning too. |

#### Authentication (optional)

| Variable | Default | Description |
|----------|---------|-------------|
| `AWARENESS_AUTH_REQUIRED` | `false` | Set to `true` to require Bearer tokens on all requests |
| `AWARENESS_MAX_CONCURRENT_PER_OWNER` | `10` | How many requests one user's agents can have in progress at once, on each server process. More get a 429 |
| `AWARENESS_MAX_STREAMS_PER_OWNER` | `50` | How many listening streams one user can have open, on each server process. An agent can keep one open for as long as it's connected |
| `AWARENESS_JWT_SECRET` | _(required for self-signed)_ | JWT signing secret. Generate with `mcp-awareness-secret` |
| `AWARENESS_JWT_ALGORITHM` | `HS256` | JWT signing algorithm |
| `AWARENESS_DEFAULT_OWNER` | _(system username; `awareness` in the Docker image)_ | Whose entries they are when nobody is signed in |

#### OAuth provider (optional)

| Variable | Default | Description |
|----------|---------|-------------|
| `AWARENESS_OAUTH_ISSUER` | _(required for OAuth)_ | OIDC issuer URL (e.g., WorkOS AuthKit domain) |
| `AWARENESS_OAUTH_AUDIENCE` | _(optional)_ | Expected `aud` claim in tokens |
| `AWARENESS_OAUTH_JWKS_URI` | `{issuer}/.well-known/jwks.json` | Override JWKS endpoint; the provider's userinfo endpoint is then not used |
| `AWARENESS_OAUTH_USER_CLAIM` | `sub` | JWT claim to use as owner_id |
| `AWARENESS_OAUTH_AUTO_PROVISION` | `false` | Auto-create user on first valid OAuth login. If `false`, someone without a user record is refused |
| `AWARENESS_OAUTH_REQUIRE_VERIFIED_EMAIL` | `true` | Match users by email only if the provider says the email is verified |
| `AWARENESS_OAUTH_PROXY` | `false` | Enable OAuth proxy workaround for Claude Desktop/Claude.ai |
| `AWARENESS_OAUTH_PROXY_BAN_DURATION` | `3600` | Auto-ban duration (seconds) for bogus OAuth requests |
| `AWARENESS_OAUTH_PROXY_IP_HEADERS` | `CF-Connecting-IP,X-Real-IP` | Headers that hold the caller's address, first match wins; used by the OAuth proxy and to limit named keys that don't work. Name only one your own proxy sets: see the [Auth Setup Guide](docs/auth-setup.md#mcp-awareness-token) |
| `AWARENESS_OAUTH_PROXY_RATE_AUTHORIZE` | `60` | Max `/authorize` requests per minute per IP |
| `AWARENESS_OAUTH_PROXY_RATE_TOKEN` | `60` | Max `/token` requests per minute per IP |
| `AWARENESS_OAUTH_PROXY_RATE_REGISTER` | `30` | Max `/register` requests per minute per IP |
| `AWARENESS_OAUTH_PROXY_RATE_WINDOW` | `60` | Rate limit sliding window in seconds |
| `AWARENESS_PUBLIC_URL` | _(empty)_ | Public base URL for this server (e.g., `https://mcpawareness.com`). Required when behind a reverse proxy or Cloudflare Tunnel so that `/.well-known/oauth-protected-resource` returns the correct `resource` URL. |

See the [Auth Setup Guide](docs/auth-setup.md) for complete configuration instructions.

#### The site, approval requests and the REST API

| Variable | Default | Description |
|----------|---------|-------------|
| `AWARENESS_REST_ENABLED` | `false` | When `true`, scripts can use the [REST API](docs/rest-api.md) at `/api/v1/`, next to `/mcp`. Needs `AWARENESS_AUTH_REQUIRED=true`. |
| `AWARENESS_APPROVALS` | `false` | When `true`, adds three tools with which an agent can ask the user to approve something: `request_approval`, `get_approval_requests` and `cancel_approval_request`. The user answers on the site (`AWARENESS_SITE_URL`). For trying it out: the only action so far is a test that changes nothing. |
| `AWARENESS_SITE_URL` | _(empty)_ | The address of the site, where people manage their agents and keys and approve requests, for example `https://my.example.com`. It needs an address of its own. Empty: no site. People sign in there first: see the [Auth Setup Guide](docs/auth-setup.md#the-site). |
| `AWARENESS_SITE_CLIENT_ID` | _(required for the site)_ | The site's client ID at your sign-in provider |
| `AWARENESS_SITE_CLIENT_SECRET` | _(required for the site)_ | Its client secret |
| `AWARENESS_SITE_CODES_KEY` | _(empty)_ | Encrypts what people's authenticator codes are made from. At least 32 characters: make one with `mcp-awareness-secret`, and keep a copy outside the server. If it's lost or changed, nobody's codes work until you put it back or reset them: see the [Auth Setup Guide](docs/auth-setup.md#codes). Empty: no codes. |

#### Session persistence (optional)

| Variable | Default | Description |
|----------|---------|-------------|
| `AWARENESS_STATELESS_HTTP` | `false` | When `true`, uses stateless HTTP mode — fresh transport per request, no session tracking. Eliminates session drop / 409 issues. Recommended for production. |
| `AWARENESS_SESSION_DATABASE_URL` | _(none)_ | Postgres DSN for session database. Ignored when `AWARENESS_STATELESS_HTTP=true`. If unset in stateful mode, session registry is disabled and sessions are in-memory only. |
| `AWARENESS_SESSION_TTL` | `1800` | Session expiry in seconds (30 min). Sliding window — extended on each request. |
| `AWARENESS_SESSION_POOL_MIN` | `1` | Min connection pool size for the session database. |
| `AWARENESS_SESSION_POOL_MAX` | `5` | Max connection pool size for the session database. |
| `AWARENESS_MAX_SESSIONS_PER_OWNER` | `10` | Maximum active sessions per owner. New session requests are rejected with 429 when the limit is reached. |
| `AWARENESS_SESSION_NODE_NAME` | _(hostname)_ | Identifies this node in the registry. Used for cross-node recovery logging. |

#### Docker Compose

| Variable | Default | Description |
|----------|---------|-------------|
| `POSTGRES_PASSWORD` | `awareness-dev` | Postgres password. Change for any non-demo deployment. If it contains `'` or `\`, set `AWARENESS_DATABASE_URL` yourself too. |
| `AWARENESS_PG_DATA` | `~/awareness-pg` | Host path for Postgres data volume. |
| `AWARENESS_PG_CPUS` | `2.0` | The most CPUs Postgres may use in the Compose files. Lower values slow down `search`, most of all several at once: with about 9,600 entries, ten at once took about 0.4 s each with 2 CPUs, 0.8 s with 1 and 1.4 s with 0.5. If Docker has only one CPU, set it to `1`, or Postgres won't start; `docker info --format '{{.NCPU}}'` shows how many it has (on Docker Desktop, that's its own CPU setting). |
| `AWARENESS_OLLAMA_DATA` | `~/awareness-ollama` | Host path for Ollama model cache volume. |
| `CLOUDFLARED_CONFIG` | `~/.cloudflared` | Path to cloudflared config directory (named tunnel). |
| `CLOUDFLARED_CREDS` | _(required for named tunnel)_ | Path to tunnel credentials JSON file. |

### Development

Development uses [uv](https://docs.astral.sh/uv/getting-started/installation/), which installs the versions pinned in `uv.lock`.

```bash
uv sync --locked --extra dev    # install the locked versions, with dev dependencies, into .venv
source .venv/bin/activate
python -m pytest tests/    # run tests
ruff check src/ tests/     # lint
mypy src/mcp_awareness/    # type check
```

#### Benchmarks

`benchmarks/semantic_search_bench.py` measures semantic search latency across scale tiers (500–10K entries), filter combinations, and concurrency levels. It creates an isolated database, generates synthetic data, embeds via Ollama, and cleans up after itself.

From a checkout, with the Compose stack running with its `embeddings` profile and the default `POSTGRES_PASSWORD`:

```bash
docker run --rm --network mcp-awareness_default -v "$(pwd)":/app -w /app -e UV_PROJECT_ENVIRONMENT=/tmp/venv "ghcr.io/astral-sh/uv:$(bash scripts/uv-version.sh)-python3.13-trixie-slim" uv run --locked --extra dev python benchmarks/semantic_search_bench.py
```

The script's first run (2026-03-27: P50 under 4 ms from 500 to 10K entries) predates 0.19.0, whose `search` compares the query with every entry instead of using an approximate index that missed the closest ones ([#426](https://github.com/cmeans/mcp-awareness/issues/426)). See the [benchmark script](benchmarks/semantic_search_bench.py) for configuration and methodology.

[Search quality and speed](docs/search-performance.md) compares 0.19.0 with 0.18.4 on a real store. In short, search finds more, and other requests wait much less while searches run. But a single search takes longer, about twice as long in our main test, and slows down as the store grows.

## Tools

The server exposes 32 MCP tools. Clients that support MCP resources also get 6 read-only resources, but since not all clients surface resources, every resource has a tool mirror.

### Read tools

| Tool | Description |
|------|-------------|
| `get_briefing` | Compact awareness summary (~200 tokens all-clear, ~650 with many reminders). Call at conversation start. Pre-filtered through patterns and suppressions. |
| `get_alerts` | Active alerts, optionally filtered by source. Drill-down from briefing. |
| `get_status` | Full status for a specific source including metrics and inventory. |
| `get_knowledge` | Knowledge entries: patterns, context, preferences and notes, or any other type named in `entry_type` (such as `record`). Filter by source, tags, entry_type, since/until, created_after/created_before, learned_from. Expired entries are left out unless `include_expired` is true. `hint` param re-ranks each page of results by semantic similarity (within the page, not across all results). |
| `get_suppressions` | Active alert suppressions with expiry times and escalation settings. |
| `get_stats` | Entry counts by type, list of sources, total count, registered schemas with their number of records, and call counts and reply sizes (in characters) per tool (list and full counted separately) and per agent or app (`since` sets the start, default 30 days). Call before `get_knowledge` to decide whether to filter. |
| `get_tags` | All tags in use with usage counts. Use to discover existing tags and prevent drift. |
| `get_intentions` | Pending/active intentions, optionally filtered by state, source, tags, or ID. The briefing and `mode="list"` shorten long goals; ask by `entry_id` for the whole one. |
| `get_reads` | Read history for entries — who read what, when, from which platform. |
| `get_actions` | Action history — what was done because of an entry. |
| `get_unread` | Entries with zero reads. Cleanup candidates or missed knowledge. |
| `get_activity` | Combined read + action feed, chronological. |
| `get_related` | The entries linked to one entry, in both directions. Links are set with `related_ids` when saving or updating an entry. |
| `search` | Hybrid search — finds entries by meaning (vector) and by exact terms (FTS), fused via Reciprocal Rank Fusion. Combines with tag/source/type/date filters. Expired entries are left out unless `include_expired` is true. Marks results below a relevance cutoff (except those with every word of the query), set per search (`min_similarity`) or for the server. The vector branch needs an embedding provider; without one, results match by words only and the reply says so (`degraded`). |
| `semantic_search` | Deprecated alias for `search`. Will be removed in a future release. |

### Write tools

| Tool | Description |
|------|-------------|
| `report_status` | Report system status. Called periodically by edge processes. Upserts one entry per source; stale if TTL expires without refresh. |
| `report_alert` | Report or resolve an alert. Captures diagnostics at detection time. Levels: `warning`, `critical`. Types: `threshold`, `structural`, `baseline`. |
| `remember` | Store permanent knowledge — facts still true in 30 days. Optional `content` payload with MIME `content_type`. Default choice for personal facts, project notes, design decisions. |
| `add_context` | Store temporal knowledge that auto-expires (default 30 days). Use for current events, milestones, or temporary states that will become stale. |
| `learn_pattern` | Record an if/then operational rule with conditions/effects for alert matching. Use only when there's a clear "when X happens, expect Y" relationship. |
| `set_preference` | Set a portable presentation preference (e.g., `alert_verbosity`, `check_frequency`). Upserts by key + scope. |
| `suppress_alert` | Suppress alerts by source/tags/metric, or all of them with `everything=true`. Time-limited with escalation override — critical alerts can break through. |
| `remind` | Create a todo, reminder, or planned action. Optional `deliver_at` timestamp for time-based surfacing. Intentions have a lifecycle: pending → fired → active → completed. |
| `update_intention` | Transition an intention state: pending → fired → active → completed/snoozed/cancelled. |
| `acted_on` | Log that you took action because of an entry. Tags inherited from the entry. |
| `register_schema` | Define a typed data contract using JSON Schema Draft 2020-12. Schemas are immutable after registration; family + version become logical_key. Per-owner with `_system` fallback for shared built-in shapes. |
| `create_record` | Write a validated data entry conforming to a registered schema. Records pin exact schema version and re-validate on content update. Validation errors include every failure with structured envelope. |

### Data management tools

| Tool | Description |
|------|-------------|
| `update_entry` | Update an entry in place (note, pattern, context, preference, intention, record; record content is re-validated against its schema). Tracks changes in `changelog`. Status, alert, suppression and schema entries can't be updated. |
| `delete_entry` | Soft-delete entries (30-day trash). By ID, or by tags, source and type: an entry has to match all that are given. Bulk deletes require `confirm=True` (dry-run by default). |
| `restore_entry` | Restore soft-deleted entries from the trash, by ID or tags. If one can't come back, such as when its `logical_key` was used again, it stays there and the reply says why. |
| `get_deleted` | List all entries in trash with IDs for restore. |
| `backfill_embeddings` | Generate embeddings for entries that don't have one yet, and re-embed stale entries whose content changed. The server also does this by itself in the background. Requires embedding provider. |

See the [Data Dictionary](docs/data-dictionary.md) for full schema documentation.

## Security

The awareness store may contain personal information. Securing the endpoint is not optional.

| Layer | Purpose | When to use |
|-------|---------|-------------|
| **Cloudflare WAF** | Blocks unauthorized traffic at the edge | All deployments |
| **Secret path** | Server returns 404 for requests without the path prefix | All deployments |
| **Named keys** | A revocable key for each agent, script or service | Programmatic access |
| **OAuth 2.1** | External provider (WorkOS, Auth0, etc.) with per-user isolation | Multi-user deployments |

For single-user deployments, secret path + WAF is sufficient. For multi-user, enable OAuth — see the [Auth Setup Guide](docs/auth-setup.md).

### Reporting a vulnerability

If you believe you've found a security issue in `mcp-awareness`, please do **not** file a public issue. See [`SECURITY.md`](SECURITY.md) for the disclosure process, response-time expectations, scope, and safe-harbor terms.

## Current status

**Working end-to-end** — deployed on `mcpawareness.com` via Cloudflare Tunnel with WAF protection. Tested with Claude (all platforms), Cursor, and VS Code.

### Getting started
- **One-line demo install** — `curl | bash` sets up Awareness + Postgres + Cloudflare quick tunnel with pre-loaded demo data and a `getting-started` prompt that personalizes your instance
- **Published Docker images** — `ghcr.io/cmeans/mcp-awareness` (GHCR) and Docker Hub, auto-built on release tags
- **Optional embedding provider** — add `AWARENESS_EMBEDDING_PROVIDER=ollama` and `docker compose --profile embeddings up -d` to enable the vector branch of hybrid search. FTS works without it
- **CLI tools** — `mcp-awareness-user` (user management), `mcp-awareness-agent` (register the agents, scripts and services that act for a user), `mcp-awareness-key` (keep a key in the password store of the agent's own computer), `mcp-awareness-token` (named, revocable keys for them; JWT generation), `mcp-awareness-secret` (signing secret generation), `mcp-awareness-register-schema` (seed `_system`-owned schemas at deploy time)
- **A site for people** (off by default) — add agents, make and cancel their keys with a code from an authenticator app, and see how much each one changed. Approving what agents ask for is being built
- **A small REST API** (off by default) — scripts, Home Assistant and phone shortcuts can save notes, reminders, statuses and alerts, and read the briefing: see [the guide](docs/rest-api.md)

### Knowledge store
- `remember`, `learn_pattern`, `add_context`, `set_preference` with filtered retrieval
- Idempotent upserts via `logical_key` — same source + key updates in place with changelog tracking
- In-place updates with changelog tracking (`update_entry` + `include_history`)
- General-purpose notes with optional content payload and MIME type
- Per-entry language support — optional `language` parameter (ISO 639-1) on write tools, auto-detection via lingua-py, `simple` fallback for unsupported languages
- `get_knowledge` language filter — query entries by their detected language
- Unsupported-language alerts — info-level alerts fire when lingua detects a language without a Postgres regconfig, signaling demand for future language support
- Store introspection: `get_stats` for entry counts, schemas and tool-call counts and reply sizes, `get_tags` for tag discovery
- Soft delete with 30-day trash, dry-run confirmation for bulk operations
- Delete and restore by tags with AND logic
- Pagination (`limit`/`offset`) on list queries, at most 200 entries at once
- Links between entries: set with `related_ids`, found in both directions with `get_related`
- **Schema + record entry types** — typed data contracts via JSON Schema Draft 2020-12 (`register_schema`), with records (`create_record`) that validate on write and re-validate on update. Schemas are immutable; family + version form the `logical_key`. Per-owner storage with a shared `_system` namespace for built-in shapes. Schema deletion blocked while live records reference a version

### Hybrid search
- `search` tool — hybrid vector + full-text search fused via Reciprocal Rank Fusion (RRF, k=60). Finds entries by meaning *and* by exact terms — long documents are rescued by lexical matches, rare identifiers are found by FTS, semantic queries still use vector similarity. A relevance cutoff, if set, marks results from both
- Optional relevance cutoff, per search (`min_similarity`) or for the whole server, with each result's raw `cosine_similarity`: results below it are marked, and the reply says when no result the search ranked reached it
- `semantic_search` — deprecated alias for `search`, will be removed in a future release
- `backfill_embeddings` tool — embed pre-existing entries and re-embed stale ones
- `hint` parameter on `get_knowledge` — re-rank each page of tag-filtered results by hybrid similarity
- Per-entry language-aware FTS — generated `tsvector` column with weighted fields (description=A, content/goal=B, tags=C) and language-specific stemming via Postgres regconfigs (28 stock snowball languages)
- Regconfig validation — valid configs cached from `pg_ts_config` at startup, invalid values fall back to `simple` with cache-refresh retry
- Background embedding generation via thread pool (non-blocking writes), with a background check that fixes missing and outdated embeddings after a start, after an outage, and hourly
- Stale embedding detection via `text_hash` comparison
- Powered by Ollama (`granite-embedding:278m`, 768 dimensions, multilingual) — optional, self-hosted, zero cost
- Graceful degradation: FTS works without embeddings, vector search works without FTS matches, everything works without an embedding provider

### Awareness engine
- Ambient awareness: status reporting, alert detection, suppression, briefing generation
- Three-layer detection model (threshold + knowledge implemented; baseline planned)
- Suppression system with time-based expiry and escalation overrides
- Intentions with time-based triggers and lifecycle (pending → fired → active → completed/snoozed/cancelled)
- Read/action tracking for audit and activity feeds

### MCP interface
- Full MCP API: 6 resources + 32 tools + 5 prompts
- Read tool mirrors for tools-only clients
- User-defined custom prompts from store entries with `{{var}}` templates
- Streamable HTTP + stdio transports

### Infrastructure
- PostgreSQL 17 with pgvector, GIN-indexed tag queries, exact vector search, GIN-indexed tsvector for full-text search, Debezium CDC-ready
- Connection pooling (psycopg_pool, min 2 / max 10) with automatic health checks and reconnection
- List mode and since/until/created_after/created_before filters for lightweight queries
- Storage abstraction: `Store` protocol — backends are swappable without changing server or collator logic
- Alembic migration framework (version-tracked, raw SQL, auto-runs on Docker startup)
- Postgres-backed session registry — sessions survive node restarts and rolling deploys, with cross-node re-initialization and redirect table for continuity. Feature-gated by `AWARENESS_SESSION_DATABASE_URL`
- JWT authentication with per-user owner isolation, OAuth 2.1 resource server (provider-agnostic JWKS validation), and Postgres RLS defense-in-depth
- Secret path auth + Cloudflare WAF for edge-level access control
- Docker Compose with Postgres, optional Ollama, named Cloudflare Tunnel, or ephemeral quick tunnel
- Request timing instrumentation, a `/health` endpoint that checks Postgres and the embedding provider (503 when the database is down) and says how many calls are in progress, and a `/livez` liveness endpoint
- Comprehensive test suite (all against real Postgres + Ollama in CI), strict type checking, CI pipeline with coverage, QA gate

### Backups

Self-hosters persist real data — knowledge, intentions, alerts, embeddings. See [`docs/backup.md`](docs/backup.md) for a pg_dump/restore flow, sample cron and systemd-timer snippets, off-host retention guidance, how to skip (and later regenerate) the `embeddings` table for smaller dumps, and a restore-drill checklist.

### Upgrading

Run `mcp-awareness-migrate` after installing the new version. The Docker image does it when it starts. It also works if you never ran it before and the server made the tables itself, from version 0.17.0 on. It then turns on row-level security, so a backup with the server's own database account may stop working ([why, and what to do](docs/backup.md#restore)).

When upgrading to a release with hybrid retrieval (Layer 1), running `mcp-awareness-migrate` applies two migrations:

1. **Schema migration** — adds `language` (regconfig) and `tsv` (generated tsvector) columns to the entries table, plus GIN and partial indexes. Fast (DDL only).
2. **Language backfill** — runs lingua-py detection on all existing entries and updates the `language` column where a known language is detected. This is a one-time data migration that may take longer than usual on the first deploy:
   - lingua's first call loads ~300MB of n-gram models (multi-second startup cost)
   - Each existing entry is processed for language detection
   - If `lingua-language-detector` is not installed, the backfill is skipped and entries remain as `simple` (FTS still works, just without language-specific stemming)

The `semantic_search` tool continues to work as a deprecated alias for the new `search` tool. Update your agent prompts to use `search` — the alias will be removed in a future release.

### Not yet implemented
- Layer 2 (baseline) detection — rolling averages and deviation calculation

### Planned edge providers

Edge providers are lightweight processes that monitor external systems and write knowledge into awareness. Each is simple alone; the server correlates them into well-timed, actionable intelligence. No automated producers yet ([example script](examples/simulate_edge.py) demonstrates the write path).

| Provider | Source | What it writes |
|----------|--------|----------------|
| **Google Calendar** | GCal API (polling) | Today's events as `add_context` entries. Any agent knows your schedule without direct calendar access. |
| **GPS / Location** | Phone (Tasker/Shortcuts) | Current coordinates. Triggers location-based intentions, corroborates meeting attendance, auto-completes travel intentions. |
| **NAS / Infrastructure** | Synology, Proxmox | Disk health, container status, backup state. The original monitoring use case. |
| **Health / Wearable** | Garmin, Apple Health | Sleep, HRV, activity. Cross-domain correlations (sleep quality vs. productivity). |
| **Home Assistant / Vision** | HA + cameras (RPi, GoPro) | Household state detection — trash accumulation, packages at door, laundry pile. Paired with calendar: "trash building up + leaving by car → take it down, leave 5 min early." |

**Multi-edge correlation** is where the real value lives. No single edge makes decisions alone — calendar provides the *expectation*, GPS provides the *evidence*, vision provides the *trigger*, and the server reconciles them into intentions that self-resolve through the lifecycle: pending → active → completed, with minimal user intervention.

## Vision

Every app you use knows one thing about you. Your calendar knows your schedule. Your health tracker knows your sleep. Your NAS knows your disk usage. None of them know each other.

Awareness fills that gap — a self-hosted store where knowledge from disconnected contexts accumulates, and agents surface the connections no single app can see.

**The product is silence.** The most important briefing is `attention_needed: false` — confirmation that everything was checked and nothing needs you. An attention firewall, not another notification source.

**Knowledge becomes ambient.** It accumulates through daily use, not documentation. A living estate document that's always current because you and your agents maintain it together as a natural part of working. A house that remembers when the furnace was serviced. A decision trail that preserves the reasoning at the moment you made the choice.

**Goals, not reminders.** Intentions are already a decision-support system. "Pick up milk" isn't a notification — it's a goal that your agent evaluates against real-world circumstances. As signal sources come online (GPS, calendar, vision), intentions will fire based on location, time, and context — with your agent surfacing recommendations and you deciding what to act on.

**Personal → family → team → community.** One person today. A shared household store next. Team knowledge that accumulates through work. Community institutional memory for organizations with zero software budget.

Read the full vision: **[What Knowledge Becomes When It's Ambient](docs/vision.md)**

## Design docs

- [Case Studies](docs/case-studies.md) — real-world examples of awareness in practice, with agent attribution
- [Vision](docs/vision.md) — what knowledge becomes when it's ambient: silence, estate planning, place memory, intentions, and the progression from personal to community
- [Auth Setup Guide](docs/auth-setup.md) — JWT authentication, OAuth 2.1, CLI tools, user provisioning, provider configuration
- [REST API](docs/rest-api.md) — plain JSON for scripts, Home Assistant and phone shortcuts
- [Deployment Guide](docs/deployment-guide.md) — demo install, secure deployment with Cloudflare Tunnel + WAF, client configuration
- [From Metrics to Mental Models](docs/from-metrics-to-mental-models.md) — core spec: three-layer detection model, API design, data schema
- [Collation Layer](docs/collation-layer.md) — briefing resource, token optimization, escalation logic
- [Data Dictionary](docs/data-dictionary.md) — database schema, entry types, data field structures, lifecycle rules
- [Schema + Record Guide](docs/schema-record-guide.md) — how to define typed data contracts with JSON Schema, with worked examples (music collection, reading list, recipes, home inventory, subscriptions, edge manifests, tag taxonomy)
- [Search quality and speed](docs/search-performance.md) — how often search finds the right entry, how long it takes, and its limits, measured against 0.18.4
- [Language Support Guide](docs/language-guide.md) — per-entry language detection, language-specific FTS stemming, supported languages, querying by language, unsupported-language alerts, deployment notes
- [Memory Prompts](docs/memory-prompts.md) — how to configure your AI to use awareness (platform memory, global CLAUDE.md, project CLAUDE.md)
- [Changelog](CHANGELOG.md) — version history

## What's different

| | mcp-awareness | Platform memory (Claude, ChatGPT) | Mem0 / Zep |
|---|---|---|---|
| **Portable** | Any MCP client | Locked to one platform | Framework-specific API |
| **Self-hosted** | Yes, with managed option planned | No | SaaS only (Mem0) |
| **Bidirectional** | Read and write from any client | Read-only recall | Varies |
| **Change tracking** | `changelog` on every update | None | None |
| **Open protocol** | MCP (open standard) | Proprietary | Proprietary |
| **Awareness** | Knowledge + system monitoring | Memory only | Memory only |
| **You own the data** | Yes | No | Depends |

## How it's built

This project is built using the thing it builds. The developer works across multiple AI platforms — Claude Desktop, Claude Code, Claude on Android — and the friction encountered in daily use drives the features that get built. The agents are tools; the human directs every decision.

Claude Desktop surfaced a data pollution problem; the user directed the fix through Claude Code. A plan drafted on mobile during a commute was waiting in awareness when the user sat down at the desk. Claude Code flagged aspirational README claims; the user confirmed and corrected them.

Each interaction generated a case study. Read them all: **[Case Studies — Awareness in Practice](docs/case-studies.md)**

## Contributing

Contributions welcome. Before opening a pull request, please file or link an issue so design intent is visible before code is written — see [CONTRIBUTING.md](CONTRIBUTING.md) for the full flow (CLA, PR expectations, AI-assistance disclosure, code style). Security issues go through [SECURITY.md](SECURITY.md) rather than public issues.

## License

AGPL-3.0-or-later — see [LICENSE](LICENSE) for details.

Versions prior to v0.14.0 were released under the Apache License 2.0.

---

Part of the <img src="docs/branding/awareness-logo-32.svg" alt="Awareness logo — a stylized eye with radiating signal lines" height="20"> Awareness ecosystem. © 2026 Chris Means
