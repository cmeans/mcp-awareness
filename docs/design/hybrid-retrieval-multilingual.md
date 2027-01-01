<!-- SPDX-License-Identifier: AGPL-3.0-or-later | Copyright (C) 2026 Chris Means -->
# Hybrid Retrieval + Multilingual Support

**Status:** Draft (amended 2026-04-10 after PR #241 round-1 QA review)
**Date:** 2026-04-10
**Owner:** @cmeans
**Related issues:** #238 (Layer 1), #239 (Layer 2), #240 (Layer 3). Supersedes #195.

## Context

A dogfooding finding on 2026-03-24 surfaced a fundamental problem with current search: a 5000-word vision doc lost to a 2-sentence calendar note for the query *"broader vision six domains knowledge fragmentation life silos"*. This is the *dilution bug* and Issue #195 originally proposed chunked storage as the fix.

The literal mechanism is worth naming precisely, because it changes how hybrid retrieval helps. At `src/mcp_awareness/embeddings.py:212-217`:

```python
_max_content_len = 500
if content := data.get("content"):
    content_str = str(content)
    if len(content_str) > _max_content_len:
        content_str = content_str[:_max_content_len] + "..."
```

**The bulk of any long document is never embedded at all.** Only the first ~500 characters of `data['content']` reach the embedding model. The "averaged dilution" framing I used originally was imprecise — the content isn't diluted in the vector, it's *absent from the vector*. The vision doc query lost because the vision doc's content was invisible to the vector branch from the start; cosine similarity was doing its job correctly on the impoverished text it was given.

This matters for the design in two ways:

1. **Hybrid retrieval is complementary at the data level, not just the algorithm level.** The FTS branch reads the full `data->>'content'` (no 500-char cap in the generated tsvector), while the vector branch sees only the first 500 chars. They observe different data, not just different signals on the same data. The lexical branch rescues long docs by matching terms buried deep in the content that the vector branch never saw.

2. **The dogfooding regression test has to assert the right mechanism.** When the vision doc surfaces in the amended test, it will be rescued by FTS, not by vector. Asserting the source of the rescue (inspecting which branch matched) prevents a future false "it works" signal from masking a regression in either branch.

A separate requirement surfaced 2026-04-10: **awareness should be multilingual, with cross-language search working at all times.** A user writing a note in English should be searchable by themselves or others using a Japanese query, and vice versa. This is a differentiator for bilingual users, multinational teams, expat families, and language learners — and it's hard to retrofit. This requirement is met by **Layer 2** (cross-lingual vector model), not by Layer 1 alone; see "Layer scoping and user-facing releases" below.

## Problem statements

1. **Long documents lose to short documents** — actually because their content is truncated at 500 chars before embedding, not because cosine dilutes them
2. **Exact-term queries are weakly supported** (identifiers, acronyms, rare words)
3. **Language is hardcoded** — `nomic-embed-text` is English-centric, no per-entry language metadata, no lexical retrieval
4. **Response sizes are large** — full entries returned even when one sentence would answer the query
5. **Data sovereignty is undefined.** The current design does not explicitly govern where user content can be sent for inference. As soon as cloud embedding providers (e.g. #111) or cloud extraction models are introduced, every entry's content may pass through a third party without a coherent framework for when this is acceptable. Layer 2 and Layer 3 both need this framework before any non-local inference path ships as a default.

## Alternatives considered

### A. Parent/child entries with chunked storage (original #195)
Split long entries into child `entries` rows linked via `related_ids`. **Rejected:** pollutes entries table with fragment rows, breaks pagination / soft-delete / briefing semantics, every read tool has to filter chunks.

### B. Chunks in embeddings table only
Multiple rows in `embeddings` with `chunk_index`, entries untouched. **Rejected after honest critique:** introduces HNSW + aggregation problem (top-N entries vs top-N chunks), complicates `text_hash`, creates partial-embedding failure states, anchor prefix dilution risk. Eleven real cons.

### C. LlamaIndex small-to-big with auto-merging
Parent embedding + child chunks + merge-up threshold. **Rejected:** most complex, threshold tuning, still has HNSW aggregation issues.

### D. Defer to clients
Document a convention. **Rejected:** violates the standing token-efficiency directive; clients will chunk inconsistently.

### E. Hybrid retrieval (vector + FTS + RRF) — **chosen for Layer 1**
The dilution bug is not a chunking problem — it's a "cosine similarity is the wrong signal alone" problem, compounded by the 500-char content truncation. Add Postgres FTS as a second retriever, fuse via Reciprocal Rank Fusion. Long docs are rescued by term matches on their full content; exact terms are found by FTS; semantic queries still use vector.

### F. Proposition extraction — **chosen for Layer 3**
Extract atomic claims via a small local LLM, embed each individually, return matching claims with backrefs to source entries. Semantic sub-document splits instead of structural ones. Follows Dense X Retrieval (Chen et al., 2023).

## Layer scoping and user-facing releases

The three layers have different *technical* scopes and different *user-facing* scopes, and conflating them is a mistake we are explicitly avoiding:

- **Layer 1 alone** delivers: dilution-bug fix + lexical cross-language precision + hybrid ranking. With `nomic-embed-text` as the vector model, vector retrieval remains English-centric. Layer 1 alone is **not** a user-facing multilingual feature.
- **Layer 1 + Layer 2 bundled** delivers: all of Layer 1 *plus* cross-lingual semantic retrieval via a multilingual embedding model. This is the first user-facing "multilingual" release.
- **Layer 3** is an experimental follow-on for sub-document semantic granularity.

**User-facing release framing:**

| Release | User-facing story | Internal contents |
|---|---|---|
| v1 (dilution fix) | "Search is smarter now" | Layer 1 alone; no multilingual marketing claim |
| v2 (multilingual) | "Cross-language unified memory" | Layer 1 + Layer 2, bundled |
| v3 (sub-document) | "Find the answer, not the document" | Layer 3, experimental |

Layer 1 alone can ship first if it provides value (it does — the dilution fix is meaningful on its own), but the project should not call it "multilingual" publicly until Layer 2 lands. Bilingual users who try a Japanese query against English vector-only content will get nothing useful and conclude the feature is broken — exactly the opposite of what we're trying to build.

## Data sovereignty policy

This section is a cross-cutting policy that governs **any** inference call awareness makes — embedding generation (Layer 2 and future embedding providers), proposition extraction (Layer 3), and any future LLM-using feature (summarization, tagging, classification, rewriting). Every code path that sends user content to an inference target, local or remote, must respect this policy.

### Trust anchors: `safe = (we-control-it) OR (contract-protects-it)`

The question "is it safe to send user data to this inference target?" is answered not by network location but by one of two **trust anchors**:

**Trust anchor B — Control.** We (operator, user, or administratively-owned infrastructure) control the machine the model runs on. The data never leaves infrastructure we own.

- Examples: Ollama on the awareness host itself; Ollama on a user's LAN NAS over Tailscale; Ollama on a user-owned GCE instance; an internal corporate LLM endpoint; a model running in the operator's VPC with no external egress.
- **Network location is irrelevant to this classification.** Ollama on a user-owned cloud VM is trust-anchor-B even though the machine is "in the cloud." Ollama running in a VPC alongside a cloud-deployed awareness instance is trust-anchor-B. What matters is administrative ownership, not network topology.
- **"Cloud deployment" ≠ "cloud inference".** Awareness deployed in AWS/GCP/Azure can absolutely use trust-anchor-B by pointing at Ollama (or any other controlled model) running in the same VPC, via private peering, or over a private network. This is a core nuance and the design must not assume otherwise. A managed cloud awareness offering that runs Ollama privately within its own infrastructure qualifies as trust-anchor-B, not trust-anchor-C.

**Trust anchor C — Contract.** A legal instrument binds the third party running the model: enterprise-tier API, zero-retention agreement, BAA, no-training-on-data clause. The third party sees the data in flight but is contractually bound not to retain it, train on it, or access it beyond serving the inference request.

- Examples: OpenAI Enterprise with zero-retention configured; Anthropic Enterprise; Google Workspace-tier Gemini with BAA; Cohere Enterprise.
- **Not examples:** OpenAI consumer API (default 30-day retention); Anthropic consumer tier; Google consumer Gemini; public inference endpoints without a signed contract; OpenAI-compatible proxies of unknown provenance.

**Safety rule.** An inference target is **safe** if it satisfies trust-anchor-B *or* trust-anchor-C. An inference target that satisfies neither is **unprotected**.

### Scope: "our deployments" vs "other operators"

The sovereignty policy has two enforcement levels depending on deployment context:

**Our deployments** — the awareness project's canonical hosted instances (`mcp.mcpawareness.com`, any managed cloud offering that ships in the future, internal instances operated by the awareness project itself). These deployments **must** use trust-anchor-B or trust-anchor-C exclusively. Unprotected providers are not a configuration option in our shipped defaults, full stop.

**Other operators' deployments** — self-hosted awareness instances run by anyone else. Operators are free to configure their instances however they want, including unprotected providers. The awareness server **does not hard-block** unprotected providers — an operator who knows what they're doing can use them. But the server **does emit a log warning** at startup and at each inference call to an unprotected provider, and surfaces the condition through the consent surface below.

The principle is **soft enforcement with visibility**, not hard block. Informed consent is the mechanism; the server's job is to make sure an operator can't *accidentally* leak data through an unprotected path, not to stop a determined operator from making an informed choice.

### Trust-anchor classification mechanism (operator self-certification)

Trust-anchor-C cannot be technically verified. There is no way for awareness to inspect a provider and confirm they have a zero-retention contract in place, a BAA signed, or a no-training clause in their terms of service. The design accepts this and uses **operator self-certification with auditability**.

**Default classification is `U` (unprotected)** for any inference provider that is not either (a) auto-classified as trust-anchor-B via the URL allowlist below, or (b) explicitly asserted by the operator via an env var. "Failure to classify defaults to unprotected" is the deliberately safer policy: misconfigurations surface as warnings rather than hiding behind an optimistic default.

**Operator self-certification** via env vars:

```
# Required to assert C for any provider not auto-classifiable
AWARENESS_EMBEDDING_TRUST_ANCHOR=C
AWARENESS_EXTRACTION_TRUST_ANCHOR=C

# Optional contract reference — documentation only, logged at startup
# and surfaced via get_info for auditability
AWARENESS_EMBEDDING_CONTRACT_REFERENCE=https://internal.example/enterprise-openai-baa-2026
AWARENESS_EXTRACTION_CONTRACT_REFERENCE=https://internal.example/anthropic-enterprise-contract
```

The operator asserts the trust anchor level. The `*_CONTRACT_REFERENCE` fields are informational — awareness does not fetch or validate them. They exist so that when someone later asks "how did you decide OpenAI was C?", the answer is in the config: "this env var was set on this date, this contract reference was provided."

**Auditability.** All trust-anchor assertions (auto and operator-asserted) are logged at startup at INFO level with the assertion source (URL match, env var, or default) and the contract reference if provided. `get_info` exposes the current classification for each provider with the same metadata. An operator can always answer the question "what did I assert and when?" by checking the startup log or calling `get_info`.

**Operator override for trust-anchor-B URLs outside the allowlist.** If an operator runs Ollama on `ollama.example.com` — a custom domain resolving to a user-owned GCE instance — awareness cannot classify it as B from the URL alone. The operator can override:

```
AWARENESS_EMBEDDING_TRUST_ANCHOR=B
AWARENESS_EMBEDDING_TRUST_ANCHOR_REFERENCE=GCE-owned-instance-my-project-prod
```

Same self-certification pattern as C, with a reference that gets logged and surfaced via `get_info`. This is how "cloud deployment with trust-anchor-B" is expressed operationally.

### Automatic trust-anchor-B classification (URL allowlist)

For Ollama and similar locally-run inference endpoints that do not require an operator override, awareness auto-classifies a provider URL as trust-anchor-B when the host matches any of the following patterns. Matching is first-match-wins against the parsed URL host component; unmatched hosts default to `U` unless an override env var is set.

**Loopback and host addressing:**
- `localhost`, `127.0.0.0/8`, `::1`
- `host.docker.internal` — Ollama on the host accessed from inside an awareness container. Critical for Docker-based deployments.

**RFC1918 private ranges (LAN):**
- `10.0.0.0/8`
- `172.16.0.0/12`
- `192.168.0.0/16`

**IPv6 unique local addresses:**
- `fc00::/7`

**Tailscale CGNAT range (critical for Tailscale mesh users):**
- `100.64.0.0/10` — Tailscale assigns addresses in this range to connected nodes. Without this entry, Ollama running on a Tailscale-connected NAS or workstation would be misclassified as `U` despite being fully operator-controlled. This is the most important entry in the allowlist for users who follow the self-hosted-mesh pattern.

**mDNS / zeroconf:**
- `*.local`

**Common LAN suffixes (with startup note):**
- `*.lan`, `*.home`, `*.internal` — auto-classified as B, but the server logs a one-time startup note so operators who use these suffixes for non-LAN purposes can override.

**Not in the allowlist — requires operator override:**
- Custom domains pointing at user-owned cloud infrastructure (`ollama.example.com` → user-owned GCE, `llm.internal.corp` → corporate-owned endpoint, etc.). These cannot be classified from the URL alone and must be asserted via `AWARENESS_EMBEDDING_TRUST_ANCHOR=B` or the equivalent extraction env var. This is the "cloud deployment with trust-anchor-B" path.

**What's deliberately not in the allowlist:**
- Public DNS names (`*.openai.com`, `*.anthropic.com`, etc.) — these are trust-anchor-C candidates at best, never auto-classified as B.
- Private IPv6 global unicast addresses outside `fc00::/7` — too much ambiguity; operators can override explicitly.
- Addresses reached via ad-hoc port-forwarding setups — the allowlist operates on hostnames/IPs, not on network path.

### Per-entry sovereignty routing (opt-in)

Even with trust-anchor-C (enterprise contract), some users want certain categories of content to never leave infrastructure they personally control. The per-entry sovereignty routing mechanism provides this, with two layered controls: a **primary structured field** on the entry (language-independent, explicit), and **optional tag-triggers** (convenience sugar for tag-based workflows).

#### Primary mechanism: `data_sovereignty` field

Every entry can carry an optional `data_sovereignty` field in its `data` JSONB payload:

```python
# Storage (entry.data)
{
  "description": "My medical notes",
  "content": "...",
  "data_sovereignty": "strict"
}
```

**Type:** `Literal["strict"]` — for now. The field is shaped as an enum-style string (not a boolean) so future values can be added without breaking the API. Candidate future values (not implemented in Phase 1): `"audit"`, `"public"`, etc. Absent (`None`) means "no constraint — use whatever provider is configured."

**`"strict"` semantics:** the entry must be routed to a trust-anchor-B inference target for every inference operation (embedding, extraction, future LLM features). Trust-anchor-C is *not* acceptable even if an enterprise contract is in place — the contract doesn't matter; the user's explicit choice is that the data stays on infrastructure they own. If no trust-anchor-B target is available, the entry degrades silently to FTS-only retrieval (see "Availability degradation" in the tradeoffs below).

**Why a field instead of a tag.** The reserved tag is a *control signal*, not user content. Control signals have no business being expressed in any natural language — a plain-text tag like `sensitive` bakes an English bias into the mechanism that the multilingual design is specifically trying to avoid. A structured field is language-independent, explicit, trivially machine-checkable, and forward-compatible with future control signals (`no_index`, `excerpt_only`, etc.) that might land later.

**Write-tool API.** All write tools (`remember`, `add_context`, `learn_pattern`, `update_entry`, `report_alert`, `report_status`, etc.) gain an optional `data_sovereignty` parameter:

```python
remember(
    source="personal",
    tags=["health"],
    description="Medical appointment notes",
    data_sovereignty="strict",  # optional; absent = no constraint
)
```

The parameter is typed at the API boundary and validated before write. Unknown values raise a structured error with the list of valid values so agents and clients can self-correct.

**Filtering and introspection.** `get_knowledge` gains an optional `data_sovereignty` filter so operators and users can query their strict entries. `get_info` exposes aggregate counts of strict vs unconstrained entries per owner (for the caller's own data) so users can see the size of their sovereignty footprint.

#### Convenience: tag-triggers (optional, default empty)

Some users prefer to organize their sovereignty choices through tags rather than explicit field assignments. The tag-trigger mechanism is **convenience sugar** that sets the `data_sovereignty` field automatically when an entry is written with a matching tag.

**Operator-configurable trigger tags** via env var:

```
AWARENESS_SOVEREIGNTY_STRICT_TAGS=sensitive,health,family,finance,機密,プライベート
```

**The default is empty.** The awareness project ships with **no default trigger tags at all** — not `sensitive` (English), not any language's equivalent. An empty default is the only choice that avoids an English bias in shipped configuration. Operators deploying for a specific language community configure their own trigger tag list based on their users' vocabulary.

**User preference additions** via `users.preferences.sovereignty_strict_tags`:

```json
{"sovereignty_strict_tags": ["private", "estate-plan", "機微"]}
```

Users can *extend* the trigger tag list with their own additions in whatever language(s) they use. They **cannot remove** tags from the operator's deployment-level floor — the operator's choices are always respected (additive, not subtractive).

**Routing rule at write time.** When an entry is written, the server:

1. If the write tool was called with an explicit `data_sovereignty` parameter, use it directly
2. Otherwise, compute the union of (env-var trigger tags, user-preference trigger tags)
3. If any of the entry's tags intersect that set, coerce `data_sovereignty="strict"` at write time
4. Otherwise, leave `data_sovereignty` absent

**Routing rule at inference time.** The inference worker (embedding, extraction, future LLM features) reads `entry.data.data_sovereignty`. If it is `"strict"`, the worker must use a trust-anchor-B provider. The tag-trigger mechanism does not participate in the inference-time decision — it has already done its job at write time by setting the field.

This keeps the hot path simple: **the field is the source of truth at inference time**, the tag-trigger is one of several ways to set it.

#### Sticky semantics: `update_entry` never silently weakens sovereignty

`update_entry` has a specific semantic rule around `data_sovereignty` that differs from other fields: **once `data_sovereignty="strict"` has been set on an entry, editing the entry's tags alone will not unset it.** Only an explicit `data_sovereignty=None` (or a future sentinel meaning "clear the constraint") passed through the write tool's parameter can clear the strict constraint.

Rationale: `data_sovereignty="strict"` is a *promise* the user made to themselves about the entry's data handling. Tags are labels, and editing labels should not silently break promises. If a user removes the `health` tag from an entry that was previously coerced to strict via a tag-trigger match, re-evaluating sovereignty would downgrade that entry's handling without the user's knowledge. Sticky semantics prevent that failure mode.

Concretely, when `update_entry` is called:

1. If the caller passed `data_sovereignty` **explicitly** (any value, including `None`), use it directly — the user has made an explicit choice
2. Otherwise, **preserve the existing `data_sovereignty` value** from the stored entry — tag changes do not re-evaluate sovereignty
3. If the existing value is absent and the caller is adding a new tag that matches the trigger set, coerce to `"strict"` (the tag-trigger still works for adding sovereignty, it just doesn't work for removing it)

In short: tag-triggers can **set** strict mode on update, but only explicit field writes can **clear** it. Drift between tags and field is an acceptable cost; silent promise-breaking is not.

#### Write-time-only coercion: limitation and backfill

The tag-trigger convenience layer coerces `data_sovereignty="strict"` **at write time**, not at inference time or on every read. This keeps the inference hot path to a single dict lookup, but it has a consequence:

**Changes to the trigger tag set are not retroactive.** If an operator adds `health` to `AWARENESS_SOVEREIGNTY_STRICT_TAGS` after entries with the `health` tag already exist in the store, those existing entries will **not** be automatically coerced to strict. They will continue to be processed by whatever provider is configured. The same applies to users who add new tags to `users.preferences.sovereignty_strict_tags` later — existing entries are unaffected.

This is a real gap between the operator/user mental model ("I added a strict tag, all matching entries are now strict") and the implementation behavior. Two ways to address it, both shipped in Phase 1:

1. **Document the limitation** in the user-facing sovereignty docs so operators know changes are forward-only
2. **Ship a one-shot backfill CLI tool** that operators can run on demand to walk all entries, apply the current trigger tag set, and update `data_sovereignty` on matches. Idempotent (running it twice is a no-op on the second run). Operator-initiated, not automatic — running it without thinking could retroactively lock entries that the user meant to stay unconstrained.

The CLI command shape:
```
mcp-awareness-sovereignty-backfill [--dry-run] [--owner-id UUID]
```

`--dry-run` prints what would change without writing. `--owner-id` scopes to one user (for multi-tenant deployments where the operator wants to apply per-user changes). Omitting `--owner-id` applies to all owners.

The backfill tool is **additive only** — it never *removes* `data_sovereignty` from an entry whose tags no longer match. This is consistent with the sticky-update semantics above: strict is a promise, not a label, and removing the promise requires explicit intent.

#### Operator-floor consequence for users

A user who joins an instance where the operator has configured a restrictive floor (say, `AWARENESS_SOVEREIGNTY_STRICT_TAGS=sensitive,health,family,finance`) cannot opt back into trust-anchor-C inference for entries whose tags match the floor, even with fully informed consent. This is the correct design for a managed multi-tenant deployment (operator policy is authoritative), but operators choosing a restrictive floor are committing all users on the instance to that floor — worth surfacing in the instance's terms of service or user onboarding.

Users who want *more* restriction than the operator mandates can always add their own trigger tags via `users.preferences.sovereignty_strict_tags`, or set `data_sovereignty="strict"` explicitly on individual writes regardless of tags.

### Deployment-time mismatch warning

At startup, awareness performs a consistency check: if any sovereignty trigger is configured (either `AWARENESS_SOVEREIGNTY_STRICT_TAGS` set to a non-empty value, or any existing entry has `data_sovereignty="strict"`) but no trust-anchor-B inference target is available (meaning those entries will silently fall back to FTS-only retrieval), a startup alert fires:

- **Level:** `warning`
- **Alert ID:** `sovereignty-degraded-deployment`
- **Message:** *"sovereignty routing configured ({details}) but no trust-anchor-B inference target available — strict entries will fall back to FTS-only retrieval."*
- **Dismissal:** only via `acted_on` (operator explicitly acknowledges the tradeoff)
- **Persistence:** remains in the briefing until resolved (operator configures a trust-anchor-B target, clears the trigger tags and has no strict entries, or explicitly acks the tradeoff)

This is **distinct from the per-call unprotected-provider warning**. The per-call warning fires when a specific inference request routes to an unprotected provider. The deployment-time mismatch warning fires when the *configuration itself* is inconsistent: the operator has opted into sovereignty routing (or has users who have) without the infrastructure to honor it.

The principle: silent graceful degradation **per entry** is correct behavior (the `data_sovereignty="strict"` field is a promise, honored by fallback), but silent misconfiguration **at the deployment level** is not. An operator who has strict entries or strict-trigger tags configured deserves to know at startup that their configuration will systematically degrade some entries, not discover it months later when a user complains that their health-related entries never surface in semantic search.

### The three tradeoffs of sovereignty routing

Users opting into per-entry sovereignty routing (setting `data_sovereignty="strict"` on an entry, directly or via tag-trigger) are making an explicit choice to prioritize sovereignty over retrieval quality. The three specific costs are documented so users understand what they are giving up:

**1. Quality degradation.** If the deployment's trust-anchor-B model is smaller or weaker than its trust-anchor-C model, strict entries get lower-quality embeddings and extractions. In a hybrid deployment, strict entries receive a measurably different quality floor than unconstrained entries on the same instance. See the Sovereignty benchmark requirement below — we are committed to publishing quantitative comparisons so users can make informed tradeoff decisions.

**2. Availability degradation in pure-cloud deployments.** In a deployment with **no trust-anchor-B option configured at all** — pure cloud, no VPC-internal model, no user-controlled LLM endpoint — strict entries **receive no vector embeddings and no propositions**. They fall back to Postgres full-text search, which is always local because it *is* Postgres itself. The entries are still stored, still searchable via term matches, and still appear in `search` results — they just don't benefit from Layer 2 semantic retrieval or Layer 3 proposition retrieval.

**This is silent graceful degradation, not a write failure.** The `data_sovereignty="strict"` field is a promise: "keep this local or don't process it." Overriding the promise to get better retrieval would be worse than degrading. The user sees the effect in their search results (strict entries rank lower on semantic queries) and can adjust.

**3. Search consistency drift.** In a hybrid deployment (both B and C available), a query that matches both a strict entry (B-only signals) and an unconstrained entry (B + C signals) may rank the unconstrained entry higher simply because it has more signals contributing to its score. Users' strict entries are systematically less discoverable by semantic queries than their unconstrained entries on the same instance.

This is the correct behavior — sovereignty has a cost — but it is the subtlest of the three and worth surfacing in user-facing documentation so nobody is surprised by it later.

### Sovereignty benchmark (release criterion for cloud inference)

Before any cloud-inference code path ships as a supported option — cloud embedding providers (Layer 2 / #111), cloud extraction providers (Layer 3), or any future LLM integration — a **sovereignty benchmark** must be published comparing retrieval quality with sovereignty routing enabled versus disabled.

**Benchmark scope:**
- Representative query set covering semantic search, exact-term search, and mixed queries across multiple entry types
- Same entries, same queries, two configurations:
  - "Best available": no sovereignty constraint — all inference uses the best configured provider (B or C, whichever is stronger)
  - "Sovereignty mode": `data_sovereignty="strict"` applied to every entry — all inference uses only trust-anchor-B
- Metrics: recall @1, @5, @10; mean reciprocal rank (MRR); latency P50/P95; storage delta if embeddings differ by dimension
- Published in the deployment guide or README as a quantitative table users can reference when deciding whether the sovereignty tradeoff is worth it for their use case

**Purpose.** Users opting into sovereignty routing are making a quality/sovereignty tradeoff. We owe them the data to make that tradeoff **informed** rather than **superstitious**.

**Gating.** The sovereignty benchmark is a **hard release criterion** for any cloud-inference path shipped as an awareness default. Layer 1+2 with local-only defaults can ship without it — there is nothing cloud to compare against. The moment a trust-anchor-C path is supported as a shipped default, the benchmark must exist before the feature ships.

### Consent surface

Three complementary visibility mechanisms, each serving a different purpose:

**1. `get_info` tool exposes active inference providers (always on).** The `get_info` tool (issue #235) surfaces the current extraction and embedding provider configuration, each tagged with its trust-anchor classification:
- `B` — we-control-it (local/owned infrastructure)
- `C` — contract-protects-it (enterprise-tier with zero-retention guarantees)
- `U` — unprotected (neither B nor C detected)

Users and operators can check at any time. No proactive alerts. This is the "I'm curious, let me look" lane.

**2. First-time-seen briefing notice (one-shot, per provider configuration).** The first time a new inference provider configuration is observed — on first boot, after an operator swaps providers, after a version upgrade changes defaults — a one-line note appears in the briefing: *"inference providers updated: extraction=phi3.5 (B), embedding=multilingual-e5-large (B)."* The operator acknowledges it via `acted_on` and it goes silent. This is the "something changed, you should know" lane.

**3. Recurring briefing warning only when unprotected (conditional).** If the server detects an unprotected inference provider (neither B nor C), a persistent briefing warning appears on every briefing until the condition is resolved. All-protected state (everything is B or C) is **silent** after the first-time notice. This follows the same philosophy as every other awareness alert: silent on all-clear, speak only on warning. Briefings are not polluted with routine status.

This three-surface approach balances visibility against noise. The on-demand `get_info` gives anyone who cares the full picture. The first-time notice catches configuration changes. The briefing warning fires only when there's something that actively needs fixing.

## Design — three independent layers

### Layer 1 — Hybrid retrieval (dilution-bug fix + lexical cross-language)

**Schema:**
```sql
ALTER TABLE entries ADD COLUMN language regconfig NOT NULL DEFAULT 'simple';

ALTER TABLE entries ADD COLUMN tsv tsvector GENERATED ALWAYS AS (
  setweight(to_tsvector(language, coalesce(data->>'description', '')), 'A') ||
  setweight(to_tsvector(language, coalesce(data->>'content', '')), 'B') ||
  setweight(to_tsvector(language, coalesce(data->>'goal', '')), 'B') ||
  setweight(to_tsvector(language, array_to_string(tags, ' ')), 'C')
) STORED;

CREATE INDEX idx_entries_tsv ON entries USING GIN (tsv);
CREATE INDEX idx_entries_language ON entries(language) WHERE language != 'simple';
```

**Note on FTS weights:** initial guess is description=A, content/goal=B, tags=C. Add a Phase 1 task to benchmark this weighting against awareness data before it calcifies. If `description`-as-A doesn't actually outperform `content`-as-A for our entry distribution, adjust before the default ships.

**Query (single CTE):**
```sql
WITH vector_hits AS (
  SELECT e.id, ROW_NUMBER() OVER (ORDER BY emb.embedding <=> %s::vector) AS rnk
  FROM entries e
  JOIN embeddings emb ON e.id = emb.entry_id AND emb.model = %s
  WHERE {where}
  ORDER BY emb.embedding <=> %s::vector
  LIMIT 50
),
lexical_hits AS (
  SELECT e.id, ROW_NUMBER() OVER (ORDER BY ts_rank_cd(e.tsv, q) DESC) AS rnk
  FROM entries e, plainto_tsquery(%s::regconfig, %s) q
  WHERE e.tsv @@ q AND {where}
  ORDER BY ts_rank_cd(e.tsv, q) DESC
  LIMIT 50
),
fused AS (
  SELECT id, SUM(1.0 / (60 + rnk)) AS score
  FROM (
    SELECT id, rnk FROM vector_hits
    UNION ALL
    SELECT id, rnk FROM lexical_hits
  ) r
  GROUP BY id
)
SELECT e.*, f.score
FROM fused f JOIN entries e ON e.id = f.id
ORDER BY f.score DESC
LIMIT %s;
```

> **Superseded for the vector branch ([#426](https://github.com/cmeans/mcp-awareness/issues/426)):** it now scans exactly, because the HNSW index missed the closest entries. The next paragraph describes the original design.

Both branches use their indexes (HNSW + GIN). Fusion is in-memory over ≤100 rows. No planner cleverness required. RRF k=60 is the published default and stays unchanged unless benchmarks demand tuning.

**Language resolution at write time:**

1. Explicit `entry.data.language` override (ISO 639-1)
2. Explicit `language` parameter on the write tool (new optional parameter, overrides everything below)
3. User preference (`users.preferences->>'language'`, ISO 639-1)
4. Auto-detection via `lingua-py` on composed text
5. Fall back to `'simple'`
6. **Validate the resolved regconfig exists before INSERT** (see below)

The write tools (`remember`, `add_context`, `learn_pattern`, etc.) get an optional `language` parameter so bilingual users can override per-entry without going through `entry.data.language`. Global preference doesn't fit the bilingual case: one user, multiple languages, depending on context.

**Language resolution at query time:**

> **Superseded by #427 (2026-12-20):** without `language`, the query is parsed in each entry's own language. Falling back to `'simple'` meant a word form such as `activated` never matched an English entry, whose words are stored as stems. Step 2 was never built.

1. Explicit `search(language=...)` parameter
2. Caller's user preference
3. Fall back to `'simple'`
4. **Vector branch ignores language entirely** — the embedding model's cross-lingual properties handle multi-language retrieval at the model level (see Layer 2)

**Write-time regconfig validation (Substantive finding — critical):**

If a write reaches INSERT with `language='japanese'` but the Japanese text search configuration doesn't exist (e.g. pgroonga isn't installed), the generated `tsv` column expression errors and **the entire INSERT fails**. The user loses their write. A retry hits the same failure.

The design mandates validation *before* the row reaches the database:

1. At server startup, query `SELECT cfgname FROM pg_ts_config` and cache the result as a set of available regconfigs
2. At write time, after language resolution (steps 1–5 above), verify the resolved regconfig is in the cached set
3. If missing:
   - Coerce to `'simple'` (do not fail the write)
   - Fire `report_alert` with `level='warning'`, `alert_id='missing-ts-config-{lang}'`, pointing at install documentation
   - Record the requested language in the alert so the operator can see exactly which config is needed
4. On alert miss (extension was just installed), refresh the cache on next write of that language

This is the difference between "alert + degrade" and "writes fail for any user whose preferred language isn't supported by the current deployment."

**Substantive 3 — pgroonga regconfig integration is unverified — and may not exist (critical, supersedes Substantive 2 in priority):**

The Layer 1 design assumes that installing pgroonga registers `japanese`, `chinese_simplified`, `chinese_traditional`, `korean`, and `hebrew` as standard Postgres regconfigs accessible via `to_tsvector(regconfig, text)`. This assumption was made when the design was written and has not been verified against pgroonga's actual integration model.

Verification via context7 against pgroonga's official documentation (during PR #246 round 4) shows that pgroonga's primary documented integration is its own PostgreSQL **index access method**:

- Indexes are created with `CREATE INDEX ... USING pgroonga (...)` rather than with the standard `tsvector` GIN pattern
- Tokenizers are configured **per-index** via the `WITH (tokenizer = 'TokenMecab')` clause, not via Postgres's regconfig registry
- Queries use pgroonga-specific operators (`&@`, `&@~`, `&^`, `%%`), not standard FTS operators like `@@` against `tsvector @ tsquery`
- None of pgroonga's documented usage examples involve `to_tsvector(regconfig, text)` or appear in `pg_ts_config`

This is a **completely different mechanism** from the standard FTS infrastructure that the rest of Layer 1 is built around. PR #246 round 5 responded to this finding preemptively: the 4 pgroonga-listed entries that had been in `src/mcp_awareness/language.py:ISO_639_1_TO_REGCONFIG` at design time (`ja → japanese`, `zh → chinese_simplified`, `ko → korean`, `he → hebrew`) were removed from the foundation PR before it shipped. The current state of `language.py` on main contains only the 28 stock snowball entries, with a docstring section ("CJK and Hebrew are intentionally NOT in this mapping") citing this finding as the reason. The consequences that had been forcing the removal — if pgroonga does not also register the four CJK + Hebrew names in `pg_ts_config` — would have been:

- The 4 pgroonga-listed entries that had been in `ISO_639_1_TO_REGCONFIG` at design time would have been incorrect data (they were never shipped in Layer 1's foundation)
- The Layer 1 `tsv` generated column expression (`to_tsvector(language, ...)` with `language='japanese'`) would fail at INSERT time for any CJK or Hebrew write — `ERROR: text search configuration "japanese" does not exist`
- The hybrid retrieval CTE's lexical arm (`tsv @@ plainto_tsquery(language, query)`) does not extend to CJK at all using pgroonga
- Layer 1 needs a different mechanism for CJK + Hebrew support than pgroonga's assumed regconfig registration

The Step 0 verification below answers, definitively, whether the removed entries should be added back and by what mechanism.

**Counter-example proving the design pattern works with the right extension:**

zhparser (`/amutu/zhparser` on context7) is a Postgres extension that does exactly what the design assumed pgroonga did, for Chinese specifically. After `CREATE EXTENSION zhparser` and the standard `CREATE TEXT SEARCH CONFIGURATION chinese_fts (PARSER = zhparser)` setup (see zhparser's README for the recommended token-type `ADD MAPPING` list), `to_tsvector('chinese_fts', '保障房政策解读')` produces a `tsvector` that can be stored in a `tsvector` column with a GIN index and queried with `@@`, `to_tsquery`, `plainto_tsquery`, `phraseto_tsquery`, `ts_rank`, `ts_headline` — the entire standard FTS surface. zhparser plugs into the model that the Layer 1 design wants.

What zhparser proves is that the design pattern (regconfig → `tsvector` → GIN → standard FTS operators) works for non-Western languages **with the right extension**. pgroonga is the wrong fit for that pattern; zhparser is the right fit, but only for Chinese. The Japanese / Korean / Hebrew equivalents are not currently verified — the equivalent context7 query for Japanese parser extensions (run during PR #246's design-doc-edit work with library search `"textsearch_ja PostgreSQL Japanese"`) returned only `/takuyaa/ja-law-parser`, a Japanese law-text parser, not a PostgreSQL FTS extension. Korean and Hebrew were not exhaustively searched. This is a negative verification result (we checked for Japanese and found nothing) distinct from "we didn't check." See `src/mcp_awareness/language.py`'s "Cost considerations" docstring section for the full citation.

**Decision deferred to the wiring PR, with three explicit options:**

1. **Per-language parser extensions** (zhparser-style). Use zhparser for Chinese; identify and verify equivalents for Japanese (textsearch_ja, pg_bigm, or similar — needs verification), Korean, and Hebrew. Pros: fits the design pattern with zero changes to Layer 1's query CTE. Cons: 3+ extensions to install, package, and maintain; equivalents for some languages may not exist or may be unmaintained.

2. **pgroonga with a branched query path.** Keep pgroonga as the single extension for all CJK + Hebrew, but redesign the lexical arm of the hybrid CTE to branch by language: standard FTS for European/Cyrillic/etc., pgroonga's `&@` operator for CJK + Hebrew. Pros: single extension, wide language coverage in one install. Cons: branched query path adds real complexity; the `tsv` generated column doesn't apply to pgroonga-indexed rows; need to maintain two indexes per searchable column (one `tsvector` GIN, one `pgroonga`).

3. **Defer CJK + Hebrew from Layer 1.** Ship Layer 1 with the 28 stock snowball regconfigs and `simple` as the fallback for everything else. CJK + Hebrew become wiring-PR-follow-on work, after the wiring PR has measured and validated the actual mechanics. Pros: simplest, lowest risk, ships nothing broken. Cons: Layer 1 advertises "language support" with a hole; cross-language hybrid retrieval story is incomplete until the follow-up.

**This finding gates the schema verification task below.** The verification must answer the regconfig existence question before any of the existing verification steps (insert sample rows, etc.) are meaningful. See the revised verification task in the next subsection.

Tracked as #249. Verification plan and acceptance criteria are documented there. The original memory cost question is tracked as #248, now blocked on #249 because there's no point measuring the cost of regconfigs that may not exist.

**Schema verification task (Substantive 2 — gated by Substantive 3 above):**

Generated tsvector columns using a `regconfig` sourced from another column are an edge case. `to_tsvector(regconfig, text)` is declared IMMUTABLE on modern Postgres, but this exact pattern has been rejected at column-creation time on PG12–PG14, and has had subtle issues on some PG15 minor versions. Before Layer 1 migration code is written, prove the pattern works on the actual target version.

**Step 0 (gating step — answers Substantive 3) — does pgroonga even register the regconfigs the rest of this verification depends on?**

- [ ] Spin up a fresh `pgvector/pgvector:pg17` container with pgroonga installed. Use the actual install path the wiring PR will use, not a one-off `apt install` — packaging differences are part of what this verifies.
- [ ] `SELECT cfgname FROM pg_ts_config ORDER BY cfgname;` — confirm whether `japanese`, `chinese_simplified`, `chinese_traditional`, `korean`, `hebrew` appear in the result.
- [ ] If they appear: proceed to Step 1 below. Document the actual tokenizer used by each (via `pg_ts_parser`/`pg_ts_dict` introspection or by querying pgroonga's metadata if available). Add the `ja`/`zh`/`ko`/`he` entries back to `src/mcp_awareness/language.py:ISO_639_1_TO_REGCONFIG` with the verified regconfig names, replacing the current "CJK and Hebrew are intentionally NOT in this mapping" docstring section with a short note citing the Step 0 verification result.
- [ ] If they do NOT appear: stop. Open the wiring PR design conversation to pick between (1) per-language parser extensions, (2) branched query path with pgroonga, or (3) defer CJK + Hebrew from Layer 1. Document the choice in this design doc. If the chosen mechanism introduces new regconfig names (e.g. `chinese_fts` via zhparser, or per-language parser-extension names), add them to `ISO_639_1_TO_REGCONFIG`. If the chosen mechanism is pgroonga's branched query path, leave `ISO_639_1_TO_REGCONFIG` at its current 28-entry state and handle the pgroonga-routed languages in the wiring PR's retrieval-CTE code path instead. If the chosen mechanism is deferral from Layer 1, the current mapping is already in the right state and no change is needed. In all three branches, revise Steps 1+ of this verification accordingly.

**Step 1 — basic schema verification (only meaningful if Step 0 yields pgroonga regconfigs OR an alternative mechanism is in place):**

- [ ] Create a fresh PG17 database (matches the `pgvector/pgvector:pg17` base image used in all compose files)
- [ ] Run the schema migration on an empty table
- [ ] Insert sample rows with `language='english'`, `'spanish'`, and (if Step 0 yielded the regconfig) `'japanese'`. If pgroonga regconfigs do not exist, exercise the chosen alternative path here instead.
- [ ] Verify `tsv` column is populated correctly for each
- [ ] Update an existing row's `language` column and verify `tsv` regenerates
- [ ] `EXPLAIN ANALYZE` a query with `@@` — confirm GIN scan is used
- [ ] Confirm the hybrid CTE plan uses both HNSW and GIN indexes

**Step 2 — memory measurement (incorporates #248):**

- [ ] Baseline: fresh `pgvector/pgvector:pg17` container, no extensions beyond pgvector. Capture postmaster + backend RSS via `ps`/`pmap`/`smaps_rollup`
- [ ] Enable the chosen non-Western FTS mechanism (pgroonga, zhparser, or whatever Step 0 selects), restart postmaster, recapture baseline RSS. Delta = extension load cost.
- [ ] Open one connection. Run `to_tsvector('english', 'sample text')`. Capture backend RSS. Delta = stock-snowball-config cost.
- [ ] Same backend, exercise all 28 stock configs in sequence. Capture cumulative RSS. Delta = full stock-config-set cost.
- [ ] Same backend, run `to_tsvector('japanese', '日本語のサンプルテキストです')` (or the equivalent for the chosen mechanism). Capture RSS. Delta = CJK config cost.
- [ ] Same backend, exercise all CJK + Hebrew configs. Capture cumulative RSS.
- [ ] Multi-backend test: open 10 fresh backends, exercise the heaviest CJK config in each. Compare cumulative RSS to single-backend × 10. **Determines whether dictionaries are per-backend or shared.**
- [ ] Document the measured numbers in this design doc and in deployment docs.

**Step 3 — RDS / managed Postgres compatibility:**

- [ ] Repeat Steps 0–2 against AWS RDS Postgres 17 (and Aurora PostgreSQL-compatible 17 if access is available). Managed Postgres often has more restricted extension support, and the pgroonga / zhparser packaging story may differ.
- [ ] If the chosen extension is not available on managed Postgres, document the gap and revisit the deployment compatibility claim.

**Fallback if generated-column approach fails:** A `BEFORE INSERT/UPDATE` trigger that computes the same expression and stores it in a non-generated column. Functionally equivalent; adds a small write-time cost; keeps the query plan the same. Documenting the fallback now so implementation isn't blocked if Step 1 fails.

**Verification results — Steps 0 + 1 executed 2026-04-11:**

Both Step 0 (Substantive 3, gating) and Step 1 (Substantive 2, generated-column pattern) were executed against `groonga/pgroonga:latest-alpine-17` (PostgreSQL 17.9 on x86_64-pc-linux-musl, pgroonga 4.0.6). Empirical outcomes documented here so the wiring PR has concrete answers, not planning checkboxes.

*Step 0 outcome — pgroonga regconfig integration:* **NO. pgroonga 4.0.6 does not register any entries in `pg_ts_config`.** Baseline before `CREATE EXTENSION pgroonga` returned 29 rows (28 stock snowball regconfigs + `simple`). After `CREATE EXTENSION pgroonga`, the same query returned an *identical* 29 rows. None of the regconfig names the design assumed pgroonga would register (`japanese`, `chinese_simplified`, `chinese_traditional`, `korean`, `hebrew`) appear in `pg_ts_config` either before or after extension installation. `SELECT to_tsvector('japanese', '日本語のサンプルテキストです')` errors with `text search configuration "japanese" does not exist`, exactly the failure mode the design predicted.

The pgroonga extension itself is fully functional under its documented integration model: a control table created with `CREATE INDEX ... USING pgroonga (content)` and queried via the `&@` operator successfully indexes and retrieves both Japanese and Chinese text. The regconfig absence is the intentional design of pgroonga, not a packaging bug, not a missing build flag, not an Alpine-specific quirk. **The four pgroonga-listed entries that #246 round 5 removed preemptively from `ISO_639_1_TO_REGCONFIG` were correctly removed and cannot be added back under any pgroonga path.**

*Step 1 outcome — generated-column + per-row regconfig pattern on PG17.9:* **YES. Pattern works.** The exact pattern Layer 1 needs (`tsv tsvector GENERATED ALWAYS AS (to_tsvector(language, content)) STORED` where `language` is a per-row `regconfig` column) is accepted at `CREATE TABLE` time on PG17.9, populates the `tsv` column correctly on `INSERT` for each row's specific regconfig (verified for `english`/`spanish`/`french`/`simple` — each producing language-specific snowball stemming), regenerates the `tsv` column dynamically when the `language` column is updated on an existing row (an English-stemmed row updated to `language='spanish'` re-tokenizes through the Spanish stemmer, retaining English stop words like "the" and "over" that English's stemmer would have dropped), works with a standard `GIN` index on `tsv` (verified via `EXPLAIN ANALYZE` with `enable_seqscan=off` showing `Bitmap Index Scan on entries_test_tsv_gin` for a `@@` query), and fails at `INSERT` time with `ERROR: text search configuration "japanese" does not exist` when handed a regconfig name that doesn't exist in `pg_ts_config` — exactly the case Substantive 2's startup-cache validation is designed to catch and degrade gracefully via the unsupported-language fallback.

**The trigger-based fallback documented above is therefore not needed for the Layer 1 wiring PR.** It remains in this design doc as a documented escape hatch in case a future PG minor version regresses or a managed-Postgres provider rejects the generated-column pattern (Step 3, the RDS verification, is still open and could surface this).

*Step 1 partial — hybrid CTE plan with HNSW + GIN:* **Not exercised in this verification pass.** The `groonga/pgroonga:latest-alpine-17` image does not include `pgvector`, so the combined hybrid-retrieval CTE plan (HNSW vector branch + GIN lexical branch + RRF fusion) was not verified in this session. This is the one Step 1 checkbox that remains genuinely open. The wiring PR's Alembic migration will need to confirm the combined plan against a `pgvector/pgvector:pg17` image with the chosen non-Western FTS extension layered in (or no non-Western FTS extension if Phase 1.05 chooses option 3).

*Step 2 outcome — memory measurement (#248):* **Not run in this session.** Step 2 was originally planned to measure pgroonga's memory cost. With Step 0 returning a definitive "no regconfigs," the relevant memory measurement is now contingent on Phase 1.05's choice — measuring the memory cost of the chosen alternative (zhparser, branched-pgroonga path, or no non-Western extension at all in the deferral case). #248 should be reframed accordingly when Phase 1.05 closes; until then, the stock-snowball-config measurements (the 28 entries Layer 1 will definitely use) are still meaningful and could be run independently.

*Step 3 outcome — RDS / managed Postgres compatibility:* **Not run in this session.** Step 3 is unchanged in scope and remains open for the wiring PR (or for #248 if it gets reframed to cover stock-language scope).

*Phase 1.05 status after this verification:* **Now the load-bearing open decision.** Step 0's negative result rules out the original "install pgroonga, use the 4 entries" path that the design assumed. The three options remain (per-language parser extensions like zhparser, pgroonga with branched query path, defer non-Western from Layer 1) and one of them must be picked before the wiring PR's Alembic migration can be written for any non-Western language path. The wiring PR is *not* blocked on this for stock-language scope (the 28 snowball regconfigs work today and are the bulk of Layer 1's value); it is only blocked for non-Western scope.

*Verification artifacts:* preserved at `~/.local/state/mcp-awareness-pg-verification/` (baseline `pg_ts_config`, post-pgroonga `pg_ts_config`, Japanese error output, Japanese INSERT failure output). Container `pg-verify-249` was destroyed after capture; outputs are reproducible by re-running the steps above.

**500-char content truncation — investigate lifting as part of Layer 1:**

The 500-char cap in `embeddings.py:212-217` predates the hybrid retrieval design and was introduced to "keep embeddings focused." In the hybrid-retrieval world, the cap is actively harmful: the FTS branch will find long-content matches regardless, but the vector branch will keep missing them. The cap was a workaround for a problem Layer 1 now solves at the architectural level.

**Add to Phase 1:** evaluate raising the cap to the embedding model's actual context limit (nomic-embed-text supports ~8192 tokens, roughly 30K chars of English prose), or removing it entirely. Re-embed wave via existing `backfill_embeddings` tool. This could be the single highest-leverage one-line change in the entire effort — it might substantially improve vector recall on long docs *before* Layer 2 even ships. Benchmark before committing: confirm the un-truncated content actually helps on the dogfooding query and doesn't degrade other cases.

### Layer 2 — Multilingual embedding model

**Goal:** replace `nomic-embed-text` (English-centric, Nomic/US) with a multilingual embedding model that provides a shared cross-lingual vector space, enabling the user-facing "cross-language unified memory" story.

**Data sovereignty constraint.** Any embedding provider must satisfy the [Data sovereignty policy](#data-sovereignty-policy) — trust-anchor-B (we-control-it) or trust-anchor-C (enterprise contract). The initial Layer 2 candidate list below is all trust-anchor-B (local Ollama models). Future cloud embedding providers (e.g. #111 OpenAI embedding provider) must be configured for enterprise-tier API access (zero-retention, BAA) to qualify as trust-anchor-C — consumer-tier configurations will trigger the log warning defined in the sovereignty policy. The sovereignty benchmark must be published before a trust-anchor-C embedding path ships as a default.

**Model sourcing constraint.** Independent of sovereignty, the default must not be a Chinese-sourced model. This rules out `bge-m3` (BAAI), `bge-large`, `bge-reranker`, `qwen-embed`, and similar, regardless of whether they run local or remote. The constraint applies only to shipped defaults — operators who explicitly opt into a Chinese model via `AWARENESS_EMBEDDING_MODEL` on their own instance are making their own call.

**Candidate models (all non-Chinese, all on Ollama or Hugging Face):**

| Model | Source | License | Languages | Dim | Schema migration | Notes |
|---|---|---|---|---|---|---|
| **`intfloat/multilingual-e5-large`** | Microsoft / intfloat | MIT | 100+ | 1024 | yes (768→1024) | Primary candidate. Closest replacement for bge-m3 in scope. |
| **`granite-embedding:278m`** | IBM | Apache 2.0 | ~12 | **768** | **no migration** | Lower-risk fallback. Covers EN, DE, ES, FR, JA, PT, AR, CS, IT, KO, NL, ZH. |
| **`mxbai-embed-large`** | Mixedbread AI (Germany) | Apache 2.0 | English-focused | 1024 | yes | Strong English quality; weak multilingual. Reference option. |
| **`jina-embeddings-v2-base-multilingual`** | Jina AI (Germany) | Apache 2.0 | ~30 | 768 | no migration | German provenance; narrower language coverage. |
| **`snowflake-arctic-embed:l`** | Snowflake (US) | Apache 2.0 | English-only | 1024 | yes | "Best English, no multilingual story" reference. |
| **`nomic-embed-text`** (current) | Nomic (US) | Apache 2.0 | English-centric | 768 | no migration | Do-nothing baseline. Kept as configurable fallback. |

**Primary candidate: `intfloat/multilingual-e5-large`.** Closest like-for-like replacement for what bge-m3 would have been. 100+ languages, contrastive training on parallel pairs, matches the 1024-dim target, MIT license, Microsoft/intfloat provenance.

**Fallback candidate: `granite-embedding:278m`.** If e5-large benchmarks only borderline against nomic on English, granite's 768-dim means **no schema migration** — the existing embeddings column stays. 12 major languages is a narrower story than 100+ but covers most bilingual user cohorts. Lower migration risk, simpler rollback.

**Critical implementation detail: e5 prefix convention.**

The e5 family requires prefixes on embedded text, or retrieval quality degrades significantly (published benchmarks show 5–10 point drops without them):

- **Write path**: embedding worker prefixes `"passage: "` to composed text before calling the model
- **Query path**: query handler prefixes `"query: "` to the user's query before embedding
- The two paths must stay in sync — asymmetric prefixes silently degrade retrieval with no error signal

This is an implementation tax bge-m3 wouldn't have had. The Layer 2 PR must include tests that assert both paths apply their prefixes, and a code-review checklist item to keep them in sync on any refactor. Cite the model card explicitly in the embedding worker's docstring.

**Does not apply to:** `granite-embedding`, `mxbai-embed-large`, `nomic-embed-text`. Only e5 family. If the final choice is not e5, drop the prefix logic.

**Schema changes (if e5-large or mxbai):**

- Alembic migration to widen `embeddings.embedding` from `VECTOR(768)` to `VECTOR(1024)`
- `AWARENESS_EMBEDDING_DIMENSIONS=1024` as new default
- `AWARENESS_EMBEDDING_MODEL=intfloat/multilingual-e5-large` (or the chosen model) as new default
- nomic remains a configurable fallback

**Schema changes (if granite or jina v2):**

- No migration. `VECTOR(768)` stays.
- `AWARENESS_EMBEDDING_MODEL` updated to the chosen model.
- Re-embed wave covers existing entries with the new model.

**Benchmark gate (blocks default swap, unchanged from original design plus cross-lingual additions):**

Before defaulting to any alternative model, run `benchmarks/semantic_search_bench.py` with the new model against current awareness data and:

1. **English-quality gate (existing):** new model must match or exceed `nomic-embed-text` on English content. Recall @1, @5, @10; similarity score distributions; P50/P95 embedding latency. If English regresses, **abort the swap.**
2. **Cross-lingual smoke tests (new):** prove cross-lingual retrieval actually works with the chosen model, not just that English doesn't regress.
   - At least one **English query → non-English entry** test passes: write a Spanish note about "planning de jubilación", query "retirement planning", assert the Spanish note is in top-10
   - At least one **non-English query → English entry** test passes: write an English note about "retirement planning", query "planning de jubilación", assert the English note is in top-10
   - At least one **same-language non-English** test passes: Spanish query → Spanish entry in top-10 (proves the model handles non-English at all, not just English-via-translation)
3. **Latency comparison:** document P50/P95 embedding latency delta. Larger model → longer embed latency is acceptable for the background worker, but flag if extreme.
4. **Storage comparison:** 1024-dim vectors are ~33% larger than 768-dim; document the delta for operators planning disk capacity.

**If the e5-large English benchmark comes in close to nomic but not clearly above**, switch to granite-embedding:278m as the default: narrower language coverage but no migration, simpler rollback, and the cross-lingual smoke tests still have to pass for it to be worth shipping.

**Migration:** re-embed wave via existing `backfill_embeddings` background worker, same mechanism as prior model swaps.

### Layer 3 — Proposition extraction (experimental, follow-on)

**Why:** sub-document semantic granularity without structural chunking. Propositions are self-contained, so no anchor-prefix problem, no HNSW aggregation problem. Naturally token-efficient — a proposition is 50–200 tokens vs. 5000+ for the source entry.

**Schema:** new `propositions` table mirroring the entries/embeddings design with `entry_id` backref (ON DELETE CASCADE), its own tsvector, its own HNSW index, `extractor_model` column for drift detection.

**Retrieval:** new `find` tool returns propositions with entry backrefs. Entry-level embeddings retained as recall fallback for short/non-propositionalizable entries. Feature-flagged by `AWARENESS_PROPOSITION_EXTRACTION=true`.

**Extraction pipeline:**

- Background worker (separate from embedding worker, same pattern)
- Pulls entries flagged as extraction-pending via a view
- Calls a **local** Ollama generation model (see candidate list below)
- Parses output as a JSON array of proposition strings
- For each proposition: compute `text_hash`, upsert by `(entry_id, text_hash)` — propositions surviving an edit are preserved
- Embed propositions via existing embedding worker
- Mark entry as extracted

**Data sovereignty constraint.** Same as Layer 2 — the extractor must satisfy the [Data sovereignty policy](#data-sovereignty-policy): trust-anchor-B (local/we-control-it) or trust-anchor-C (enterprise contract). The Layer 3 initial release ships with trust-anchor-B candidates only (local Ollama models) because provider-specific cloud extraction integrations (OpenAI, Anthropic, etc.) are real work that is out of scope for Layer 3's experimental release. When a trust-anchor-C extraction path is added in a future release, the sovereignty benchmark must be published alongside it.

**Model sourcing constraint.** Independent of sovereignty, the default extractor must not be a Chinese-sourced model. This rules out `qwen2.5`, `qwen3`, `deepseek`, and similar, regardless of whether they run local or remote.

**Candidate models (all non-Chinese, available on Ollama):**

| Model | Source | License | Size | Primary criterion | Use case |
|---|---|---|---|---|---|
| **`phi3.5`** | Microsoft | MIT | ~3.8B | **Reliable JSON output** | **Default.** Fast, good size/quality balance, handles strict JSON extraction reliably. |
| **`gemma2:2b`** | Google | Gemma License | ~2B | Smallest footprint | Low-resource alternative (Raspberry Pi, low-end VPS). JSON reliability is OK but not as strong as phi3.5 — needs schema enforcement at parse time. |
| **`mistral-nemo`** | Mistral AI (France) | Apache 2.0 | ~12B | Extraction quality | High-quality alternative for users who care more about accuracy than speed. Slower; acceptable for background worker, not write-path. |
| **`llama3.2:3b`** | Meta | Llama Community License | ~3B | — | **Not recommended as default.** License has a >700M MAU clause that's friendly but not as clean as MIT for redistribution. Listed for completeness as a third alternative. |

**Primary default: `phi3.5`.** Most permissive license of the candidates, good size/quality balance, and crucially — reliable at strict JSON output. This matters more than raw extraction quality: some 2–3B models are unreliable at JSON and silently output prose when given structured prompts. When that happens, the pipeline's JSON parser breaks, the entry is marked extraction-failed, and extraction quality drops to zero for that entry. "Reliable at schema" is the first criterion, not the second.

**Configurable from day one:** `AWARENESS_PROPOSITION_EXTRACTION_MODEL=phi3.5` as the default env var. Operators can swap without a code release.

**Entry type handling:**

- **Extract**: note, pattern, context (long-form knowledge)
- **Use as-is**: intention (goal is already atomic)
- **Skip**: alert, status, suppression, preference (structured or ephemeral)

**Risks (expanded from original):**

1. **Extraction quality is the recall ceiling** on the proposition path. Propositions missed by the extractor are invisible to proposition search. Mitigation: keep entry-level embeddings as a recall fallback, always. Dual-index means the worst case for proposition extraction is "no worse than Layer 1+2 search alone."

2. **Non-determinism of LLM extraction.** Two runs of the same entry against the same model produce different propositions. This is fundamental, not a bug:
   - **Tests against extraction quality are flaky by construction.** Regression tests must use fixed seeds *or* accept fuzzy matches against a gold standard.
   - **`extractor_model` drift detection cannot distinguish genuine drift from noise.** A `text_hash` mismatch might mean "model behavior changed" or just "same model, different sampling." Document that retries of the same entry produce different rows and the dedupe mechanism accepts that.
   - **Benchmarks must be averaged over multiple runs** or use temperature=0 to make extraction deterministic. Temperature=0 reduces quality variance but also reduces diversity in the extracted propositions.

3. **Backref staleness on entry edits.** When an entry's content is edited, its existing propositions become stale. Three options, each with downsides:
   - (a) Re-extract on every edit — LLM cost on every write, tight consistency
   - (b) Mark stale, re-extract on next background worker cycle — window of incorrect retrievals, lower write cost
   - (c) Accept indefinite staleness — propositions diverge from source
   
   **Design commitment: option (b).** Mark propositions stale synchronously on entry edit, rely on the background worker to re-extract asynchronously. Acceptable window of "proposition retrieval for this entry may return outdated claims for up to N minutes." Consistent with how embeddings are re-computed today. Entry-level embeddings stay current synchronously so Layer 1+2 search is always accurate even during the proposition staleness window.

4. **Cloud-hosted extractor is a data exfiltration risk if unprotected.** Every entry's content passes through the extractor's context window at write time. For unprotected providers (consumer-tier APIs, public endpoints), this is a privacy violation. For trust-anchor-C providers (enterprise-tier with zero-retention contracts), it is acceptable under the [Data sovereignty policy](#data-sovereignty-policy). For trust-anchor-B providers (local Ollama, user-controlled model endpoints), no third party sees the data.
   
   **Design commitment for Layer 3 initial release: candidates are all trust-anchor-B (local Ollama).** Trust-anchor-C extraction providers (enterprise-tier cloud APIs) are acceptable under the sovereignty policy *in principle* but require provider-specific integration work (client libraries, auth, retries, error handling, telemetry) that is out of scope for Layer 3's experimental release. When cloud extraction is added in a future release, the sovereignty benchmark (see policy section) must be published alongside it, and the consent surface must surface the provider's trust-anchor classification through `get_info`.
   
   Sovereignty routing (`data_sovereignty="strict"`) applies to extraction the same way it applies to embedding: strict entries always route to trust-anchor-B regardless of the global extractor configuration. In a pure-cloud deployment with no trust-anchor-B extractor configured, strict entries get no propositions and fall back to entry-level search.

5. **Short/structured entries don't propositionalize well.** A status entry `cpu: 80%, mem: 60%` has no propositions to extract. Skip-list by entry type + content length. Documented above under "Entry type handling."

6. **Write-time LLM cost.** Free for local Ollama (CPU/GPU time), billable per-call if the operator opts into a cloud extractor. Backfill on first enable is the most expensive one-time operation.

7. **LLM drift across model updates.** When an operator upgrades phi3.5 (or swaps to a different model entirely), extraction behavior changes. Store `extractor_model` per row for drift detection; treat it like `text_hash` for stale detection. Operators see an alert in their briefing if extraction model changes and they need to re-backfill.

8. **Extraction prompt is production code.** The prompt we ship has to be maintained, versioned, tested, and occasionally updated as underlying models evolve. Document the prompt in the Layer 3 implementation PR and version it in the same file as the worker.

## Language support

### Built into Postgres (28)

arabic, armenian, basque, catalan, danish, dutch, english, finnish, french, german, greek, hindi, hungarian, indonesian, irish, italian, lithuanian, nepali, norwegian, portuguese, romanian, russian, serbian, spanish, swedish, tamil, turkish, yiddish, plus `simple`.

### Non-Western language support *(deferred from Layer 1, 2026-04-11)*

The original design assumed pgroonga registers `japanese`, `chinese_simplified`, `chinese_traditional`, `korean`, and `hebrew` as standard Postgres regconfigs. **This assumption was empirically disproved** on 2026-04-11 — see Substantive 3 and the "Verification results" subsection in the Layer 1 section above. pgroonga's documented integration model is its own PostgreSQL index access method (`USING pgroonga`), not the standard `regconfig` registry, and `pg_ts_config` is identical before and after `CREATE EXTENSION pgroonga`.

**Phase 1.05 closed 2026-04-11 with option 3 — defer non-Western support from Layer 1.** Layer 1 ships with the 28 stock snowball regconfigs and `simple` as the fallback for everything else. CJK + Hebrew + Thai + Khmer become a deliberate follow-up release when actual demand surfaces. Rationale: at 1 month into development with no public users and no real signal on multilingual demand, the pragmatic choice is to ship Layer 1 fast on the verified pattern and revisit non-Western support as its own design pass.

The decision tree was:

| Option | Extensions to install | Coverage | Query CTE complexity | Status |
|---|---|---|---|---|
| Per-language parser extensions | zhparser (Chinese, verified via context7) + N more for Japanese / Korean / Hebrew | One extension per language; Japanese parser equivalent not found in context7's index | Low — fits the design's existing CTE pattern | Available for future reconsideration |
| pgroonga with branched query path | 1 (pgroonga) | All CJK + Hebrew + more | High — branched lexical arm, two indexes per searchable column | Available for future reconsideration |
| **Defer non-Western support from Layer 1** | 0 (use `simple` for everything non-Western) | None until follow-up release | Zero — Layer 1 ships with stock-language-only support | **SELECTED 2026-04-11** |
| External search index — Typesense | 0 Postgres extensions; new standalone search service | All CJK + Hebrew + many more, with per-language `locale`-tagged fields | Replaces the entire Layer 1 hybrid CTE | Available for future reconsideration; empirically tested in a 20-operation spike on 2026-04-11 (see awareness `typesense-spike-2026-04-11` and `~/.local/state/mcp-awareness-typesense-spike/test-results-2026-04-11.md` for the full test matrix and outputs) |
| External search index — Meilisearch | 0 Postgres extensions; new standalone search service | Documented multilingual support per Meilisearch's official documentation (queried via context7 against `/meilisearch/documentation` 2026-04-11) | Replaces the entire Layer 1 hybrid CTE | Available for future reconsideration; **not empirically tested** across PRs #246/#251/#257/#258 — only the published documentation was reviewed |

**Verified empirical results for future reference** (recorded so the next time this is revisited, the starting point is data, not speculation):

- **zhparser (`/amutu/zhparser`) on context7**: confirmed working as a regconfig-compatible Chinese parser. `CREATE EXTENSION zhparser` + `CREATE TEXT SEARCH CONFIGURATION chinese_fts (PARSER = zhparser)` produces a regconfig that integrates with `to_tsvector`, `tsvector` columns, GIN indexes, and the full standard FTS operator surface. Confirmed via context7 documentation review.
- **Japanese parser extensions**: the prior context7 query (`"textsearch_ja PostgreSQL Japanese"`, run during PR #246's design-doc-edit work) returned only `/takuyaa/ja-law-parser` — a Japanese law-text parser, not a PostgreSQL FTS extension. No high-confidence parallel to zhparser was found. Korean and Hebrew were not exhaustively searched.
- **pgroonga 4.0.6 on PG17.9**: extension installs cleanly, `USING pgroonga` index access method works correctly for both Japanese and Chinese content via the `&@` operator, but does not register *any* regconfigs in `pg_ts_config`. Confirmed empirically on 2026-04-11.
- **Typesense 29.0**: empirically verified in a 20-operation spike on 2026-04-11. Full test matrix and outputs are preserved at:
  - **Awareness:** the note with the `logical_key` `typesense-spike-2026-04-11` — the canonical reference, includes the full test list with results, the schema iterations (initial schema with `locale: "auto"` was rejected; workable schema uses per-language content fields), and the architecture-level findings
  - **Filesystem:** `~/.local/state/mcp-awareness-typesense-spike/test-results-2026-04-11.md` — human-readable test report with the same content; reproducible by re-running the documented commands

  Headline findings: built-in vector + lexical hybrid via `multi_search` with `vector_query` works (returns both `text_match` fusion score and `vector_distance` per hit in one HTTP call). Multilingual lexical tokenization works for Japanese and Chinese **only with per-language `locale="ja"`/`"zh"`/`"ko"` fields** — the default whitespace tokenizer fails on Japanese / Chinese (no whitespace boundaries) but works "by accident" on Korean (which has spaces between words). Multi-tenant filtering, tag intersection / NOT-tag, faceting, upsert, phrase search, nested JSON with explicit child-field declarations all work as expected. Critical caveats: requires per-language fields for non-Western languages (cannot have one universal `content` field that handles all languages with proper tokenization); lacks ACID transactions across documents (each HTTP call is its own atomic unit, no BEGIN/COMMIT); lacks DB-enforced RLS (multi-tenant isolation is application-level via `filter_by=owner_id:=...` on every query — bug in any read path that forgets the filter = cross-tenant leak). Optional fields are not indexed until at least one document has a value, so the `deleted_at:=null` filter pattern requires a sentinel-value workaround.
- **Meilisearch**: **not empirically tested** across PRs #246/#251/#257/#258 — only the published documentation was reviewed via context7 against `/meilisearch/documentation` on 2026-04-11. The documentation lists Chinese, Hebrew, Japanese, Khmer, Korean, Swedish, and Thai as languages with optimized tokenization, and explicitly recommends one index per non-Western language because automatic distinction between Chinese and Japanese is hard. That recommendation is functionally similar to Typesense's per-language-field constraint, applied at index granularity instead of field granularity. The documented behavior is plausible but has not been verified against awareness's specific constraints (multi-tenant filtering, hybrid vector + lexical, the operations from the Typesense spike). Future evaluation should run the equivalent spike against Meilisearch.

`src/mcp_awareness/language.py:ISO_639_1_TO_REGCONFIG` contains only the 28 stock snowball entries. The 4 pgroonga-listed entries that were in the mapping at design time (`ja → japanese`, `zh → chinese_simplified`, `ko → korean`, `he → hebrew`) were removed preemptively by #246 round 5 in response to the Substantive 3 finding; with Phase 1.05 now closed in favor of deferral, those entries stay removed. The "CJK and Hebrew are intentionally NOT in this mapping" docstring section in `language.py` is the canonical statement of the current state.

### Detection

`lingua-py` — high accuracy on short text, pure Python, MIT license, no model downloads beyond the wheel. Uses `detect_language_of()` which applies lingua's own decision logic across vocabulary overlap.

### Fallback chain (write time)

Explicit `entry.data.language` → explicit tool `language` parameter → user preference → auto-detection → `'simple'` → **regconfig validation against `pg_ts_config` cache**. Never breaks a write.

### Unsupported languages

Fall back to `'simple'` and fire a `report_alert` (`alert_id=missing-ts-config-{lang}`). Alert auto-clears once the config exists. This self-dogfoods the awareness alert system — the operator sees the missing-language problem in their own briefing.

### ISO 639-1 at boundaries

API accepts `'en'`, `'ja'`, `'es'`, etc. Server maps to `regconfig` at the boundary via the helpers in `src/mcp_awareness/language.py`. Unknown ISO codes fall back to `'simple'`.

## Migration plan

### Phase 1 — Layer 1: Hybrid retrieval + language column

1. **Phase 1.0 — PG17 verification pass** (Substantive 2 + Substantive 3): answer the gating question — does pgroonga register the assumed regconfigs in `pg_ts_config`? — then prove the `to_tsvector(regconfig-from-other-column, text)` generated column pattern works on a fresh PG17 database, then measure server-side memory cost. Trigger-based fallback documented if the generated-column approach fails. If pgroonga regconfigs do not exist, this phase also selects the alternative non-Western FTS mechanism (per-language parser extensions like zhparser, branched pgroonga path, or deferral from Layer 1) and updates the language mapping accordingly. See "Schema verification task" in the Layer 1 section above.
2. **Phase 1.05 — Extension selection** *(RESOLVED 2026-04-11: option 3 — defer non-Western from Layer 1)*: Phase 1.0's verification (recorded in this doc's "Verification results" subsection) returned a definitive negative on pgroonga regconfig integration, ruling out the original design assumption. The trilemma was resolved on 2026-04-11 in favor of **option 3 (defer non-Western from Layer 1)** — Layer 1 ships with the 28 stock snowball regconfigs and `simple` as the fallback for everything else. Rationale: at 1 month into mcp-awareness development with no public users and no real signal on multilingual demand, the pragmatic choice is to ship Layer 1 fast on the verified pattern and revisit non-Western support as a deliberate follow-up release when actual demand surfaces. The decision tree (per-language parser extensions like zhparser, branched-pgroonga path, or external search index like Typesense / Meilisearch — all empirically tested in this session) is preserved in the verification artifacts and awareness records for the future evaluation. `src/mcp_awareness/language.py:ISO_639_1_TO_REGCONFIG` already contains only the 28 stock snowball entries (CJK + Hebrew were removed preemptively in #246 round 5); no further `language.py` changes are needed for this phase. `docker-compose.yaml` does not need a base-image swap. The wiring PR proceeds directly from this point.
3. Alembic: add `language regconfig NOT NULL DEFAULT 'simple'` + `tsv` generated column + GIN index + partial index on language
4. Language resolution helpers in `src/mcp_awareness/language.py` *(already landed as foundation)*
5. `lingua-language-detector>=2.0` runtime dependency *(already landed as foundation)*
6. **Write-time regconfig validation** (new, Substantive 3): startup cache of `pg_ts_config`, pre-INSERT validation, fall-through to `'simple'` + alert, cache refresh on alert miss
7. Rewrite `semantic_search` SQL to hybrid CTE (vector + FTS + RRF)
8. Rename `semantic_search` tool → `search`; keep `semantic_search` as deprecated alias for one release
9. `search` tool gains optional `language` parameter; `get_knowledge` gains optional `language` filter
10. Write tools (`remember`, `add_context`, `learn_pattern`) gain optional `language` parameter
11. **Evaluate lifting the 500-char content truncation** in `embeddings.py:212-217` (new): benchmark with full content vs 500-char cap, ship whichever wins
12. Backfill migration: detect language on existing ~700 entries via lingua-py
13. Unsupported-language alert infrastructure
14. FTS weight validation benchmark: confirm A/B/C weighting is correct for awareness data
15. **Sovereignty framework scaffolding** (new):
    - **`data_sovereignty` field on entries**: optional `Literal["strict"]` value in `entry.data`, with room for future values. Validation at write time; unknown values raise a structured error listing valid values.
    - **Write-tool parameter**: every write tool (`remember`, `add_context`, `learn_pattern`, `update_entry`, `report_alert`, `report_status`, `remind`) gains an optional `data_sovereignty` parameter. Documented in each tool's docstring so agents see it in the schema.
    - **`update_entry` sticky semantics** (see "Sticky semantics" in the sovereignty policy section): when `update_entry` is called without an explicit `data_sovereignty` parameter, the existing value is preserved. Tag changes alone cannot clear `data_sovereignty="strict"` — only an explicit `data_sovereignty=None` (or future "unset" sentinel) on a write can clear it. Test coverage must include: tag-add coerces to strict; tag-remove does NOT re-evaluate; explicit clear works.
    - **Backfill CLI tool** (`mcp-awareness-sovereignty-backfill`): one-shot operator-run tool that walks all entries, applies the current `AWARENESS_SOVEREIGNTY_STRICT_TAGS` and per-user `sovereignty_strict_tags` preferences, and coerces `data_sovereignty="strict"` on matching entries. Additive only — never removes strict from an entry. Supports `--dry-run` and `--owner-id UUID` scoping. Idempotent.
    - **Read-tool filter**: `get_knowledge` gains an optional `data_sovereignty` filter (e.g., `data_sovereignty="strict"` to list all strict entries).
    - **Tag-trigger convenience layer**:
      - Parse `AWARENESS_SOVEREIGNTY_STRICT_TAGS` env var — **default empty**, no English bias in shipped config
      - Read `users.preferences.sovereignty_strict_tags` at write time
      - If an incoming entry has any tag in the combined (env ∪ user-preference) set, coerce `data_sovereignty="strict"` before storing
    - **Routing helpers**:
      - `classify_inference_target(url_or_provider) -> Literal["B", "C", "U"]` implementing the URL allowlist specified in the [Data sovereignty policy](#automatic-trust-anchor-b-classification-url-allowlist) (including Tailscale `100.64.0.0/10`, `host.docker.internal`, RFC1918, `*.local`, IPv6 ULA, and the LAN suffix set)
      - `requires_trust_anchor_b(entry) -> bool` — returns True iff `entry.data.get("data_sovereignty") == "strict"`. The hot-path check is a single dict lookup; tag-trigger resolution happens at write time, not inference time.
    - **Operator self-certification**: implement `AWARENESS_EMBEDDING_TRUST_ANCHOR`, `AWARENESS_EXTRACTION_TRUST_ANCHOR`, plus `*_CONTRACT_REFERENCE` and `*_TRUST_ANCHOR_REFERENCE` pairs. Default classification is `U` when a provider is neither auto-classified nor operator-asserted.
    - **Deployment-time mismatch warning**: at startup, if any sovereignty trigger is configured (non-empty `AWARENESS_SOVEREIGNTY_STRICT_TAGS`, OR any existing entry has `data_sovereignty="strict"`) and no trust-anchor-B target is available, fire `report_alert(level="warning", alert_id="sovereignty-degraded-deployment")` — dismissable only via `acted_on`.
    - Document the framework in user docs (README section + deployment guide).
    - **Behavior change scope:** Phase 1 implements the framework with Ollama-local as the default provider. The routing helper is a no-op for today's awareness because all current providers are trust-anchor-B. The framework is in place, ready to activate when cloud providers are added in later phases.
16. **`get_info` tool implementation** (#235, bundled into Phase 1 — see note below):
    - New MCP tool returning version, uptime, node, transport mode, stateless flag, enabled features, recent changelog
    - Exposes extraction and embedding provider URL, classification (`B`/`C`/`U`), and any contract/trust-anchor reference the operator supplied
    - First-time-seen briefing notice plumbing: server detects new provider configuration at startup (compared against a persisted last-seen config), fires a one-shot `report_alert` that is dismissable via `acted_on`
    - Recurring briefing warning plumbing: server detects any `U`-classified provider and fires a persistent `report_alert` until resolved
    - Exposed via `get_info` so users can check the current state on demand without waiting for the briefing
17. Test coverage: vector branch, FTS branch, fusion, language resolution, regconfig validation, alert firing, sovereignty helpers, trust-anchor classification (URL allowlist + env var overrides + deployment mismatch warning), `get_info` output
18. Dogfooding regression test: the vision doc query surfaces the vision doc *and asserts the FTS branch is what rescued it* (not a false-positive rescue from vector)

**Note on #235 bundling.** Issue #235 (`get_info` tool) was originally planned as an independent feature ("small, well-scoped, natural next pick"). Round-2 QA review identified that the Phase 1 sovereignty acceptance criteria depend on `get_info` being present as a consent surface. Rather than split sovereignty scaffolding across two phases, **#235 is bundled into Phase 1 scope** so the sovereignty framework ships with its consent surface intact. The bundled scope is still manageable: `get_info` is a small tool that reads already-available server state, and the sovereignty plumbing naturally fits alongside it.

### Phase 2 — Layer 2: Multilingual embedding model

1. Run `benchmarks/semantic_search_bench.py` with `intfloat/multilingual-e5-large` against awareness data
2. **English benchmark gate:** match or exceed nomic on English; abort if regression
3. **Cross-lingual smoke tests:** EN→non-EN, non-EN→EN, non-EN→non-EN (all must pass before default swap)
4. If e5-large benchmarks close-but-borderline, switch to `granite-embedding:278m` (no migration path) and re-run gates
5. Alembic migration for vector dimension change (if e5-large or mxbai chosen — not needed for granite/jina/nomic)
6. Docker compose pulls the chosen model on startup
7. **e5 prefix convention** (if e5 chosen): embedding worker applies `"passage: "`, query path applies `"query: "`, tests assert both
8. `backfill_embeddings` mass re-embed wave
9. nomic remains a config fallback
10. README + deployment guide updates

### Phase 3 — Non-Western language support *(deferred 2026-04-11 — wiring-PR follow-on, on demand)*

Phase 1.05 selected option 3 (defer non-Western from Layer 1). Layer 1 ships with stock-language-only support. Phase 3 is a wiring-PR follow-on that activates only when there is actual demand for non-Western language support — no current users, no current signal. When Phase 3 is reactivated:

1. Survey the awareness corpus for non-Western language entries — has demand actually materialized? If no, defer further.
2. Re-evaluate the architecture options against the data of the day. Three were on the table when Phase 1.05 closed:
   - **Per-language parser extensions** (zhparser confirmed for Chinese via context7; Japanese / Korean / Hebrew equivalents need verification — `/takuyaa/ja-law-parser` is not a Postgres FTS extension)
   - **pgroonga with branched query path** (single extension, branched lexical CTE arm, two indexes per searchable column — adds real complexity to Layer 1's retrieval CTE)
   - **External search index** (Typesense — empirically verified to handle CJK with `locale`-tagged content fields in a 20-operation spike on 2026-04-11, see awareness `typesense-spike-2026-04-11` for the full test matrix; or Meilisearch — documented to handle CJK natively per its official documentation reviewed via context7 on 2026-04-11, but not empirically tested across PRs #246/#251/#257/#258. Both trade the Postgres-only data layer for a two-system topology with sync, and both unblock managed-Postgres compatibility since they're independent of Postgres extension support)
3. Pick a mechanism and ship CJK + Hebrew (and any other relevant languages) as a deliberate follow-up release with its own design pass.

The Phase 1.0 verification artifacts (PG17.9 + pgroonga 4.0.6 baseline, Step 0 negative result, Step 1 positive result for the generated-column pattern) remain valid as the starting point for any future non-Western FTS work; they are reproducible from the SQL in the "Verification results" subsection above.

### Phase 4 — Layer 3: Proposition extraction (experimental)

1. New `propositions` table + HNSW + GIN indexes + RLS policies
2. Extraction worker (background thread, separate from embedding worker)
3. Extractor prompt + phi3.5 model config + JSON schema enforcement
4. `find` tool returns propositions with backrefs + `AWARENESS_PROPOSITION_EXTRACTION` feature flag
5. `AWARENESS_PROPOSITION_EXTRACTION_MODEL` env var (default `phi3.5`)
6. Backfill on existing entries
7. Benchmark proposition retrieval vs hybrid retrieval alone on sub-document queries
8. Promote to default only after quality validation

### User-facing release packaging

- **v1 release** — Phase 1 + Phase 3 (hybrid retrieval + CJK support). User-facing story: "search is smarter, 35 languages supported lexically."
- **v2 release** — Phase 2 bundled on top of v1. User-facing story: "cross-language unified memory."
- **v3 release** — Phase 4 (experimental). User-facing story: "find the answer, not the document."

## Open questions (remaining after amendment)

1. **Proposition dedupe threshold (Layer 3)** — exact `text_hash` match, or near-duplicate detection via embedding similarity? Defer until Layer 3 implementation.
2. **Multilingual model final choice** — e5-large vs granite-278m depends on the English benchmark outcome. Run the benchmark before committing.

**Resolved in this amendment:**
- RRF k=60: stick with published default ✓
- FTS weights: initial guess + Phase 1 benchmark validation task ✓
- Tool rename: `search` + deprecated `semantic_search` alias ✓
- Per-entry language override surface: optional `language` parameter on write tools ✓
- Layer 3 extraction model: `phi3.5` default, env-configurable, local-runnable constraint ✓
- Sequencing: v1 ships Phase 1+3, v2 adds Phase 2, v3 adds Phase 4 (experimental) ✓
- bge-m3 sourcing concern: model replaced with e5-large or granite ✓

## Risks

### Layer 1 — Low-Medium (upgraded from Low after QA review)

- Generated-column + regconfig-from-another-column pattern needs PG17 verification (Phase 1.0 task). Trigger fallback documented if verification fails.
- Write-time regconfig validation is new code on the write path; must be covered by tests that exercise missing-language scenarios (explicitly).
- `ts_rank_cd` is not BM25 but is sufficient for personal-scale content. Bigger concern at web scale, not here.
- FTS behavior needs language-specific test coverage across at least 3 representative languages.
- lingua-py is a small pure-Python dep, already integrated in the foundation commit.
- **GIN + RLS at multi-tenant scale** (Substantive 5): common-term queries may see GIN matches on all owners' rows, then RLS filters. Correct but wasteful. Personal-scale (current state) doesn't have the problem; revisit if the threat model changes. Noted as future scaling concern.

### Layer 2 — Low-Medium

- Chosen model must match or exceed nomic on English — blocked on benchmark.
- Cross-lingual smoke tests must pass before default swap (new acceptance criterion).
- Re-embed wave briefly degrades production search recall during the migration.
- Larger model → longer embed latency (acceptable for background worker).
- 1024-dim vectors are ~33% larger storage (if e5-large or mxbai chosen; zero change for granite).
- **e5 prefix convention asymmetry** (if e5 chosen): test-enforced symmetry is mandatory. Missing a prefix is silent degradation.

### Layer 3 — Medium-High (upgraded after QA review)

- Extraction quality ceilings recall on that path; mitigation is dual-index with entry-level embeddings as recall fallback.
- **Non-determinism of LLM extraction** — fundamental, not fixable. Tests must use fixed seeds or fuzzy matching.
- **Backref staleness on edits** — committed to mark-stale + background re-extract; accept the staleness window.
- **Cloud extractor privacy hazard** — governed by the [Data sovereignty policy](#data-sovereignty-policy). Layer 3 initial release ships trust-anchor-B candidates only (provider-specific cloud integration is out of scope for the experimental release); trust-anchor-C is acceptable in principle once a supported path exists.
- LLM drift requires per-row `extractor_model` tracking.
- Short/structured entries need skip rules.
- Write-time LLM cost is nonzero (free local, billable cloud).
- Backfill is the most expensive one-time operation.
- Extraction prompt is production code requiring maintenance.

### Non-Western FTS extension — Low-Medium (raised after #246 QA review)

Extension choice is open pending Phase 1.05 (see "pgroonga regconfig integration is unverified" in the Layer 1 section). Risk level depends on which option Phase 1.05 selects:

- **Per-language parser extensions (zhparser + equivalents):** Low per-language, but the number of extensions to install, package, and maintain scales with language count. Japanese / Korean / Hebrew parser extensions are not yet verified — if equivalents don't exist or aren't maintained, affected languages fall back to `'simple'`.
- **pgroonga with branched CTE:** Medium. Branched query path adds real complexity to Layer 1's retrieval CTE and requires two indexes per searchable column. ~150MB image-size increase. New operational dependency. Branched CTE is harder to reason about and harder to benchmark than the single-path design.
- **Defer from Layer 1:** Low. Zero operational cost on Layer 1 shipping; CJK + Hebrew become a follow-on release. The tradeoff is that Layer 1's language-support story has a visible hole.

## Deployment compatibility and interface localization

### Managed Postgres (AWS RDS, Aurora, GCP Cloud SQL, Azure Database)

Most of this design runs unchanged on managed Postgres services. Specifically, these decisions are all stock Postgres features available on RDS, Aurora PostgreSQL-compatible, Cloud SQL, and Azure Database:

- `pgvector` + HNSW indexes (available on RDS since 2023, Aurora shortly after)
- Standard Postgres full-text search (`tsvector`, GIN, `regconfig`, `plainto_tsquery`, `ts_rank_cd`)
- Per-row `regconfig` in a generated `tsvector` column (Postgres 12+; still subject to the Phase 1.0 verification task — see below for the managed-provider extension of that task)
- Row-level security and `FORCE RLS`
- JSONB with GIN indexes
- All application-level features: sovereignty framework, `data_sovereignty` field, hybrid retrieval CTE, `get_info`, session persistence, embedding and extraction workers, multi-tenant RLS

**Not required for hybrid retrieval** (but sometimes present in awareness deployments for other reasons): `wal_level=logical` is part of the standard awareness Postgres parameter set for Debezium CDC readiness (see `docs/data-dictionary.md`), not for anything in this design. Operators deploying only hybrid retrieval do not need to configure it.

**Phase 1 and Phase 2 ship on managed Postgres with zero issues.** Anyone deploying awareness on AWS/GCP/Azure can use the managed service for Postgres and run awareness itself on EC2/EKS/Fargate/GKE/AKS/Cloud Run — standard modern cloud deployment.

### Phase 3 (non-Western language support) is likely incompatible with managed Postgres *(deferred — see Phase 1.05 closure above)*

**With Phase 1.05 closed in favor of deferral (2026-04-11), this section becomes contingent on Phase 3 reactivation** when demand for non-Western language support surfaces. The analysis is preserved below as the starting point for that future evaluation. The managed-Postgres compatibility gap is the *strongest* argument for the external-search-index path (Typesense / Meilisearch) when that future evaluation happens — those engines are independent of Postgres extension support and would unblock managed-Postgres deployments entirely.

**Neither `pgroonga` nor `zhparser` is available on AWS RDS, Aurora, GCP Cloud SQL, or Azure Database.** Both are third-party extensions that the managed-database providers do not include in their supported extension lists as of this design's date. This is a managed-Postgres ecosystem limitation, not something we can resolve server-side — and it holds regardless of which Postgres-side mechanism a future Phase 3 reactivation selects. If reactivation chooses per-language parser extensions, Japanese / Korean / Hebrew equivalents are expected to have the same managed-Postgres gap once they're identified.

The sections below are written against pgroonga as a concrete example; substitute the chosen extension(s) after Phase 1.05 and the analysis carries forward.

**Deployment matrix for CJK language support:**

| Deployment shape | Works? | CJK via pgroonga? | Fallback |
|---|---|---|---|
| RDS Postgres + Ollama on EC2/EKS | ✅ | ❌ | `'simple'` regconfig (word-boundary tokenization, no stemming) |
| Aurora Postgres-compatible + Ollama on EC2/EKS | ✅ | ❌ | `'simple'` regconfig |
| RDS/Aurora + enterprise-tier OpenAI embeddings | ⏳ once [#111](https://github.com/cmeans/mcp-awareness/issues/111) ships and is configured as trust-anchor-C per the sovereignty policy | ❌ | `'simple'` regconfig |
| Self-managed Postgres on EC2 (custom image with pgroonga) + Ollama | ✅ | ✅ | full feature set |
| EKS/GKE/AKS with custom Postgres container + Ollama | ✅ | ✅ | full feature set |
| Fargate/Cloud Run + RDS + OpenAI Enterprise | ⏳ once [#111](https://github.com/cmeans/mcp-awareness/issues/111) ships and is configured as trust-anchor-C per the sovereignty policy | ❌ | `'simple'` regconfig |

**Graceful degradation.** Phase 3's pgroonga integration is not all-or-nothing. When pgroonga is not available, the sovereignty policy's unsupported-language fallback kicks in: CJK language writes fall back to `'simple'` regconfig (word-boundary tokenization without stemming), FTS still works but loses stem-based recall, and the vector branch handles cross-lingual retrieval via the Layer 2 embedding model. The per-write alert (`missing-ts-config-{lang}`) fires so operators know their deployment has degraded CJK support.

**For the managed awareness cloud offering (future):**

- **Option A:** RDS/Aurora + accept no pgroonga. CJK customers get degraded (but working) retrieval via `'simple'` + cross-lingual vector. Simpler operationally.
- **Option B:** Self-managed Postgres on EKS with a custom image. Full feature set including pgroonga. Operational cost: we manage Postgres upgrades, backups, failover, monitoring.
- **Option C:** Hybrid. RDS/Aurora for most customer segments, self-managed for CJK segments. Probably too operational for Phase 1 of a managed offering.

**Decision for this design:** none. The managed offering is a future concern. This subsection exists to document the tradeoff so the eventual decision is informed.

### Interface localization (separate follow-up — #242)

The hybrid retrieval + multilingual design makes *data* language-agnostic but keeps the *interface* (tool docstrings, prompt text, error messages, CLI help, `instructions.md`, briefing template wrapper strings) in English. This is a deliberate dual-lane framing:

- **Protocol surface stays English.** Tool names, docstrings, prompts, errors, CLI help all stay in English — like MCP itself, like SQL keywords, like Python syntax. Modern LLM clients translate technical English well enough that the runtime translation tax is small, and shipping a translation catalog for 35+ languages is a maintenance burden that pays off only at a scale the project hasn't hit.
- **Data stays native.** Entries, search results, embeddings, FTS, and the sovereignty control signal all work across languages. This is where the user actually lives and it's what the multilingual work is solving.

**Two specific exceptions** where interface English bleeds into user-facing content enough to justify localization:

1. **Briefing template wrapper strings** — "Status summary:", "No alerts", "Recent activity" — headings that mix with the user's own content in the generated briefing
2. **`instructions.md`** — server instructions read by the client LLM at connection time, which shape how the agent interacts with awareness

These two hooks are tracked as **[#242](https://github.com/cmeans/mcp-awareness/issues/242)** as a separate follow-up issue, not Phase 1 scope. The issue depends on Phase 1 landing first (specifically `get_info` and `users.preferences.language` from the sovereignty work) and can ship in parallel with Layer 2 or Layer 3.

**Translation pipeline (per the round-5 discussion):** LLM-generated initially, with community contributions via Issues and PRs welcome. Native speakers can open PRs with corrections or new languages; the maintainer reviews. Quality floor: no partial translations — a language either has both briefing template + instructions or falls back entirely to English.

## Out of scope

- **#184 response size cap** — Layer 3 mitigates it for the search path, but other read tools still need their own cap. Tracked separately.
- **Federation across language instances** — long-term future work; current design is single-instance multilingual (Option A from the architecture discussion).
- **Custom BM25 implementation** — `ts_rank_cd` is good enough for personal-scale.
- **OpenAI embedding provider (#111)** — parallel work; tracked independently.
- **Cloud-hosted extraction models (Layer 3)** — explicitly out of scope for the initial Layer 3 release.

## Acceptance criteria

### Layer 1 (Phase 1)

- [ ] Schema verification task (Phase 1.0) completed and documented
- [ ] Dogfooding regression query returns the vision doc as top result, **with assertion that the FTS branch is what rescued it**
- [ ] Unsupported-language write fires a `report_alert` and falls back to `'simple'` without failing the INSERT
- [ ] No regression on pure-English recall vs the current nomic-based search
- [ ] `search` tool runs vector + FTS + RRF in a single CTE
- [ ] `language` parameter on `search` and `get_knowledge`; optional override on write tools
- [ ] `semantic_search` tool name kept as deprecated alias for one release
- [ ] FTS weight validation benchmark documents the A/B/C choice
- [ ] Backfill re-detects language on all existing entries without loss
- [ ] Test coverage across vector branch, FTS branch, fusion layer, language resolution, regconfig validation, alert firing
- [ ] 500-char content truncation investigation completed with a committed direction (lift or keep)
- [ ] `data_sovereignty` field accepted on all write tools; unknown values return structured errors listing valid values
- [ ] `data_sovereignty` value round-trips through storage (`entry.data.data_sovereignty`) and is visible in read results
- [ ] `get_knowledge(data_sovereignty="strict")` filter returns only strict entries
- [ ] `get_info` exposes aggregate counts of strict vs unconstrained entries per caller
- [ ] Tag-trigger convenience layer: `AWARENESS_SOVEREIGNTY_STRICT_TAGS` parsing, `users.preferences.sovereignty_strict_tags` reading, write-time coercion of `data_sovereignty="strict"` when a matching tag is present
- [ ] **Shipped default for `AWARENESS_SOVEREIGNTY_STRICT_TAGS` is empty** — no English bias, verified in the deployment guide
- [ ] **`update_entry` sticky semantics**: tag-add can coerce to strict, tag-remove does NOT re-evaluate sovereignty, explicit `data_sovereignty=None` clears it. All three paths covered by tests.
- [ ] **Backfill CLI tool** (`mcp-awareness-sovereignty-backfill`) implemented with `--dry-run` and `--owner-id` flags; idempotent; additive-only semantics tested (never removes strict from an entry)
- [ ] User-facing documentation explains the write-time-only coercion limitation and points at the backfill CLI
- [ ] Sovereignty framework scaffolding (trust-anchor classification helper with URL allowlist including Tailscale CGNAT, operator self-certification env vars, default-to-U behavior) implemented and unit-tested, even though all Layer 1+Phase 1 providers are trust-anchor-B (routing is a no-op at this stage)
- [ ] `get_info` tool (#235) exposes extraction and embedding provider trust-anchor classification plus contract/trust-anchor references
- [ ] First-time-seen briefing notice fires on provider configuration changes
- [ ] Unprotected provider detection fires a persistent briefing warning (no unprotected providers in Layer 1+Phase 1, but the detection code is tested with a test fixture)
- [ ] Deployment-time mismatch warning fires when sovereignty triggers are configured without a trust-anchor-B target available (tested with a test fixture)

### Layer 2 (Phase 2)

- [ ] Benchmark report: chosen model vs nomic-embed-text on English (recall@k, latency, storage)
- [ ] **Cross-lingual smoke tests pass**: EN→non-EN, non-EN→EN, non-EN→non-EN-same-lang
- [ ] Alembic migration for vector dimension change (if applicable to the chosen model)
- [ ] Docker compose pulls the chosen model on startup
- [ ] (If e5 family) embedding worker applies `"passage: "` prefix; query path applies `"query: "` prefix; tests assert both
- [ ] `backfill_embeddings` re-embeds all existing data with the new model
- [ ] nomic remains a valid config fallback
- [ ] Japanese query returns English entries on the same topic
- [ ] English query returns Japanese entries on the same topic
- [ ] Spanish query returns Spanish entries on the same topic
- [ ] Documentation update (README + deployment guide)
- [ ] If any trust-anchor-C embedding path ships as part of Phase 2: sovereignty benchmark published (strict-mode vs best-available quality comparison) before the feature ships; the embedding worker honors `data_sovereignty="strict"` and routes strict entries to trust-anchor-B only; consent surface (get_info + first-time notice) reflects the new provider

### Layer 3 (Phase 4, experimental)

- [ ] `propositions` table + HNSW + GIN + RLS policies
- [ ] Background extraction worker
- [ ] Extractor prompt + `phi3.5` default + `AWARENESS_PROPOSITION_EXTRACTION_MODEL` env var
- [ ] `find` tool returns propositions with entry backrefs
- [ ] Dedupe by `text_hash` on edit; propositions surviving an edit are preserved
- [ ] Entry-level embeddings retained as recall fallback
- [ ] Feature flag (`AWARENESS_PROPOSITION_EXTRACTION=true`) gating
- [ ] Trust-anchor-B default extractor (phi3.5 or equivalent local Ollama model); no trust-anchor-C providers in the initial release candidate list
- [ ] Sovereignty routing honored by extraction worker: entries with `data_sovereignty="strict"` get no proposition extraction if the configured extractor is not trust-anchor-B
- [ ] Benchmark: proposition retrieval improves recall on sub-document queries vs Layer 1+2 alone
- [ ] Smoke test: "retire at 62" query returns the matching proposition, not the full retirement-planning entry
- [ ] If any trust-anchor-C extraction path ships in a later release: sovereignty benchmark published, consent surface updated, sovereignty routing verified

## Merge checklist (after amended #241 merges)

- [ ] Close #195 with a comment pointing to this design doc and issues #238/#239/#240
- [ ] Update issue #239 body: drop bge-m3, add e5-large/granite candidates + e5 prefix convention + cross-lingual smoke tests
- [ ] Update issue #240 body: drop qwen, add phi3.5 default + local-runnable constraint + non-determinism/staleness risks
- [ ] Update issue #235 body: note that `get_info` is now bundled into Phase 1 as a dependency of the sovereignty consent surface
- [ ] Update issue #111 body: any cloud embedding provider shipped as a default must be enterprise-tier (trust-anchor-C per the sovereignty policy) — zero-retention contract, BAA, no-training clause; consumer-tier configurations trigger the `U` classification and the unprotected-provider log warning
- [ ] Cross-link issue #242 (interface localization follow-up) from this design doc's "Deployment compatibility and interface localization" subsection — already done, but verify the link works after merge

## Post-Phase-1 follow-ups

- [ ] **Extract sovereignty policy to its own document** (`docs/policy/data-sovereignty.md`) once the policy stabilizes through Phase 1 implementation. The policy governs all awareness inference paths, not just hybrid retrieval — future contributors looking for "the data sovereignty policy" should find it as a top-level policy doc, not buried inside a design doc. Leave a stub pointer in this design doc so the reference stays intact.
- [ ] **`text_hash` with language consideration** for Layer 2: if a user corrects an entry's language after the fact, the current `text_hash` doesn't include language so the embedding worker won't re-embed. Layer 1 doesn't need this (vector branch ignores language), but Layer 2 should evaluate whether language belongs in the composed text or in a separate hash component.

## References

- Dogfooding finding — awareness entry `06f85fd0` (2026-03-24)
- 500-char truncation source — `src/mcp_awareness/embeddings.py:212-217`
- Cormack, Clarke, Büttcher, *Reciprocal Rank Fusion outperforms Condorcet and individual Rank Learning Methods* (2009)
- Chen et al., *Dense X Retrieval: What Retrieval Granularity Should We Use?* (2023) — https://arxiv.org/abs/2312.06648
- Wang et al., *Text Embeddings by Weakly-Supervised Contrastive Pre-training* (E5 paper, 2022) — https://arxiv.org/abs/2212.03533
- IBM Granite embedding — https://www.ibm.com/granite
- Postgres full-text search docs — https://www.postgresql.org/docs/current/textsearch.html
- Postgres text search configurations — https://www.postgresql.org/docs/current/textsearch-configuration.html
- pgroonga — https://pgroonga.github.io/
- zhparser (Chinese FTS parser extension, verified counter-example for Phase 1.05) — https://github.com/amutu/zhparser
- lingua-py — https://github.com/pemistahl/lingua-py
