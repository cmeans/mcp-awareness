<!-- SPDX-License-Identifier: AGPL-3.0-or-later | Copyright (C) 2026 Chris Means -->
# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Repository Purpose

**mcp-awareness** — a generic MCP server that provides ambient system awareness to AI agents. Edge processes (NAS daemons, calendar processors, CI/CD watchers) write tagged status, alerts, and knowledge. Any MCP client reads a unified, token-optimized briefing.

## PR conventions

Every PR that changes functionality must include:
- **CHANGELOG update** — add entries under `[Unreleased]` in the format below
- **README update** — if the change affects "Current status", "Implemented", test count, or tool count, update those sections
- **Test count** — update the test count in README if tests were added or removed
- **QA section** — every PR body must include a `## QA` section with:
  - **Prerequisites**: environment setup needed (e.g., install deps, deploy to test instance). Use an alternate port (e.g., `AWARENESS_PORT=8421`) to avoid breaking production
  - **Manual tests**: all testing must go through the MCP interface (call awareness tools directly, not raw HTTP/curl). Each test step should:
    - Have a checkbox (`- [ ]`) to mark pass/fail
    - Name the MCP tool to call and the arguments to pass
    - Describe the expected outcome explicitly
  - Example format:
    ```markdown
    ## QA

    ### Prerequisites
    - `uv sync --locked --extra dev`
    - Deploy to test instance on alternate port (`AWARENESS_PORT=8421`)

    ### Manual tests (via MCP tools)
    1. - [ ] **Description of test**
       ```
       tool_name(arg1="value", arg2="value")
       ```
       Expected: description of what success looks like
    ```
- **QA Approved label** — PRs cannot be merged without the `QA Approved` label. A CI check (`qa-gate.yml`) enforces this. After completing the QA checklist, add the label to unblock merge. CI already runs pytest, ruff, and mypy — the QA section is for manual verification only.
- **Data dictionary** — update `docs/data-dictionary.md` if schema changed
- **Migrations work with the release before** — deploys change the database while the previous release still serves, so its code has to work with the new layout. Add new things in one release, and remove or rename old ones in a later one, once no running version uses them ("expand and contract"). To check a migration, run the previous release's tests on a database it has already been applied to. The tests never run migrations themselves: putting the migration among the old release's files checks nothing
- **Two ways to a database** — the server makes missing tables itself (`create_tables.sql`), without row-level security. A migration that changes the layout changes that file too, and one that changes policies or adds a table changes `protect_server_made_database.sql`. `tests/test_server_made_database.py` fails if they differ

## CHANGELOG format

Keep a Changelog sections, plus `Highlights` first and `Maintenance` last. Written for people who use or run the server:

- **Highlights** — three to five plain sentences on what this version means for a user. Update them when a PR adds something that belongs there; leave the section out if nothing does.
- **Added, Changed, Deprecated, Removed, Fixed, Security** — one entry per user-visible change, in one or two sentences: what's different for the reader, and what they need to do, if anything. Link the PR, with an absolute URL. How it works, root causes and test results go in the PR, not here.
- **Maintenance** — CI, tests, tooling and dependency updates, one line each. Dependabot's entries are added here automatically. A vulnerability fix that affects users goes under Security.

Released versions stay as they are.

## Release process

**Principle**: Every PR merges independently with its own QA. Releases are a separate version-stamp step, not bundled into feature PRs.

### Feature/fix PRs
1. One concern per PR — don't mix unrelated changes
2. Add changelog entries under `[Unreleased]`
3. QA the PR, add `QA Approved` label, merge

