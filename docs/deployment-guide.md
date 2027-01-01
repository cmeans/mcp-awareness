<!-- SPDX-License-Identifier: AGPL-3.0-or-later | Copyright (C) 2026 Chris Means -->
# Deployment Guide

This guide walks through deploying mcp-awareness locally — from starting the server to connecting your AI and seeing ambient awareness in action.

The [secure deployment](#secure-deployment-recommended) section uses a Cloudflare named tunnel and WAF for stable public access, but any reverse proxy that terminates TLS will work (nginx, Caddy, Tailscale, ngrok, etc.). The core requirement is HTTPS between your MCP client and the server.

## Demo install (quickest way to try it)

One script, three containers, a public URL. No Cloudflare account needed.

```bash
curl -sSL https://raw.githubusercontent.com/cmeans/mcp-awareness/main/install-demo.sh | bash
```

> **Prefer to review first?** [View the script on GitHub](https://github.com/cmeans/mcp-awareness/blob/main/install-demo.sh)

This starts the Awareness server, Postgres, and a Cloudflare quick tunnel. You'll get:
- A public URL usable from any MCP client
- Ready-to-paste config snippets for all major MCP clients
- Pre-loaded demo data your AI discovers automatically
- A `getting-started` prompt that interviews you and personalizes the instance

The tunnel URL is ephemeral — it changes on restart. Data persists in Docker named volumes across restarts. To remove everything: `docker compose -f ~/mcp-awareness-demo/docker-compose-demo.yaml down -v`

> **Model matters:** Best experience with Claude Sonnet 4.6 or Opus 4.6. Smaller models (Haiku, GPT-4o-mini) may not follow MCP prompts reliably.

<details>
<summary>Example output (click to expand)</summary>

<img src="images/install-demo-output.png" alt="install-demo.sh terminal output showing pre-flight checks, service startup, and tunnel URL" width="700">

</details>

When you're ready for a stable URL, continue to the secure deployment section below.

## Prerequisites

> **Platform note:** These instructions were developed on Fedora Linux. Other Linux distributions and macOS should work with minor adjustments. Windows is untested and likely requires WSL or similar.

- Docker and Docker Compose 2.18 or newer (`docker compose version`). If Docker has only one CPU (`docker info --format '{{.NCPU}}'`), put `AWARENESS_PG_CPUS=1` in a `.env` file next to the Compose file, or Postgres won't start
- [cloudflared](https://github.com/cloudflare/cloudflared/releases) installed
- A [Cloudflare account](https://dash.cloudflare.com/sign-up) with a domain (for named tunnel)
- An MCP-compatible AI client. Best results with capable models like Claude Sonnet 4.6 or Opus 4.6

## Quick start (local only)

If you just want to test locally without public access:

```bash
git clone https://github.com/cmeans/mcp-awareness.git
cd mcp-awareness
git checkout "$(git describe --tags --abbrev=0)"   # the latest release, which the Docker image matches
docker compose up -d mcp-awareness
```

This starts the server and its database, without a tunnel. The server is running on port 8420 with Postgres for storage. Use `http://localhost:8420/mcp` as the endpoint in Claude Desktop or Claude Code.

## Secure deployment (recommended)

This section sets up a publicly accessible deployment with Docker Compose, a stable URL via Cloudflare Tunnel, and basic access control via a secret path + Cloudflare WAF. This is suitable for personal use and testing — not production-grade security.

### Step 1: Set up Cloudflare

1. Create a free [Cloudflare account](https://dash.cloudflare.com/sign-up)
2. Add a domain to your Cloudflare account (any registrar works)
3. Authenticate cloudflared:
   ```bash
   cloudflared tunnel login
   # Opens browser → select your domain → authorize
   ```
4. Create a named tunnel:
   ```bash
   cloudflared tunnel create my-awareness
   # Note the tunnel ID and credentials file path
   ```
5. Add a CNAME DNS record for your domain pointing to the tunnel:
   ```bash
   cloudflared tunnel route dns my-awareness awareness.yourdomain.com
   ```
   If your DNS is managed outside Cloudflare, add a CNAME manually:
   - **Name**: `awareness` (or `@` for root)
   - **Target**: `<tunnel-id>.cfargotunnel.com`

> **Important**: If your domain's nameservers are not on Cloudflare, the `cloudflared tunnel route dns` command will add the CNAME to Cloudflare's DNS, not your provider. You must add the CNAME at your DNS provider manually.

### Step 2: Configure the tunnel

Create `~/.cloudflared/config.yml`:

```yaml
tunnel: <your-tunnel-id>
credentials-file: /etc/cloudflared/credentials.json

ingress:
  - hostname: awareness.yourdomain.com
    service: http://mcp-awareness:8420
  - service: http_status:404
```

### Step 3: Generate a secret path

The secret path prevents unauthorized access to your MCP endpoint. Only requests to `/<secret>/mcp` are served; everything else gets a 404.

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(24))"
# Example output: a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6
```

Create a `.env` file in your project directory (**do not commit this file**):

```bash
AWARENESS_MOUNT_PATH=/your-generated-secret-here
# The credentials file from `cloudflared tunnel create`
CLOUDFLARED_CREDS=~/.cloudflared/<your-tunnel-id>.json
```

### Step 4: Start the stack

```bash
docker compose up -d
```

This starts:
- **mcp-awareness** — the Awareness server (HTTP transport, secret path mounted)
- **postgres** — PostgreSQL 17 with pgvector
- **awareness-tunnel** — named Cloudflare Tunnel to your domain

#### Optional: Enable semantic search

To add vector similarity search powered by a local Ollama instance:

```bash
# Add to .env:
echo "AWARENESS_EMBEDDING_PROVIDER=ollama" >> .env

# Start with the embeddings profile:
docker compose --profile embeddings up -d
```

This adds an **ollama** container that auto-pulls the `granite-embedding:278m` embedding model on first start. The model is cached in a volume — subsequent restarts are instant.

Once running, the `search` tool finds entries by meaning (not just by words or tags), and write tools automatically generate embeddings in the background. Entries left without an embedding, or with an outdated one, are fixed by a background check. It starts with the first write or search after a start, or a minute or more after an outage began, and then runs at most once an hour while the server is in use. `backfill_embeddings` does the same on demand.

Each check covers one user's entries: those of the user whose write or search started it. With several users (see "For multi-user deployments" under [Security considerations](#security-considerations)), each user's entries are checked when that user next writes or searches, or when that user calls `backfill_embeddings`, which also covers only the caller's entries.

When a check has found anything to fix, it logs at INFO level `Repaired the search index: N entries embedded, M failed`. The line doesn't name the user. A check that found nothing to fix logs nothing, so if no such line follows the first write or search that embeds successfully after a start, that user's entries were already indexed. A WARNING ending in `it will be retried (<error>)`, such as `Entry <id> was saved without an up-to-date embedding; it will be retried (...)`, instead means the embedding provider is down, so the check hasn't run or didn't finish. If M is 0, all of that user's entries are indexed. If M is more than 0, the WARNING lines `Entry <id> can't be embedded: <error>` logged by the check just before it name each entry and the reason; those entries can't be found by meaning until they're fixed or deleted, and each check tries them again. A check that stops partway logs the WARNING `Repairing the search index stopped; it will be retried (<error>)`, once per outage, and runs again at a write or search a minute or more later.

The server also reports these failures in Awareness itself, so `get_briefing` shows them without anyone reading the logs. When embeddings start failing, or a check fails for a reason other than the embedding provider, it raises one warning alert under the source `awareness-server` (alert id `embedding-provider` or `search-index-check`). The alert names the embedding model and what failed by its kind of error only, and points to the WARNING lines above. Repeated failures during the same outage write nothing more, unless the cause changes (the provider is back but the database won't save embeddings, say), which updates the alert. When embeddings work again, or the check passes for every user whose check failed, the alert is resolved. If embeddings are turned off, the server resolves any such alert left from before at startup. A status entry for `awareness-server` holds each component's state (`ok`, `failing`, or `disabled`) and the time of the last check; it has no TTL, so an idle server doesn't show as stale. The alert and status go to the default owner, `AWARENESS_DEFAULT_OWNER`. Outside Docker it defaults to the OS user running the server, or `system` if that can't be determined, but the Compose files (`docker-compose.yaml` and `docker-compose.oauth.yaml`) pass an empty string when it isn't set, so they go to the owner `""`. With sign-in on, set `AWARENESS_DEFAULT_OWNER` to your own user ID to see them in your briefing. Each server process keeps its own state, so with two processes each may raise the alert once; they update the same alert, not add a second. If one process finds the component working and resolves the alert while another still finds it failing, the failing one raises it again at its next failure 5 minutes or more after it last raised it, so the alert settles open while any process still fails. If the database can't save the alert or status, the server tries again at that component's next event, a failure or a success, a minute or more later.

| Variable | Default | Description |
|----------|---------|-------------|
| `AWARENESS_EMBEDDING_PROVIDER` | `""` (disabled) | Set to `ollama` to enable |
| `AWARENESS_EMBEDDING_MODEL` | `granite-embedding:278m` | Ollama model name |
| `AWARENESS_OLLAMA_URL` | `http://ollama:11434` | Ollama API endpoint |
| `AWARENESS_SEARCH_MIN_SIMILARITY` | _(none)_ | Relevance cutoff for every `search` that doesn't pass its own `min_similarity`, per embedding model: `model=cutoff`, from 0 to 1, comma-separated. Without an entry for the current model, no cutoff is applied. A cutoff marks results below it (`below_cutoff`), unless they contain every word of the query, and never drops one. Entries with no embedding are found only by their words, so they aren't marked; run `backfill_embeddings` so they can be found by meaning too. |

Without the embeddings profile, `search` matches by words only, and its reply says so (`degraded`).

Verify:
```bash
# Should return 404 (blocked — no secret)
curl -s -o /dev/null -w "%{http_code}" https://yourdomain.com/mcp

# Should return 406 (MCP server responding, rejects plain GET)
curl -s -o /dev/null -w "%{http_code}" https://yourdomain.com/<your-secret>/mcp
```

### Step 5: Add Cloudflare WAF rule

The secret path protects at the server level, but without a WAF rule, every request still reaches your machine. Add a WAF rule to block at the edge:

1. Cloudflare dashboard → your domain → **Security** → **Security rules**
2. **Create rule** → **Custom rules**
3. Configure:
   - **Rule name**: `block-without-secret`
   - **Field**: URI Path
   - **Operator**: does not start with
   - **Value**: `/<your-secret>`
   - **Action**: Block
4. **Deploy**

Now unauthorized requests are blocked at Cloudflare's edge — they never reach your tunnel or server.

Verify:
```bash
# Should return 403 (Cloudflare blocks it)
curl -s -o /dev/null -w "%{http_code}" https://yourdomain.com/mcp

# Should return 406 (allowed through to MCP server)
curl -s -o /dev/null -w "%{http_code}" https://yourdomain.com/<your-secret>/mcp
```

### Step 6: Populate the store (optional)

The store starts empty. You can populate it by talking to your AI — just tell it things and it will use the awareness tools to store them. If your client supports MCP prompts, try the `getting-started` prompt to have your AI interview you and store the results.

You can also seed data programmatically for testing:

```python
from mcp_awareness.postgres_store import PostgresStore

store = PostgresStore("postgresql://awareness:awareness-dev@localhost:5432/awareness")
store.upsert_status("synology-nas", ["infra", "nas", "seedbox"], {
    "metrics": {"cpu": {"usage_pct": 45}, "memory": {"usage_pct": 78}},
    "inventory": {"docker": {"running": ["plex"], "stopped": ["qbittorrent"]}},
    "ttl_sec": 7200,
})
store.upsert_alert("synology-nas", ["infra", "nas", "docker"], "struct-qbt-stopped", {
    "alert_id": "struct-qbt-stopped",
    "level": "warning",
    "alert_type": "structural",
    "message": "qbittorrent container is not running — disk I/O dropped to 12%",
    "resolved": False,
})
```

### Step 7: Connect your AI

Point any MCP client that supports streamable HTTP at your endpoint:

```
https://yourdomain.com/<your-secret>/mcp
```

**Claude.ai**: Settings → Connectors → Add custom connector. Name it `awareness` — Claude uses the connector name as context when deciding which tools to call. Paste the URL.

**Claude Desktop / Claude Code**: add to MCP settings:
```json
{
  "mcpServers": {
    "awareness": {
      "url": "https://yourdomain.com/<your-secret>/mcp"
    }
  }
}
```

**VS Code**: add to `.vscode/mcp.json`:
```json
{
  "servers": {
    "awareness": {
      "type": "http",
      "url": "https://yourdomain.com/<your-secret>/mcp"
    }
  }
}
```

**Cursor**: add to `.cursor/mcp.json`:
```json
{
  "mcpServers": {
    "awareness": {
      "url": "https://yourdomain.com/<your-secret>/mcp"
    }
  }
}
```

> **Multi-user?** If you've turned on sign-in, Claude Desktop can sign in through your OAuth provider. Give each Claude Code agent a key of its own instead, so that Awareness knows which one did what. See the [Auth Setup Guide](auth-setup.md#3-connect-your-client).

### Step 8: Set up agent instructions

If your client supports MCP prompts, the `agent_instructions` prompt provides your AI with the full awareness workflow automatically. No manual memory setup needed.

For clients without prompt support, ask your AI to retrieve the instructions:

> Check awareness for agent instructions — `get_knowledge(source="awareness-prompt")`

It will retrieve the prompt entries and can add them to its memory.

For platform-specific setup (Claude Code CLAUDE.md, Claude Desktop memory), see [Memory Prompts](memory-prompts.md).

### Step 9: Test it

Start a **new conversation** and ask something unrelated:

> What's the weather like this weekend?

If you populated the store in Step 6, your AI should:
1. Call `get_briefing` (visible in the tool use area)
2. Mention any alerts as an FYI before answering
3. Answer your question normally

If the store is empty, the briefing will return with `attention_needed: false` and your AI will answer normally without mentioning awareness. Try telling it something to store:

> Remember that my home server runs Ubuntu 24.04 with 32GB RAM

Then start a new conversation and ask about your setup — it should retrieve what you stored.

### Step 10: Test suppression

Say:

> I know about the qBittorrent issue, suppress it for now

Claude calls `suppress_alert`. Subsequent new conversations no longer mention it.

### Step 11: Personalize your instance

If your client supports MCP prompts, use the `getting-started` prompt. Your AI will interview you about your setup, projects, and preferences, then store everything in awareness.

If prompts aren't available, tell your AI directly:

> Remember that I'm a developer working on [project]. I use [tools]. I prefer terse communication.

Your AI will use `remember`, `learn_pattern`, and `set_preference` to store tagged, searchable entries. This knowledge is now accessible from any MCP client on any platform.

You can verify what's stored:

> How many entries are in awareness?

> What tags are in use?

## Alternative: Quick tunnel (no account needed)

The easiest way is the [demo installer](#demo-install-quickest-way-to-try-it) at the top of this page. If you prefer to do it manually:

```bash
docker compose --profile quick up -d mcp-awareness tunnel-quick
docker logs awareness-tunnel-quick 2>&1 | grep "trycloudflare.com"
# → https://some-random-words.trycloudflare.com
```

Use `https://some-random-words.trycloudflare.com/mcp` as the connector URL. The URL changes on every restart. No WAF protection — suitable for testing only.

## What's happening under the hood

```mermaid
sequenceDiagram
    participant You as Your AI
    participant WAF as Cloudflare WAF
    participant CF as Cloudflare Tunnel
    participant Server as Awareness
    participant Collator as Collator
    participant Store as Postgres

    You->>WAF: Request to /secret/mcp
    WAF->>WAF: Path starts with /secret? ✓
    WAF->>CF: Forward to tunnel
    CF->>Server: get_briefing tool call
    Server->>Server: Strip /secret prefix → /mcp
    Server->>Collator: generate_briefing()
    Collator->>Store: Read sources, alerts, suppressions, patterns
    Store-->>Collator: Raw entries
    Note over Collator: Apply suppressions<br/>Apply patterns<br/>Evaluate escalation<br/>Compose summary
    Collator-->>Server: Briefing JSON (~200-500 tokens)
    Server-->>CF: Tool result
    CF-->>You: Agent mentions alert (or stays silent if all clear)

    Note over You,WAF: Unauthorized request to /mcp
    You->>WAF: Request to /mcp (no secret)
    WAF->>WAF: Path starts with /secret? ✗
    WAF-->>You: 403 Forbidden (never reaches server)
```

## Health checks

The server answers two unauthenticated health endpoints. With `AWARENESS_MOUNT_PATH` set they're served under it, like `/mcp` (`/<your-secret>/health`, `/<your-secret>/livez`), and at the root they get 404; the WAF rule in Step 5 lets them through only under the secret path too. With sign-in on (`AWARENESS_AUTH_REQUIRED=true`) neither needs a token.

| Endpoint | Checks | Answers | Use it for |
|----------|--------|---------|------------|
| `/health` | Postgres (`SELECT 1` through the connection pool) and, when embeddings are on, the embedding provider | `200` with `status` `ok` or `degraded`, or `503` with `status` `failing` | Load balancers, uptime monitors, deploy scripts: whether this server can serve requests |
| `/livez` | Nothing but the server itself | Always `200` `{"status": "ok"}` while the process serves HTTP | Docker healthchecks and anything that restarts the server when a check fails |

```json
{
  "status": "degraded",
  "components": {"database": "ok", "embeddings": "failing"},
  "uptime_sec": 3600.2,
  "timestamp": "2026-12-21T12:00:00+00:00",
  "transport": "streamable-http",
  "calls_in_progress": 0
}
```

- **Database down** (or its connection pool exhausted): `503`, `status` `failing`. Nothing can be read or written.
- **Embedding provider down**, database fine: `200`, `status` `degraded`. Writes and searches still work, matching by words only. Embeddings also count as failing while the server's own embedding attempts fail (the `awareness-server` alert described under [Enable semantic search](#optional-enable-semantic-search)), even if the provider answers. In that case the check also embeds one word: if that works, the outage is over, and its alert is resolved without waiting for a write or search. An outage in saving embeddings to the database is left for a real save to end.
- **Embeddings turned off** (`AWARENESS_EMBEDDING_PROVIDER` unset): `embeddings` is `disabled`, and `status` is `ok`.

Both checks run at the same time, and `/health` waits at most 2 seconds for them: a check that takes longer counts as failing, so a hung database can't hang the endpoint. A check still running is reused by the next request rather than started again, the database result is reused for 1 second and the embedding provider's for 30 seconds, so polling `/health` often adds no load. When a result is older than that, the next request starts a new check but answers with the last result while it runs, for up to twice as long (2 and 60 seconds), so a provider that is slow but working doesn't show as `failing`. The first check after a start, and a result older than that, wait for the check. A check still running after 20 seconds (such as a query stuck on a connection the database dropped) is given up on, and the next request starts a fresh one, so `/health` recovers as soon as the database is back; only one check given up on is left running at a time.

The reply has `status`, `components`, the server's `uptime_sec`, the current `timestamp`, the `transport` (`streamable-http`) and `calls_in_progress` (see [Stopping and updating the server](#stopping-and-updating-the-server)). Each component is only `ok`, `failing` or `disabled`: never error text, host names, model names or versions. The server log says when a check starts failing (a WARNING naming the component and the kind of error, or that it took too long) and when it works again (INFO), once per outage, not per request; a check given up on as stuck gets its own WARNING. When the OAuth proxy is on (`AWARENESS_OAUTH_PROXY`), the reply also has an `oauth_proxy` block with its counts of requests, completed sign-ins, rate limits and bans, except at `/<your-secret>/health` with sign-in on (`AWARENESS_AUTH_REQUIRED=true`): that path needed a token before, so it shows the counts only to a request with a valid token (it checks the token only, never the user, and for at most 2 seconds). Without one, or with one it doesn't accept, it answers the same way without the counts (never 401).

Use `/livez`, not `/health`, for anything that restarts the server: a database outage makes `/health` fail, and restarting the server wouldn't fix the database. The Compose files' healthchecks call `/livez`.

### Stopping and updating the server

When the server is told to stop (`docker compose up -d` with a new image, `systemctl restart`), it takes no new connections, finishes the calls it has and then exits. The streams that clients keep open to hear about changes are ended, so they don't hold it up. The server sets no time limit of its own: Docker or systemd ends it if a call takes too long, after 60 seconds with the Compose files here, and after `TimeoutStopSec` with systemd (often 90 seconds by default). To stop the whole Compose stack, run `docker compose stop mcp-awareness` first: `docker compose stop` alone stops the tunnel before the server, which can cut off calls that came through it.

`calls_in_progress` in `/health` is how many requests the server is working on, each from its arrival until its reply is sent, or until its tool is done if the client left early. It can be too low when some clients have left, but it's 0 only when no call is running. Health checks and listening streams aren't counted. With two servers behind a load balancer, stop sending requests to one, wait until its count is 0, then update it. Set a limit on that wait: one stuck client can keep the count above 0. If the limit passes, put the server back into service and try later, since a call that is cut off may or may not have been saved. The count is in the `503` reply too. If `/health` doesn't answer in time, treat the server as busy: a call that is writing to the database can hold up other replies until it's done.

## Security considerations

**This is important.** The awareness store may contain personal information — infrastructure details, project knowledge, health data, financial context. Securing the endpoint is not optional.

The current approach uses two layers:

1. **Cloudflare WAF** — blocks requests at the edge if the path doesn't match the secret prefix. Unauthorized traffic never reaches your machine. This is the primary defense.

2. **Server middleware** — `SecretPathMiddleware` strips the secret prefix and routes to `/mcp`. Requests without the prefix get 404. This is the fallback defense if Cloudflare is bypassed.

**What this does NOT protect against:**
- Someone who obtains your secret URL has full read/write access
- The secret is transmitted in the URL path (visible in server logs, Cloudflare logs)
- Without auth enabled, anyone with the URL is "you"

**For multi-user deployments**, enable JWT/OAuth authentication:
- Set `AWARENESS_AUTH_REQUIRED=true` and configure `AWARENESS_OAUTH_ISSUER`
- Each user authenticates via OAuth (WorkOS, Auth0, etc.) — data is isolated per-owner
- Postgres RLS policies provide defense-in-depth
- See the [Auth Setup Guide](auth-setup.md) for full instructions

**Known client/platform gotchas:**
- Claude.ai custom connectors support OAuth Client ID / Secret fields, but these follow standard OAuth flows — they are **not compatible** with Cloudflare Access service tokens (which use `CF-Access-Client-Id` / `CF-Access-Client-Secret` headers)
- Cloudflare Managed OAuth requires dynamic client registration (RFC 8707), which Claude.ai does not support
- cloudflared tunnel ingress rules cannot rewrite URL paths — the server must handle path rewriting
- The MCP SDK's own mount option (`mount_path`, SSE only in 1.x, removed in 2.x) doesn't help with streamable-http — this is why we use custom `SecretPathMiddleware` instead

## Notes

- **The store persists** in the data directory. Restart the server and your data is still there.
- **Not all clients support all MCP features** — the MCP spec defines [resources](https://modelcontextprotocol.io/docs/concepts/resources), [tools](https://modelcontextprotocol.io/docs/concepts/tools), and [prompts](https://modelcontextprotocol.io/docs/concepts/prompts). Client support varies: some only surface tools (e.g., Claude.ai), some don't support prompts. All 32 tools work everywhere. Read tools mirror the resources so tools-only clients get full functionality. Prompts (including user-defined custom prompts) are available in clients that support them — VS Code, Claude Desktop, Cursor.

- **32 tools, 5 prompts, user-defined prompts** — tools include `remember` (general notes), `learn_pattern` (operational knowledge), `add_context` (time-limited), `update_entry` (in-place updates with changelog), `semantic_search` (vector similarity), `backfill_embeddings` (embed existing entries), `get_related` (entry relationships), `get_stats` (store summary), `get_tags` (tag discovery), plus alerting, intentions, and data management. Built-in prompts: `agent_instructions`, `project_context`, `system_status`, `write_guide`, `catchup`. Store entries with `source="custom-prompt"` to create your own. See the [README](../README.md#tools) for the full list.
- **Model matters** — best experience with Claude Sonnet 4.6 or Opus 4.6. Smaller models (Haiku, GPT-4o-mini) may not follow MCP prompts or call tools proactively.
- **Suppression matching is content-aware** — a suppression tagged `["qbittorrent"]` will match alerts whose alert_id or message contains "qbittorrent", even if the alert's structural tags differ.
- **Soft delete is safe** — `delete_entry` moves entries to trash (30-day retention). Bulk deletes show a dry-run count first and require `confirm=True`. Delete and restore by tags with AND logic (e.g., `delete_entry(tags=["demo"], confirm=True)` deletes entries matching all given tags; add `source` or `entry_type` to narrow it). Use `get_deleted` and `restore_entry` to recover — restore also supports tags (e.g., `restore_entry(tags=["demo"])`).

---

Part of the [<img src="../docs/branding/awareness-logo-32.svg" alt="Awareness logo — a stylized eye with radiating signal lines" height="20"> Awareness](https://github.com/cmeans/mcp-awareness) ecosystem. © 2026 Chris Means