### Release PRs (version stamp only — no code changes)
4. Create a release PR that: renames `[Unreleased]` → `[x.y.z] - YYYY-MM-DD`, updates comparison links, checks that the Highlights cover the release, bumps `pyproject.toml` version, and updates README if needed. (`docker-compose.yaml` uses `:latest` — no update needed.)
   - **Security check:** Dependabot's entries go under Maintenance and don't say whether an update fixed a vulnerability, so audit the previous release's lockfile and main's. From the repo, after `git fetch`, for each of `vPREV` and `origin/main` (a local `main` may be stale): `D=$(mktemp -d) && git show REF:uv.lock > $D/uv.lock && git show REF:pyproject.toml > $D/pyproject.toml && (cd $D && uv export --frozen --no-dev --no-hashes --no-emit-project -q > req.txt && uvx pip-audit==2.10.0 --disable-pip --no-deps -r req.txt)`. If the previous release has findings that main doesn't, add one line under Security saying this release updates libraries with known vulnerabilities and upgrading is recommended, linking the Dependabot PRs. Don't list the advisories. The lockfile is close to, but not exactly, what the image installed until #466 is fixed.
   - **Connector refresh:** Claude.ai keeps its own copy of a connector's tools, so people have to refresh it when they change. After `git fetch`, run `python scripts/compare-tools.py vPREV origin/main` and put its result in the PR body. If it says the tools changed, put the step it prints in the release notes, under what to do when upgrading.
5. QA pass is lightweight — no manual tests needed since all code was already tested in feature PRs
6. Merge, then **tag after merge** — `git tag -a vx.y.z -m "vx.y.z — summary"` then `git push origin vx.y.z`
7. **Publish a GitHub Release** for the tag once its image is published: `gh release create vx.y.z --verify-tag --title "vx.y.z — summary" --notes-file <file>`. The notes are the version's CHANGELOG section without Maintenance: the Highlights, then what changed, plus anything to do when upgrading and a link to the full changelog. Links in them must be absolute: relative ones don't work on a release page

### When to release
- After any user-facing change lands (feature, bug fix, behavior change)
- Multiple PRs can accumulate under `[Unreleased]` and ship together — release when it makes sense, not on every merge
- Don't release for docs-only or CI-only changes

## Build & Test

```bash
uv sync --locked --extra dev   # install uv.lock's versions with dev dependencies (ruff, mypy, pytest, pytest-cov) into .venv
source .venv/bin/activate      # or prefix the commands below with `uv run`
python -m pytest tests/   # run all tests (requires Docker — testcontainers spins up Postgres)
python -m pytest tests/test_collator.py::TestIsSuppressed::test_escalation_override_breaks_through  # single test
ruff check src/ tests/    # lint
ruff format src/ tests/   # format (or --check to verify)
mypy src/mcp_awareness/   # type check (strict mode)
mcp-awareness             # run server via stdio (requires AWARENESS_DATABASE_URL)
```

CI runs all three (ruff, mypy, pytest) on push/PR to main via `.github/workflows/ci.yml`.

## Architecture

```
src/mcp_awareness/
├── schema.py          # Entry types, common envelope, validation, TTL/expiry logic, severity ranking
├── store.py           # Store protocol (interface) — backend contract
├── postgres_store.py  # PostgresStore (psycopg, JSONB, GIN indexes, pgvector, user ops)
├── embeddings.py      # Embedding provider abstraction (Ollama, Null), text composition, hashing
├── collator.py        # Briefing generation: applies suppressions + patterns, composes summary/mention
├── server.py          # MCPServer (mcp SDK 2.x) wiring — initialization, owner context (contextvars), custom prompt sync
├── tools.py           # MCP tool handlers (32 tools: CRUD, search, lifecycle, analytics)
├── resources.py       # MCP resource handlers (briefing, status, knowledge, alerts, intentions, activity)
├── prompts.py         # MCP prompt handlers (briefing, catchup, diagnostics, knowledge-audit, onboarding)
├── middleware.py      # ASGI middleware: SecretPath, Health, WellKnown, AuthMiddleware (JWT + OAuth)
├── agent_keys.py      # Named key format: making, recognizing and hashing keys
├── caller.py          # Who is making the request, for recording who changed an entry
├── approvals.py       # What the user can be asked to approve; no tool may approve
├── site.py            # The site for people: its own address, browser sign-in (OpenID Connect), session cookie
├── rest.py            # The REST API: /api/v1/ calls that run the MCP tools, for scripts
├── codes.py           # One-time codes for the site (keys, approving): authenticator app and backup codes
├── key_store.py       # mcp-awareness-key: an agent's key in its computer's password store (no database)
├── failed_keys.py     # Slows down an address that keeps sending named keys that don't work
├── owners.py          # Who owns what's saved without signing in, and giving it to a user
├── oauth.py           # OAuth 2.1 resource server — JWKS-based token validation for external providers
├── in_progress.py     # Counts the calls in progress for /health; lets them finish on a stop
├── cli.py             # CLI entry points: mcp-awareness-user, -agent, -token, -secret
├── migrate.py         # Alembic migration CLI (mcp-awareness-migrate entry point)
├── helpers.py         # Shared utilities: canonical_email, entry type parsing, pagination, timing
├── instructions.md    # Server instruction text embedded in MCP metadata
└── sql/               # Externalized SQL queries (one file per operation)
```

**Data flow**: Edge processes → tools (`report_status`, `report_alert`) → `store` → `collator.generate_briefing()` → `awareness://briefing` resource

**Storage abstraction**: `Store` protocol defines the interface; `PostgresStore` is the sole implementation. The collator depends on the protocol, not the concrete class. PostgresStore uses JSONB with GIN indexes for tags, psycopg sync driver, and pgvector for semantic search (exact scan; no query uses the approximate HNSW index on the embeddings table). `wal_level=logical` configured for Debezium CDC readiness.

**Embedding pipeline**: `embeddings.py` defines the `EmbeddingProvider` protocol with `OllamaEmbedding` and `NullEmbedding` implementations. Write tools submit embedding generation to a background `ThreadPoolExecutor` (2 workers). `compose_embedding_text()` builds composite text from entry fields; `text_hash()` detects stale embeddings. Separate `embeddings` table with HNSW index, `ON DELETE CASCADE` from entries.

**Connection pooling**: `PostgresStore` uses `psycopg_pool.ConnectionPool` (min 2, max 10 connections). The pool handles health checks, reconnection, and connection recycling automatically. Background threads (embedding, cleanup) draw from the pool.

**Key design decisions**:
- Briefing is computed on-demand per read (not background task)
- Eight entry types: status, alert, pattern, suppression, context, preference, note, intention
- One status entry per source (upsert), alerts keyed by source + alert_id, preferences upsert by key + scope
- Notes support optional content payload with MIME content_type; JSON content auto-serialized if Pydantic deserializes before str validator
- update_entry works on note/pattern/context/preference/intention/record entries (record content re-validated against its schema); status/alert/suppression/schema can't be updated. Each edit adds a row with the old values to `entry_history`, including fields the entry didn't have before; replies show them as `data.changelog`
- Suppressions use expiry timestamps + escalation override (critical breaks through warning-level suppression)
- A pattern matches only alerts equal in every alert field its conditions name (source, alert_type, alert_id, metric); unless they name alert_id or metric, its effect must also overlap the alert's words (two shared words, or half the effect's, filler not counted; hyphens/dashes normalized); hour ranges handle overnight wraparound
- Who changed an entry: triggers on `entries` fill `created_by`/`updated_by` and add a row to `entry_events` (statuses excepted), from `app.caller`, which `_set_rls_context` sets. The name comes from the sign-in, never from a tool argument. Work the server does by itself runs in `acting_as(SERVER)`
- Soft delete: `delete_entry` moves to trash (30-day retention), `restore_entry` recovers, `get_deleted` lists trash. Bulk deletes require `confirm=True` (dry-run by default). Auto-purged by existing `_cleanup_expired`.
- Entry relationships: `related_ids` in the data field, set by the save tools and `update_entry` (unknown IDs refused, 50 at most), traversed by `get_related` (bidirectional via JSONB containment)
- Resource descriptions carry behavioral hints — duplicate guidance in both server instructions and docstrings
- _cleanup_expired spawns a background daemon thread (never blocks the caller), debounced (10s interval), with alive-check guard to prevent thread accumulation
- Transport: stdio (default) or streamable-http via AWARENESS_TRANSPORT env var; HTTP on AWARENESS_HOST:AWARENESS_PORT/mcp
- Secret path auth: `AWARENESS_MOUNT_PATH` env var (e.g., `/my-secret`) rewrites `/my-secret/mcp` → `/mcp`, returns 404 for all other paths. Used with Cloudflare WAF to block unauthenticated traffic at the edge.
- Multi-tenant: `owner_id` column on all data tables, threaded via `contextvars.ContextVar` from auth middleware through store/collator. Default owner from `AWARENESS_DEFAULT_OWNER` or `getpass.getuser()`
- JWT auth: opt-in via `AWARENESS_AUTH_REQUIRED=true`. `AuthMiddleware` validates Bearer tokens, extracts `sub` claim. Named keys (`awareness_…`) are random, stored only as a SHA-256 hash in `agent_keys`, and looked up on every request. Each belongs to a registered agent (`agents`), which is disabled, never deleted. Dual auth: self-signed JWTs (HS256) + OAuth provider tokens (RS256 via JWKS). Postgres RLS policies as defense-in-depth
- OAuth 2.1 resource server: provider-agnostic JWKS validation (WorkOS, Auth0, Cloudflare Access, Keycloak). `/.well-known/oauth-protected-resource` serves RFC 9728 metadata. User identity resolved via OAuth lookup → email linking → auto-provisioning
- CLI tools: `mcp-awareness-user` (add/list/set-password/reset-codes/claim/export/delete), `mcp-awareness-agent` (add/list/disable/enable registered agents), `mcp-awareness-token` (create/list/revoke named keys; unnamed JWTs), `mcp-awareness-key` (keep a key in the password store of the agent's computer), `mcp-awareness-secret` (signing secret), `mcp-awareness-migrate` (Alembic migrations). All registered as console_scripts in pyproject.toml

## Deployment

Docker Compose runs the server, Postgres, and a Cloudflare named tunnel. See `docker-compose.yaml`.
- Named tunnel: `docker compose up -d` (requires `~/.cloudflared/` credentials)
- Quick tunnel: `docker compose --profile quick up -d mcp-awareness tunnel-quick` (ephemeral URL, no account needed)
- Embeddings: `docker compose --profile embeddings up -d` (adds Ollama with auto-model-pull)
- Postgres data stored in Docker volume (configurable via `AWARENESS_PG_DATA` in `.env`)

## Key Documents

- `docs/from-metrics-to-mental-models.md` — Core spec: three-layer detection model, API design, data schema, priority table
- `docs/collation-layer.md` — Collation layer: briefing resource, token optimization, escalation logic, backend placement

## Working with awareness

If you have access to the awareness MCP server while working on this repo:
- **Verify connection:** Call `get_briefing` at the start of work. If it fails or returns an unstructured error, awareness is not reachable — skip the remaining steps.
- **Check context:** Call `get_knowledge(tags=["mcp-awareness"])` to see if other agents or platforms left relevant context.
- **Maintain status:** Keep a single permanent status note for this project using `remember`, then update it with `update_entry` as work progresses. Use tags `["mcp-awareness", "project", "status"]`. The `changelog` tracks history automatically.
- **Record milestones:** When finishing significant work (PR merged, release tagged), update the status note so other platforms know what happened.
- **Code ships before prompts.** Never update awareness prompt entries for features that aren't deployed yet. Agents will try to use tools that don't exist on the running server. Merge PR → rebuild Docker → verify deployment → then update prompts.

## Naming

- Package: `mcp-awareness-server` (PyPI)
- Import: `mcp_awareness`
- MCP server name: `mcp-awareness`
- CLI entry points: `mcp-awareness` (server), `mcp-awareness-migrate`, `mcp-awareness-user`, `mcp-awareness-agent`, `mcp-awareness-token`, `mcp-awareness-key`, `mcp-awareness-secret`
- Repo: `cmeans/mcp-awareness`
- Edge daemons are separate repos (e.g., `homelab-edge`) — this repo is only the generic awareness service

---

Part of the <img src="docs/branding/awareness-logo-32.svg" alt="Awareness logo — a stylized eye with radiating signal lines" height="20"> Awareness ecosystem. © 2026 Chris Means
