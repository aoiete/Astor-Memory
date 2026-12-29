# REST API reference

> **Status:** v1.17.115.
> **124 routes** registered in `astor_memory/server.py`. This document covers all of
> them. Every response shape was traced to a literal `return {...}` in the handler
> or in the helper it delegates to; where a shape could not be traced that way the
> entry is marked `<!-- TODO verify -->` rather than guessed.

Base URL: `http://127.0.0.1:7803` (default). The server module and the
legacy `restart.py` daemon both bind to this port.

For all POST endpoints, send `Content-Type: application/json`.

---

## Table of contents

1. [Authentication and global gates](#authentication-and-global-gates)
2. [ACL: actor / role resolution](#acl-actor--role-resolution)
3. [Core write / read](#core-write--read)
   - [`POST /v1/write`](#post-v1write)
   - [`POST /v1/read`](#post-v1read)
   - [`POST /v1/forget`](#post-v1forget)
   - [`POST /v1/read/multi`](#post-v1readmulti)
   - [`POST /v1/classify`](#post-v1classify)
   - [`GET /v1/context`](#get-v1context)
   - [`GET /v1/identity`](#get-v1identity)
4. [Facts (`/v1/fact/*`)](<#facts-v1fact>)
   - [`GET /v1/fact/<id>`](#get-v1factid)
   - [`POST /v1/fact/<id>/set_status`](#post-v1factidset_status)
   - [`POST /v1/fact/<id>/distill`](#post-v1factiddistill)
   - [`POST /v1/fact/<id>/distill_auto`](#post-v1factiddistill_auto)
   - [`GET /v1/fact/<id>/provenance`](#get-v1factidprovenance)
   - [`POST /v1/fact/<id>/provenance`](#post-v1factidprovenance)
   - [`GET /v1/fact/<id>/lineage`](#get-v1factidlineage)
   - [`GET /v1/fact/<id>/graph.dot`](#get-v1factidgraphdot)
   - [`GET /v1/fact/<id>/versions`](#get-v1factidversions)
   - [`POST /v1/fact/<id>/restore`](#post-v1factidrestore)
5. [Visibility + distill governance](#visibility--distill-governance)
   - [`POST /v1/visibility/check`](#post-v1visibilitycheck)
   - [`POST /v1/visibility/abstract`](#post-v1visibilityabstract)
   - [`POST /v1/admin/user/<user_id>/toggle_distill`](#post-v1adminuseruser_idtoggle_distill)
6. [Episodes (`/v1/episode/*`)](<#episodes-v1episode>)
   - [`POST /v1/episode`](#post-v1episode)
   - [`GET /v1/episode/<id>`](#get-v1episodeid)
   - [`GET /v1/episode/list`](#get-v1episodelist)
   - [`GET /v1/episode/by_fact/<fact_id>`](#get-v1episodeby_factfact_id)
   - [`POST /v1/episode/link`](#post-v1episodelink)
7. [Skills (`/v1/skill/*`)](<#skills-v1skill>)
   - [`GET /v1/skill`](#get-v1skill)
   - [`GET /v1/skill/<name>`](#get-v1skillname)
   - [`POST /v1/skill/<name>/invoke`](#post-v1skillnameinvoke)
   - [`POST /v1/skill/chain`](#post-v1skillchain)
   - [`POST /v1/skill/recommend`](#post-v1skillrecommend)
8. [Bitemporal](#bitemporal)
   - [`POST /v1/bitemporal/invalidate`](#post-v1bitemporalinvalidate)
   - [`GET /v1/bitemporal/lifecycle/<fact_id>`](#get-v1bitemporallifecyclefact_id)
   - [`POST /v1/bitemporal/active`](#post-v1bitemporalactive)
   - [`POST /v1/bitemporal/cascade_forget`](#post-v1bitemporalcascade_forget)
9. [Chat chunks (`/v1/chat/*`)](<#chat-chunks-v1chat>)
   - [`POST /v1/chat/ingest`](#post-v1chatingest)
   - [`POST /v1/chat/recall`](#post-v1chatrecall)
   - [`POST /v1/chat/cluster/rebuild`](#post-v1chatclusterrebuild)
   - [`POST /v1/chat/cluster/recall`](#post-v1chatclusterrecall)
10. [Structured recall surfaces](#structured-recall-surfaces)
    - [`GET /v1/mental_model`](#get-v1mental_model)
    - [`GET /v1/mental_model/list`](#get-v1mental_modellist)
    - [`GET /v1/knowledge_page`](#get-v1knowledge_page)
    - [`GET /v1/knowledge_page/list`](#get-v1knowledge_pagelist)
    - [`POST /v1/knowledge_page/upsert`](#post-v1knowledge_pageupsert)
    - [`GET /v1/graph_recall`](#get-v1graph_recall)
    - [`GET /v1/graph_recall/entities`](#get-v1graph_recallentities)
    - [`POST /v1/consult`](#post-v1consult)
    - [`POST /v1/precedent`](#post-v1precedent)
    - [`POST /v1/experience`](#post-v1experience)
    - [`POST /v1/experience/match`](#post-v1experiencematch)
11. [Peer network (`/v1/peer/*`)](<#peer-network-v1peer>)
12. [Bindings + API keys (`/v1/binding/*`)](<#bindings--api-keys-v1binding>)
13. [Grants (cross-user private access)](#grants-cross-user-private-access)
14. [Auto-link (v1.2.3)](#auto-link-v123--2026-08-16)
15. [Cascade write queue](#cascade-write-queue-v120--2026-08-16)
16. [Lifecycle: dedup + merge](#lifecycle-dedup--merge)
17. [Reflection + failure loop](#reflection--failure-loop)
18. [Stats, health + audit](#stats-health--audit)
19. [Admin, installer + session auth](#admin-installer--session-auth)
20. [Export](#export)
21. [Static + dashboard surfaces](#static--dashboard-surfaces)
22. [Versioning this reference](#versioning-this-reference)

---

## Authentication and global gates

Three independent mechanisms sit in front of every route. They are evaluated in
`before_request` / `_astor_dashboard_auth_gate` before any handler runs.

### 1. Global passcode gate

`_astor_dashboard_auth_gate` (server.py L2416) requires a valid dashboard session
token (or an accepted Bearer key) on **every** route except these exempt paths:

| Exempt path | Why |
|---|---|
| `/dashboard/*` | the dashboard shell itself must load to show the passcode screen |
| `/static/*` | static assets |
| `/`, `/index.html`, `/favicon.ico`, `/style.css`, `/app.js` | root-served dashboard assets |
| `/v1/health` | liveness probes must work unauthenticated |
| `/v1/auth/*` | the passcode exchange itself |

Everything else — including every `/v1/*` data route — returns **401**
`{"error": "passcode_required"}` when the gate is armed and no credential is
presented.

`GET /v1/health` on an **unauthenticated** call returns only:

```json
{"status": "ok", "version": "1.17.115"}
```

The full payload (`astor_dir`, `dbs`, `v116x_tier_routing`, `pii_gate`) is
returned only to an authenticated caller.

### 2. Bearer API keys

`Authorization: Bearer astor_sk_…` (server.py L2146) authenticates machine
callers. Semantics:

- An **invalid** or revoked key → **401** `{"error": "invalid_api_key"}`.
- An API key is **never** granted the `admin` role, even if the key's owner is an
  admin. The request context is forced to `role='user'`.
- The body fields `user` and `user_id` are **rewritten** to the key's owner. A
  key holder cannot address another user's data by lying in the body.
- A non-admin key attempting a cross-user write → **403**
  `{"error": "cross_user_forbidden"}`.

Keys are issued by [`POST /v1/binding/api-key`](#post-v1bindingapi-key). The
plaintext secret is returned exactly once, at issue time; the list endpoint only
ever returns `key_id` + fingerprint.

### 3. `X-Actor` header

`X-Actor` overrides the actor derived from the body. **Since v1.17.53 it is
honoured on `GET` requests as well as `POST`** — before that, a `GET` route
silently ignored it and resolved the actor from the query string / default.

### Tier normalization

`tier` accepts `public`, `source`, `private`, `repo`, and — in production —
`admin`. `tier=admin` is **legal online** and is normalized to
`tier=private` + `user_id=<the resolved actor's id>`. It is not a storage tier
of its own; nothing is stored under a literal `admin` tier.

### Session token exchange

| Route | Body / query | Response | Errors |
|---|---|---|---|
| `POST /v1/auth/passcode` | body `passcode` | `{"ok": true, "token": "...", "expires_in": <int>}` | `401 bad_passcode`, `429 too_many_attempts` |
| `GET /v1/auth/session` | — | `{"ok": true, "expires_in": <int>}` (or `{"ok": true, "loopback": true}` when the caller is on loopback) | — |
| `POST /v1/auth/logout` | — | `{"ok": true}` | — |

The passcode is never returned by any endpoint. It is compared in constant time
and repeated wrong guesses are throttled per client, so online guessing is slower
than offline guessing.

---

## ACL: actor / role resolution

Every POST endpoint routes through `before_request`, which resolves the
caller's `(actor, role)` from `bot-binding.db user_meta.role`. See
[`architecture.md`](./architecture.md) § "ACL enforcement flow" for the
full pipeline. The relevant body fields per request:

| Field | Required | Notes |
|---|---|---|
| `user` | always | The caller. Resolves to actor+role via `user_meta.role`. `admin` alias → `first_admin`. Unknown users → fail-closed as `first_admin` (with audit row). |
| `tier` | optional | `public` (default), `source`, `private`, `repo`. `admin` normalizes to `private` + actor id. |
| `user_id` | when cross-user | For `tier=private`: filters which user's DB. Defaults to `user`. Cross-user reads require admin role; user role gets `403 cross_user_forbidden`. |
| `repo_id` | when `tier=repo` | Hash of the git remote URL. See CHANGELOG v1.1.0. |

**Error responses for ACL failures**:

| Status | `error` | Meaning |
|---|---|---|
| 401 | `passcode_required` | Global passcode gate: no session token / key presented |
| 401 | `invalid_api_key` | Bearer key unknown or revoked |
| 401 | `acl_unresolved` | ACL context could not be built (see `/v1/context`, `/v1/classify`) |
| 403 | `permission_denied` | `astor_check_*` from downstream code raised (e.g. user → source tier) |
| 403 | `cross_user_forbidden` | Cross-user access attempted by a `user` role |
| 403 | `acl_init_failed` | `astor_init_acl` itself failed (bad tier / missing user_id for private) |
| 403 | `acl_denied` | Knowledge-page / graph-recall ACL rejection |
| 403 | `admin_only` / `admin required` | Endpoint requires admin role |

---

## Core write / read

### `POST /v1/write`

Write a fact through `bus` (canonical store) + `forge` (extraction) +
`nest` (embedding). The `mode` parameter controls extraction cost:

- `auto` (default): regex for short text (<200 chars), raw `none` for long
  bulk paste — zero LLM cost on average
- `regex`: pure regex, zero LLM
- `none`: skip extraction entirely, write raw text
- `llm`: opt-in to LLM extraction (cost = ~$0.001/call)

**Body**

| Field | Required | Default | Notes |
|---|---|---|---|
| `text` | yes | — | The fact to remember |
| `user` | no | `admin` | Caller id (resolves role from user_meta) |
| `mode` | no | `auto` | Extraction mode (see above) |
| `tier` | no | `public` | `public`/`source`/`private`/`repo` (`admin` → `private`+actor) |
| `tier_hint` | no | — | Advisory tier hint; server validates and may reject |
| `scope` | no | `long_term` | `long_term`/`short_term`/`profile`. `profile` auto-routes to `private`. |
| `user_id` | when private | `user` | Target user (cross-user requires admin) |
| `repo_id` | when `tier=repo` | — | Per-repo isolation (MemoraX pattern) |
| `mirror_to_source` | no | `false` | Admin-only. If `tier=public` + `true`, also writes to `source` tier |
| `kind` | no | — | Fact kind (e.g. `lesson`, `failure_pattern`, `mental_model`) |
| `importance` | no | — | 0..1 |
| `confidence` | no | — | 0..1 |
| `tags` | no | — | List of tags |
| `session_id` | no | — | Groups facts of one session (see `/v1/fact/<id>` `neighbours`) |
| `platform`, `chat_id` | no | `''` | Channel provenance |
| `entities` | no | — | Pre-extracted entities |
| `metadata` | no | — | Free-form JSON |
| `policy_model` | no | — | Which model produced this fact (v1.17.117). Stored in the canonical metadata; surfaced by `/v1/precedent`. Absent or blank stores nothing |
| `event_time` / `event_ts` | no | — | Bitemporal event timestamp |
| `outcome` | no | — | Experience outcome (`success`/`partial`/`failure`/`neutral`) |
| `success_signal` | no | — | Marks a success experience |
| `visibility` / `visibility_hint` | no | — | Shared-tier visibility control; server re-judges |
| `pii_policy`, `pii_scan` | no | — | PII gate control |
| `behavior_class` | no | — | Validated; invalid → `400 invalid_behavior_class` |
| `capture_intent` | no | — | Why the caller is writing |
| `coref_resolve`, `coref_window` | no | `false`, `10` | Coreference resolution over the last N facts |
| `explicit`, `evidence_quote`, `source_ref`, `source_hash` | no | — | Provenance / evidence fields |
| `provenance_kind`, `provenance_agent` | no | — | Provenance edge metadata |
| `filter_noise` | no | — | Drop low-signal facts before promote |
| `async_write` | no | — | Return **202** with a queued status instead of blocking |
| `async_embed` | no | — | Enqueue embedding; response carries `async_embed_jobs` |
| `debug_timing` | no | — | Adds `w_stages_ms` stage timings to the response |

**Response 200**

```json
{
  "event_id": 4567,
  "fact_ids": [123],
  "count": 1,
  "tier": "public",
  "scope": "long_term",
  "mirrored": [],
  "dedup": false,
  "stable_id": "...",
  "entities_per_fact": [0],
  "success_experience_ids": [],
  "coref_resolutions": [],
  "invalidated": [],
  "experience_id": null,
  "experience_deduped": false,
  "experience_occurrence": 0,
  "server_resolved_tier": "public",
  "async_embed": false,
  "async_embed_jobs": 0,
  "effective_user_id": "admin",
  "visibility_report": {},
  "routed_to_private": false,
  "w_stages_ms": {},
  "related_lessons": [
    {
      "fact_id": 9021,
      "content": "When the embed queue stalls, replay before restarting…",
      "kind": "lesson",
      "similarity": 0.812,
      "tier": "public"
    }
  ]
}
```

`related_lessons` (server.py L5825-5830) is a **write-time lesson surfacing**:

- At most **2** entries, ordered by `similarity` descending.
- Drawn from rows with `kind IN ('lesson','failure_pattern')` and `tombstoned=0`,
  across every scope returned by `_meta_recall_tiers(tier, user)`.
- Each entry carries `fact_id`, `content` (**truncated to 300 chars**), `kind`,
  `similarity` (rounded to 3 decimals) and `tier`.
- The fact(s) just written and any `source` mirror rows are **excluded**.
- Any exception inside the lookup degrades the field to `[]` — the write itself
  always succeeds.

**Response 202** (async write): `{"event_id", "fact_ids", "count", "tier", "scope",
"async_write": true, "status", "detail", "server_resolved_tier", "latency_ms",
"effective_user_id"}`.

**Errors**: `400 text required`, `400 invalid scope`, `400 invalid_tier`,
`400 invalid_tier_hint`, `400 invalid_behavior_class`, `400 invalid_agent_context`,
`400 tier=repo requires user=<repo_id> or repo_id=<id>`, `403 permission_denied`
(user → source tier), `403 cross_user_forbidden`, `403 acl_init_failed`,
`409 cross_channel_inconsistency`, `409 pii_blocked`.

---

### `POST /v1/read`

Recall similar facts via hybrid vector + BM25 search.

**Body**

| Field | Required | Default | Notes |
|---|---|---|---|
| `query` | yes | — | Free-form query string |
| `user` | no | — | Filter by user_id |
| `user_id` | when private | `user` | Filter to one user's private DB |
| `top_k` | no | 5 | Number of results |
| `tier` | no | `public` | Recall target tier |
| `repo_id` | when `tier=repo` | — | Repo scope |
| `kinds` | no | — | Restrict to these fact kinds |
| `memory_class` | no | — | List or comma-separated string (v1.14.74 Hindsight ACL) |
| `routing_strategy` | no | `auto` | v1.16.54. `auto` \| `graph` \| `dense` \| `hybrid`. `auto` uses `nest.retrieval_router.choose_route()` on query features; `hybrid` is the v1.10.9 back-compat baseline |
| `hybrid` | no | `true` | Use both vector (60%) + BM25 (40%); set `false` for pure vector |
| `bm25_weight` / `vec_weight` | no | 0.4 / 0.6 | Override hybrid weight |
| `use_rrf`, `rrf_k` | no | — | Reciprocal-rank fusion instead of weighted sum |
| `mmr_lambda` | no | 0.7 | v1.15.33 (Ship M): MMR diversity/relevance trade-off, clamped [0,1]. 1.0 = pure relevance. Env `ASTOR_MMR_LAMBDA`; `ASTOR_MMR=0` disables MMR |
| `rerank` | no | `null` | Optional rerank stage |
| `hyde` | no | `false` | v1.15.34 (Ship O): HyDE for short queries (<8 tokens). Env `ASTOR_HYDE=1`. Needs `OPENAI_API_KEY` or `OPENROUTER_API_KEY` |
| `missing_hint` | no | — | v1.15.0 (Ship A): evidence-gap hint used to expand the BM25/vector query |
| `entity_filter` | no | — | v1.15.0 (Ship A): restrict hits to facts containing any of these entity names |
| `topic` / `topics` / `topics_str` | no | — | Topic boost inputs |
| `topic_boost_factor` | no | 1.10 | Multiplier applied to on-topic hits |
| `wing` | no | — | Memory-palace wing filter; must be a string |
| `session_id` | no | — | Restrict to one session |
| `consult` | no | — | Force the consult (success/failure/lesson) path |
| `intent` | no | — | Caller-declared intent |
| `query_timestamp`, `since_ts`, `until_ts` | no | — | Time scoping |
| `time_parse` | no | `true` | Parse natural-language time expressions in the query |
| `time_boost`, `time_boost_days`, `time_boost_factor` | no | `true`, 7, 1.10 | Recency boost |
| `recall_aware_decay` | no | `true` | Decay scores by prior recall frequency |
| `query_rewrite`, `query_rewrite_min_hits` | no | `true`, 2 | Rewrite the query when the first pass returns too few hits |
| `query_adaptive` | no | `true` | Adapt weights to the query shape |
| `token_budget` | no | `null` | Cap the total returned token count |
| `include_episodes` | no | — | Also return linked episodes |
| `expected_source_hashes` | no | — | Provenance verification |
| `peer_fanout` | no | `false` | v1.15.24 (Ship H): PPS auto-trigger. `true` → fan out to eligible peers when local recall is empty |
| `level` | no | `L2` | v1.17.30 progressive loading. `L0` → one-sentence abstract, `L1` → abstract + digest, `L2` → full text. Each result carries `abstract`, `overview`, `level_text`, `level`; `content` always stays the full text |

**Response 200**

```json
{
  "count": 3,
  "results": [
    {
      "fact_id": 359,
      "content": "...",
      "kind": "system_event",
      "namespace": "/tenant/admin/actor/discord:.../project/...",
      "user_id": "admin",
      "similarity": 0.85,
      "score_kind": "hybrid",
      "confidence": 0.9,
      "importance": 0.85,
      "tags": null,
      "keywords": ["coffee", "dark-roast", "preference"],
      "context": "User stated preference for dark roast coffee over light."
    }
  ],
  "conflicts": [],
  "conflict_note": null,
  "pending_count": 0,
  "dropped_tombstoned": 0,
  "dropped_oversize": 0,
  "intent": null,
  "top_hit_score": 0.85,
  "routing_decision": {"strategy": "hybrid", "reason": "..."},
  "recall_aware_decay": true,
  "meta_recall": {"triggered": true, "injected_count": 2},
  "peer_dispatched": false,
  "peer_count": 0,
  "peer_results": [],
  "peer_per_peer": [],
  "peer_local_error": null,
  "query_rewrite_used": false,
  "tiers_searched": ["public"],
  "missed_tiers": [],
  "time_boost_applied": false,
  "time_scoped": false,
  "time_fell_back": false,
  "topic_boost_applied": false,
  "topics_used": []
}
```

`meta_recall` (server.py L8845-8848) reports whether the meta-recall injection
fired for this query:

```json
{"triggered": true, "injected_count": 2}
```

**`injected_count` counts only the `_meta` (patterns) channel.** Lessons, mental
models and knowledge pages injected by the same pass are *not* included in it, so
`triggered: true` with `injected_count: 0` is a normal outcome.

**`score_kind`** — every result carries it, and it says how that row's
`similarity` was computed:

| value | meaning |
|---|---|
| `hybrid` | BM25 + vector + keyword boost (the default scored path) |
| `cosine` | pure vector, when the request passed `hybrid: false` |
| `grep_verify` | literal grep verification pass |
| `session_neighbor` | pulled in as a session-graph neighbour |
| `injected` | auto-injection channel that scores by word overlap (meta-recall, trigger-aware, mental-model-auto, knowledge-page-auto). The similarity is word overlap from `_injection_similarity`, scaled into the cosine range — it is neither cosine nor hybrid |

`meta-recall-lessons` is also an injection channel but does **not** report
`injected`: since v1.17.119 it searches the nest index and the lex index and
fuses them with `hybrid_merge`, so its rows report `hybrid`, or `cosine` when
the request passed `hybrid: false`. It still keeps a lexical gate — the query
must share a word with the lesson — which is what stops it firing on
conversational queries.

An `injected` row is not a scored hit. When the same `fact_id` arrives from
both a scored channel and an injection channel, the scored row wins the dedup.

Cached / controller variants of the response also carry `cached`,
`cache_age_s`, `recall_controller` and `routing_decision`.

**v1.2.1 — keyword rerank**: When `hybrid=true` (default), the server
loads `keywords` from each candidate canonical row + tokenizes the
query, then passes both into `hybrid_merge`. The score becomes:

```
score = bm25_weight * bm25_normalized
      + vec_weight * cosine
      + keyword_boost * Jaccard(fact_keywords, query_keywords)
```

`keyword_boost` defaults to 0.15. The boost is bounded (Jaccard in [0,1]).
When neither fact has keywords, behavior is byte-identical to legacy
hybrid (the boost contributes 0).

**v1.15.31 (Ship K) — multi-language expansion**: `synonym_expander`
now supports CJK + mixed-script queries. 28-entry Chinese synonym dict
(健身↔锻炼, 八字↔四柱, RAG↔知识库, etc.) + CJK bi-gram fallback.
Self-substitution guard prevents trivial variants. Gated by
`ASTOR_EXPANSION=1` (default on); `ASTOR_LLM_EXPAND=1` for LLM fallback.

**v1.15.32 (Ship L) — MMR diversity rerank**: After `hybrid_merge`,
greedy MMR selection (Carbonell-Goldstein) evicts near-duplicate
phrasings from top-k. Token-Jaccard diversity, λ=0.7 default. Eval:
lifestyle mrr 0.556 → 0.646. Gated by `ASTOR_MMR=1` (default on).

**v1.15.34 (Ship O) — HyDE for short queries**: When `hyde=true` AND
query < 8 tokens, generate hypothetical answer via LLM, embed it,
merge hits into `vector_hits` at weight 0.5. Cached via `lru_cache(512)`.
Silent no-op without `OPENAI_API_KEY` / `OPENROUTER_API_KEY`.

For full design rationale + eval deltas, see
[`docs/recall-improvements.md`](recall-improvements.md).

**Errors**: `400 query required`, `400 invalid_wing`,
`400 wing_must_be_string`, `400 invalid_agent_context`.

---

### `POST /v1/inject/feedback`  *(v1.17.130)*

Report what the caller did with a lesson that `/v1/read` injected.

`/v1/read` prepends up to two lessons to its results. Before this route
nothing came back, so "did that injection help?" had no answer and the
same failure kept recurring. A caller that reports closes the loop; a
caller that does not changes nothing.

**Body**

| Field | Required | Default | Notes |
|---|---|---|---|
| `verdict` | yes | — | `used` \| `already_knew` \| `all_clear` \| `outdated` |
| `fact_ids` | yes | — | Non-empty list; capped at 50 per call |
| `query` | no | `""` | Truncated to 300 chars; stored for later analysis |
| `tier` | no | `public` | `public` \| `source` \| `private` |

**Response 200** — `{"ok": true, "recorded": 2, "verdict": "used"}`.
One audit row per fact id, `action='inject_feedback'`,
`target='memory_canonical/id=<fid>'`.

**`outdated` is recorded, never acted on.** A client that mis-reports
must not be able to silence a good lesson, so suppression stays a human
decision — the verdict is the signal, not the switch. Use
`GET /v1/inject/stats` to see which facts callers keep calling outdated.

**Errors**: `400 verdict must be one of ...`, `400 fact_ids must be a
non-empty list`, `400 tier must be public, source or private`.

---

### `GET /v1/inject/stats`  *(v1.17.130)*

Injection usefulness, from the feedback that came back.

```json
{
  "reported": 4,
  "counts": {"used": 2, "already_knew": 1, "all_clear": 0, "outdated": 1},
  "hit_rate": 0.5,
  "outdated_facts": ["memory_canonical/id=42"]
}
```

`hit_rate` is `used / (used + already_knew + outdated)`. A lesson the
caller already knew is not a hit; one that is outdated is a miss.
`all_clear` means the caller had nothing to report, so it is counted but
**excluded** from the rate.

A node whose clients never report has `reported: 0` and
`hit_rate: null` — the honest answer, not 0% and not 100%. Reads the
last 200 feedback rows.

---

### `POST /v1/forget`

Forget a fact by ID or by content match. Always writes a `forget` row
to `bus.audit_log` with the full `old_state` snapshot (for opt6
versioning / undo). Supports **dry-run** to preview what would happen.

**Body — one of two modes**

```jsonc
// Mode 1: explicit fact_id
{
  "user": "admin",
  "tier": "private",
  "fact_id": 123,
  "tombstone_only": true,   // false = hard-delete (also wipes embeddings)
  "dry_run": false,         // true = no mutation, just preview
  "reason": "user asked"    // optional, audit-logged
}

// Mode 2: content match (BM25 best-hit)
{
  "user": "admin",
  "tier": "private",
  "user_id": "alice",
  "query": "user mentioned she prefers tea",
  "forget_threshold": 5.0,   // BM25 min score to act on
  "tombstone_only": false,
  "dry_run": false
}
```

`repo_id` is accepted when `tier=repo`.

**Strategy**

1. If `fact_id` given: look up fact, tombstone via `bus`, remove from
   `lex` (soft or hard depending on `tombstone_only`).
2. If `query` given: BM25 search in `(tier, user_id)`; pick top-1; if
   score ≥ `forget_threshold` (default 5.0), forget it. Otherwise
   return empty hit + candidate list.
3. Always log to `bus.audit_log` with `old_state` JSON snapshot (opt6
   versioning).
4. `dry_run=true` returns the preview without mutating.

**Response 200**

```json
// Normal:
{"forgotten": [
  {"fact_id": 123, "score": 1.0, "content_preview": "...", "tombstone_only": true}
]}

// Dry run:
{
  "dry_run": true,
  "would_forget": [
    {"fact_id": 123, "score": 0.96, "content_preview": "...",
     "tombstone_only": false, "tier": "private", "user_id": "alice"}
  ],
  "note": "No mutation was performed."
}

// BM25 below threshold:
{
  "forgotten": [],
  "reason": "best BM25 score 2.14 below threshold 5.0",
  "candidates": [{"fact_id": 88, "score": 2.14}, {"fact_id": 91, "score": 1.8}]
}
```

**Errors**: `400 fact_id or query required`, `404 fact_id N not found`,
`403 cross_user_forbidden`, `403 permission_denied`,
`500 bus tombstone/delete failed`.

A non-admin caller can only forget facts they own; forgetting another
user's fact returns `403 cross_user_forbidden`.

**Tombstone vs hard-delete**:
- `tombstone_only: true` → row stays in `bus.memory_canonical` with
  `tombstoned=1`. Recalls skip it but you can `/v1/fact/<id>/restore`
  it. Embeddings preserved.
- `tombstone_only: false` (default) → row hard-deleted from `bus`,
  `nest`, `lex`. Cannot be restored. Use for GDPR / right-to-be-forgotten.

---

### `POST /v1/read/multi`

Cross-tier parallel recall. Runs the same query against multiple
`(tier, user_id)` scopes in parallel, re-ranks by combined score, and
returns a single merged list. The primary recall path for callers whose
identity spans both `public` (agent's shared knowledge) and
`private_<self>`.

**Body**

```jsonc
{
  "query": "user preferences",
  "top_k": 10,
  "hybrid": true,
  "scopes": [
    {"tier": "public", "user_id": null, "weight": 0.5},
    {"tier": "private", "user_id": "alice", "weight": 1.0}
    // omit `scopes` to use default (public 0.5 + private/<caller> 1.0)
  ],
  "level": "L0"  // optional: L0 | L1 | L2, same as /v1/read
}
```

`relevance` is also accepted (v1.17.x relevance override).

**Response 200**

```json
{
  "count": 7,
  "results": [
    {"fact_id": 359, "score": 0.92, "tier": "private", "user_id": "alice", "...": "..."},
    {"fact_id": 12,  "score": 0.71, "tier": "public",  "user_id": null,   "...": "..."}
  ],
  "scopes_searched": ["public/_", "private/alice"],
  "peer_dispatched": false,
  "peer_count": 0,
  "peer_results": [],
  "peer_per_peer": [],
  "peer_local_error": null
}
```

Z-score normalization is applied per scope before merging, so heavier
weights can pull up lower-ranked hits in their scope.

**Errors**: `400 query required`.

---

### `POST /v1/classify`

Server-side tier decision based on `user_meta` + LOCK rules.

**Body**: `text` (required), `hint_user`, `allow_public` (default `false`).

**Response 200**

```json
{
  "tier": "public",
  "source": "safe_default",
  "confidence": 0.6,
  "reasoning": "...",
  "user_id": "admin",
  "rule": {"...": "..."}
}
```

Decision priority:
1. If `hint_user` (or the caller's `user_id`) is a `trusted_agent` in
   `user_meta` → use `user_meta.default_tier` (confidence 0.95).
2. Otherwise evaluate against LOCK rules seeded into the public-tier bus DB; the
   highest-priority match wins (confidence 0.8). `rule_ship` is a meta-tier that
   maps to `public` storage.
3. Otherwise → `public` with `source='safe_default'`.

**Errors**: `400 text required`, `401 acl_unresolved`.

---

### `GET /v1/context`

Return the resolved identity for the caller. Companion to the MCP
`astor_context` tool.

**Response 200**

```json
{
  "actor": "admin",
  "role": "admin",
  "user_id": "admin",
  "default_tier": "public",
  "trusted_agent": true
}
```

`default_tier` and `trusted_agent` are admin-only fields. LOCK-rule prefetch
lives in the MCP `astor_lock_rules` tool; REST callers should use
`/v1/read/multi?tag=LOCK` instead — keeping the two paths separate avoids a
synchronous recall on every REST handshake.

**Errors**: `401 acl_unresolved`.

---

### `GET /v1/identity`

This server's own identity, for the dashboard and for sharing with other astor
nodes for PPS public search.

**Response 200**

```json
{
  "peer_id": "astor:<32-hex>",
  "public_key_fingerprint": "<first 16 chars of the public key>",
  "public_endpoint": "https://<your-host>/",
  "friend_code": "..."
}
```

The internal `_peer_id` dict returned by `init_identity()` contains the private
key and is **never** serialized wholesale — only `_peer_id['peer_id']` is
extracted.

---

## Facts (`/v1/fact/*`)

### `GET /v1/fact/<id>`  *(v1.17.30)*

Fetch one fact by id, at any content level. This is the drill-down that
makes progressive loading work: recall can show a short summary, and this
is how you get the original text back.

**Query parameters**

| Field | Required | Default | Notes |
|---|---|---|---|
| `tier` | no | search all | `public` \| `source` \| `private` |
| `user_id` | when `tier=private` | — | Whose private DB to look in |
| `level` | no | `L2` | `L0` (abstract) \| `L1` (abstract + digest) \| `L2` (full text) |

**Response 200**

```json
{
  "fact": {
    "fact_id": 359,
    "content": "full text",
    "abstract": "one sentence",
    "overview": "leading digest",
    "level_text": "what the requested level renders",
    "level": "L0",
    "session_id": "doc-2026-09-13",
    "neighbours": [{"fact_id": 11932, "abstract": "..."}],
    "kind": "system_event",
    "confidence": 0.9,
    "importance": 0.85,
    "tags": null,
    "namespace": "/tenant/admin/actor/discord:.../project/...",
    "tier": "public",
    "memory_class": "episodic",
    "entities": [{"value": "Hermes", "type": "person"}],
    "scope_type": "long_term"
  }
}
```

`neighbours` are the other facts of the same session — a retrieval result
carries its surroundings, not just the row that matched.

**Response 404** — `{"error": "not_found", "detail": "..."}`: the fact is not in
any readable scope. **403** when the tier is not readable.

---

### `POST /v1/fact/<id>/set_status`  *(v1.16.68 Ship B #1)*

Flip a fact between `active` / `inactive` / `archived` without deleting it.

**Body**: `status` (required, one of `active` \| `inactive` \| `archived`),
`reason` (optional, default `''`, audit-logged).

Use case: user says "I don't drink coffee anymore". Instead of deleting the old
"user likes coffee" fact, call this with `status='inactive'` so the old fact stays
in recall as `⚠[INACTIVE] [EVIDENCE] user likes coffee [/EVIDENCE]` — the LLM sees
both the old AND the current preference and can reason about the change.

**Response 200**

```json
{"fact_id": 359, "status": "inactive", "updated_tiers": ["public"], "ok": true}
```

**Errors**: `400 invalid_status`, `404 fact_not_found`, `500 set_status_failed`.

---

### `POST /v1/fact/<id>/distill`

Distill a private fact into a shareable "commons" fact by stripping tool results
and noise. **Admin only** — it spends the operator's LLM key.

**Body**: `keep_tool_results` (default `3`).

**Response 200**

```json
{
  "new_fact_id": 12345,
  "source_fact_id": 359,
  "cleaned_text": "...",
  "removed_segments": ["..."],
  "distill_report": {"...": "..."},
  "visibility": "public",
  "provenance_kind": "distilled"
}
```

**Errors**

| Status | `error` | Meaning |
|---|---|---|
| 403 | `distill requires admin` | caller is not admin |
| 403 | `can_only_distill_own_facts` | `distill_auto` on someone else's fact |
| 404 | `fact_not_found` | no such fact in scope |
| 409 | `already_distilled` | this fact was already distilled |
| 409 | `source_already_commons` | the source fact is already in the shared tier |
| 422 | `distill_empty` | nothing survived the cleaning pass |
| 422 | `distill_opt_check_failed` / `distill_opt_in_not_set` | the target user has not opted in |
| 500 | `write_failed` | promote failed |
| 503 | `astor_init_acl required` | ACL init failed |

---

### `POST /v1/fact/<id>/distill_auto`

Same handler and response shape as `/distill`, but the ACL gate is
**user-self** rather than admin: a user with `distill_opt_in=1` (see
[`POST /v1/admin/user/<user_id>/toggle_distill`](#post-v1adminuseruser_idtoggle_distill))
may distill **their own** facts into commons. Attempting another user's fact
returns `403 can_only_distill_own_facts`.

---

### `GET /v1/fact/<id>/provenance`  *(opt3-6)*

Get the full ancestry tree (parents → grandparents → ...) for a fact.

**Query params**

| Param | Default | Notes |
|---|---|---|
| `tier` | `public` | Which tier DB to read |
| `user_id` | — | Filter when `tier=private` |
| `max_depth` | 8 | Stop at this ancestor depth |

**Response 200**

```json
{
  "fact_id": 71,
  "nodes": [
    {"id": 71, "kind": "fact", "content_preview": "...", "depth": 0, "agent": "user"},
    {"id": 42, "kind": "event", "depth": 1, "agent": "forge.regex_v2"},
    {"id": 38, "kind": "event", "depth": 2, "agent": "discord.DM"}
  ],
  "edges": [
    {"from": 71, "to": 42, "kind": "extracted"},
    {"from": 42, "to": 38, "kind": "observed"}
  ],
  "max_depth_reached": 2
}
```

**Errors**: `404` when the fact does not exist in that tier.

---

### `GET /v1/fact/<id>/lineage`  *(opt3-6)*

Get the **descendant** tree (children, grandchildren, ...). Useful for
"what did this conversation produce?" queries.

Same params/response shape as `/provenance`, just the direction is
flipped.

---

### `GET /v1/fact/<id>/graph.dot`  *(opt3-6)*

Render the provenance graph as **Graphviz DOT** for visual inspection.
Pipe through `dot -Tpng` to get a PNG.

**Query params**

| Param | Default | Notes |
|---|---|---|
| `direction` | `both` | `up` (parents), `down` (children), `both` |
| `tier` | `public` | Which tier DB to read |
| `user_id` | — | When `tier=private` |
| `max_depth` | 6 | Traversal depth |

**Response 200** with `Content-Type: text/vnd.graphviz`:

```dot
digraph provenance {
  71 [label="fact 71: ..."];
  42 [label="event 42\nforge.regex_v2"];
  38 [label="event 38\ndiscord.DM"];
  71 -> 42 [label="extracted"];
  42 -> 38 [label="observed"];
}
```

**Errors**: `404` if `fact_id` doesn't exist in that tier.

---

### `POST /v1/fact/<id>/provenance`  *(opt3-6)*

Record a new provenance edge. **Admin only.** Useful when a tool / skill wants to
declare "I derived fact X from facts A and B".

**Body**

```json
{
  "parents": [42, 38],
  "kind": "extracted",      // free-form: extracted, derived, merged, observed, ...
  "agent": "forge.regex_v2",
  "depth": 1,                // optional override
  "tier": "public",
  "user_id": null
}
```

**Response 200**

```json
{"recorded": 1, "edges_added": 2, "audit_id": 89}
```

**Errors**: `403 cross_user_forbidden`.

---

### `GET /v1/fact/<id>/versions`  *(opt3-6)*

List all stored versions of a fact (snapshots taken at each write /
forget / restore event). Useful for "what did this fact used to say?"

**Query params**: `tier` (default `public`), `user_id`.

**Response 200**

```json
{
  "fact_id": 71,
  "tier": "public",
  "user_id": null,
  "version_count": 3,
  "versions": [
    {
      "version": 3, "ts": "2026-08-16T...", "actor": "restore_v1",
      "target_state": "current", "reason": "restore from v1",
      "old_state": null
    },
    {
      "version": 2, "ts": "2026-08-15T...", "actor": "rest_api",
      "target_state": "current", "reason": "edit",
      "old_state": {"columns": {"content": "old text"}, "tier": "public"}
    }
  ]
}
```

`old_state` is the full JSON snapshot of the row before this version
became current. **Errors**: `404`.

---

### `POST /v1/fact/<id>/restore`  *(opt3-6)*

Restore a fact to a previous version, or preview what restore would do.
`first_admin` only. Never destructive — it creates a new revision pointing back.

**Body**

```json
{
  "tier": "public",
  "user_id": null,
  "target_state": "preview"   // or "current" to commit
}
```

**Response 200** (preview)

```json
{
  "preview": true,
  "would_restore_from": {"version": 2, "content": "...", "ts": "..."},
  "current_state": {"content": "...", "ts": "..."},
  "diff": {"fields_changed": ["content", "confidence"]}
}
```

**Response 200** (commit)

```json
{
  "preview": false,
  "restored_to": {"version": 2, "content": "..."},
  "audit_id": 110,
  "new_version": 4
}
```

**Errors**: `403 restore requires admin`.

---

## Visibility + distill governance

### `POST /v1/visibility/check`

Would this text land in the shared tier, and if not, what blocks it. The feedback
loop for a caller that has its own LLM: an agent that wants to publish an
abstraction asks first — "does this read as private, and which signal fired?" —
then rewrites until it passes. Deterministic, and nothing about the stored facts
is revealed: the text belongs to the caller.

**Body**: `text` (required), `kind`, `user`, `user_id`.

**Response 200**

```json
{
  "visibility": "private",
  "reason": "pii:email",
  "signals": [{"signal": "pii", "detail": "email"}],
  "override_allowed": false,
  "kind": "lesson"
}
```

**Errors**: `400 text is required`.

---

### `POST /v1/visibility/abstract`

Propose a shareable abstraction of a private note. **Admin only** — it spends the
operator's LLM key. The proposal is judged by the same rules that guard the write
path before it is returned, so what comes back is either a text that would pass or
a refusal. The LLM proposes; the rules dispose.

**Body**: `text` (required). Header `X-Astor-Agent` identifies the calling agent.

**Response 200** — the `abstract_to_shareable()` result with `signals` stripped by
the handler and two caller fields added:

```json
{
  "shareable": true,
  "text": "...",
  "reason": "abstracted",
  "provider": "minimax/MiniMax-M3",
  "agent": "claude-code",
  "provider_preference": "minimax"
}
```

`shareable` is `false` (with an empty `text` and a `reason` explaining why) on
every refusal: no provider configured, provider call failed, proposal too short,
proposal not grounded in the note, or proposal still classified as private.
`signals` is only populated on the "still reads as private" refusal, and the
handler drops it from the response.

**Errors**: `400 text is required`, `403 abstract requires admin`,
`503 astor_init_acl required`.

---

### `POST /v1/admin/user/<user_id>/toggle_distill`  *(v1.16.30)*

Admin enables/disables `distill_opt_in` for a user. When a user has
`distill_opt_in=1`, they can call `/v1/fact/{id}/distill_auto` on their **own**
facts to extract method/flow patterns into commons.

**Body**: `allow_distill` (bool, required).

**Response 200**

```json
{"user_id": "alice", "distill_opt_in": 1}
```

**Errors**: `400 allow_distill_must_be_bool`, `403 admin_only`,
`404 user_not_found`, `500 toggle_failed`, `503 astor_init_acl required`.

---

## Episodes (`/v1/episode/*`)

Episodes store raw conversation text plus the fact ids derived from it.

### `POST /v1/episode`

**Body**

| Field | Required | Default |
|---|---|---|
| `raw_text` | yes | — |
| `text` | no | — |
| `tier` | no | `public` |
| `user_id` | no | — |
| `session_id` | no | — |
| `entities` | no | — |
| `derived_fact_ids` | no | — |

**Response 201**

```json
{"episode_id": 77, "tier": "public", "raw_text_len": 1234}
```

**Errors**: `400 raw_text required`.

---

### `GET /v1/episode/<id>`

**Query**: `tier` (default `public`), `user_id`.

**Response 200** — the episode row, verbatim from `read_episode()`:

```json
{
  "id": 12,
  "namespace": "public",
  "user_id": "",
  "tier": "public",
  "session_id": "",
  "raw_text": "...",
  "derived_fact_ids": [41, 42],
  "entities_json": [],
  "created_at": "2026-12-01T10:00:00"
}
```

`derived_fact_ids` and `entities_json` are parsed JSON arrays, not strings.

**Errors**: `404 episode not found`.

---

### `GET /v1/episode/list`

**Query**

| Param | Default |
|---|---|
| `tier` | `public` |
| `user_id` | — |
| `namespace` | — |
| `user_id_filter` | — |
| `session_id` | — |
| `limit` | 20 |
| `offset` | 0 |

**Response 200**

```json
{"count": 2, "episodes": [{"...": "..."}]}
```

---

### `GET /v1/episode/by_fact/<fact_id>`

**Query**: `tier` (default `public`), `user_id`.

**Response 200**

```json
{"count": 1, "fact_id": 359, "episodes": [{"...": "..."}]}
```

---

### `POST /v1/episode/link`

**Body**: `episode_id` (int, required), `fact_id` (int, required),
`tier` (default `public`), `user_id`.

**Response 200**

```json
{"ok": true, "episode_id": 77, "fact_id": 359}
```

**Errors**: `400 episode_id and fact_id required (int)`.

---

## Skills (`/v1/skill/*`)

### `GET /v1/skill`

**Query**: `tag`.

**Response 200**

```json
{"count": 3, "tag": null, "skills": [{"...": "..."}]}
```

---

### `GET /v1/skill/<name>`

**Response 200**

```json
{"name": "weekly-recap", "description": "...", "tags": ["..."], "version": "1.0"}
```

**Errors**: `404 skill not found`.

---

### `POST /v1/skill/<name>/invoke`

**Body**: `tier` (default `public`), `context`, `user_id`.

**Response 200** — the skill's own result dict. `Skill.invoke()` always adds
`ok` (default `true`), `skill` (the skill name) and `elapsed_ms`; a skill that
raises returns `{"ok": false, "skill": ..., "error": "<Type>: <msg>",
"elapsed_ms": ...}` instead. Built-in bodies:

| Skill | Keys |
|---|---|
| `coref_resolve` | `original`, `resolved`, `changed`, `resolutions[{pronoun, replaced_with, position, lang}]`, `antecedents_used`, `window` |
| `path_score` | `direct`, `path`, `boost`, `chain`, `depth_used` |
| `bitemporal_invalidate` | `ok`, `fact_id`, `valid_until`, `invalidated_by`, `reason` (or `ok: false, error`) |
| `episode_link` | `ok`, `episode_id`, `fact_id` (or `ok: false, error`) |

An unknown skill name returns `{"ok": false, "error": "skill not found: <name>"}`
(no `skill` / `elapsed_ms`) with status **400**. Any `ok: false` result is a 400,
so `ok` — not the HTTP status alone — is the success signal.

---

### `POST /v1/skill/chain`

**Body**: `skills` (non-empty list, required), `tier` (default `public`),
`context`, `stop_on_error` (default `false`), `user_id`.

**Response 200**

```json
{
  "count": 3,
  "ok_count": 2,
  "results": [{"skill": "a", "ok": true, "...": "..."}]
}
```

**Errors**: `400 body.skills must be a non-empty list`.

---

### `POST /v1/skill/recommend`

Recommend skills for a task, plus the facts and success patterns that support the
recommendation.

**Body**: `task` (required), `platform` (default `muse`), `chat_id` (default `''`),
`tier` (default `public`), `user_id`.

**Response 200**

```json
{
  "task": "...",
  "platform": "muse",
  "chat_id": "",
  "recommended_skills": ["..."],
  "relevant_facts_count": 4,
  "success_patterns": [],
  "user_preferences": [],
  "tier_hint": "public",
  "tip": "..."
}
```

**Errors**: `400 task required`.

---

## Bitemporal

Facts carry a validity window. Invalidating a fact sets `valid_until=NOW` and
`invalidated_by=<replacement>`; recall can then exclude it without deleting the
row.

### `POST /v1/bitemporal/invalidate`

**Body**: `fact_id` (int, required), `replaced_by_fact_id`, `tier`, `reason`.

**Response 200** —

```json
{"ok": true, "fact_id": 42, "valid_until": "2026-12-01T10:00:00", "invalidated_by": null, "reason": "superseded"}
```

Idempotent: invalidating an already-invalidated fact returns the same keys with
`reason: "already_invalid"` and the original `valid_until`. `ok: false` (with an
`error` string, e.g. `fact 42 not found or tombstoned`) comes back with status
**400**, not 200.

**Errors**: `400 fact_id required (int)`.

---

### `GET /v1/bitemporal/lifecycle/<fact_id>`

Return the full temporal lifecycle for one fact.

**Query**: `tier`, `user_id`.

**Response 200** —

```json
{
  "fact_id": 42,
  "content_preview": "first 120 chars of the fact",
  "kind": "lesson",
  "importance": 0.7,
  "created_at": "2026-11-01T10:00:00",
  "valid_from": "2026-11-01T10:00:00",
  "valid_until": null,
  "invalidated_by": null,
  "invalidated_at": null,
  "invalidated_reason": null,
  "tombstoned": false,
  "tombstoned_at": null,
  "lifetime_seconds": null,
  "is_active": true
}
```

`content_preview` is truncated to 120 characters. `lifetime_seconds` is
`valid_until` (or `tombstoned_at`) minus `valid_from` (or `created_at`) when both
ends parse as ISO timestamps, otherwise `null`. `is_active` is
`valid_until IS NULL AND NOT tombstoned`.

**Errors**: `404 fact not found`.

---

### `POST /v1/bitemporal/active`

Recall query that excludes invalidated facts.

**Body**: `query` (required), `tier`, `user_id`, `namespace`, `top_k`.

**Response 200**

```json
{"count": 3, "facts": [{"...": "..."}], "query": "..."}
```

**Errors**: `400 query required`.

---

### `POST /v1/bitemporal/cascade_forget`

Cascade forget: tombstone + remove graph edges + clean entity refs.

**Body**: `fact_id` (int, required), `tier`, `user_id`.

**Response 200** —

```json
{"ok": true, "fact_id": 42, "graph_edges": 3, "entities_cleaned": 2}
```

`graph_edges` is the number of `conversation_graph` rows deleted (0 when the
table is absent), `entities_cleaned` the number of other facts whose
`entities_json` was rewritten. A fact that is already tombstoned returns
`{"ok": true, "fact_id": 42, "note": "already tombstoned"}` instead — no count
keys. `ok: false` (e.g. `fact 42 not found`) comes back with status **400**.

**Errors**: `400 fact_id required (int)`, `403 cross_user_forbidden`.

---

## Chat chunks (`/v1/chat/*`)

### `POST /v1/chat/ingest`  *(v1.16.66 Ship P24 #1)*

Ingest a raw conversation chunk.

**Body**

| Field | Required | Default |
|---|---|---|
| `namespace` | yes | — e.g. `private:<user>` or `public:lobby` |
| `agent_id` | yes | — |
| `window_id` | yes | — UUID of the parent conversation window |
| `turns` | yes | — non-empty `list[{role, content}]` |
| `role` | no | `mixed` (`user`\|`assistant`\|`mixed`\|`system`) |
| `source` | no | `chat_session` |
| `prefix` | no | `''` — pre-computed LLM context prefix |

**Response 200**

```json
{"event_id": 991, "indexed": true, "status": "ok"}
```

When indexing fails the chunk is still stored:
`{"event_id", "indexed": false, "index_error": "...", "status": "..."}`.

**Errors**: `400 missing_required_fields`, `400 turns_must_be_nonempty_list`,
`403 cross_user_forbidden`, `500 chunk_insert_failed`, `503 bus_unavailable`.

---

### `POST /v1/chat/recall`

Context-aware chunk retrieval.

**Body**: `query` (required), `namespace` (required), `user_id`, `top_k`
(default 5), `max_age_days`, `include_turns` (default `true`).

**Response 200**

```json
{
  "results": [
    {"event_id": 991, "similarity": 0.87, "prefix": "...", "turn_count": 6,
     "ts": "...", "turns": [], "window_id": "..."}
  ],
  "count": 1,
  "namespace": "public:lobby",
  "fusion": {"...": "..."}
}
```

**Errors**: `400 missing_required_fields`, `400 bad_max_age_days`,
`500 recall_failed`, `503 embed_unavailable`.

---

### `POST /v1/chat/cluster/rebuild`  *(v1.16.68 Ship B #2)*

Rebuild the `cluster_summary` table from `chat_chunks`: reads
`chat_chunk_embeddings`, groups by time-gap, calls the LLM for a 2-sentence
summary per cluster with more than one member, and persists.

**Body**: `namespace` (required), `user_id`, `gap_minutes` (default 30),
`max_clusters` (default 100, safety cap).

**Response 200**

```json
{
  "namespace": "public:lobby",
  "gap_minutes": 30,
  "clusters_total": 12,
  "clusters_created": 12,
  "skipped": 0,
  "created": []
}
```

**Errors**: `400 namespace_required`, `500 build_clusters_failed`.

---

### `POST /v1/chat/cluster/recall`

Dense-search the cluster summaries.

**Body**: `namespace` (required), `query` (required), `user_id`, `top_k`
(default 5), `max_age_days`.

**Response 200**

```json
{"results": [{"...": "..."}], "count": 2, "namespace": "public:lobby"}
```

Each result carries `member_event_ids` so the caller can pull the original chunks
if a cluster looks promising (multi-hop navigation).

**Errors**: `400 namespace_and_query_required`, `500 cluster_search_failed`,
`503 embed_unavailable`.

---

## Structured recall surfaces

### `GET /v1/mental_model`  *(Ship P1.1, v1.15.36)*

Hindsight-style fixed-question answer sheet. Reads are **direct DB lookups** — no
LLM, no vector search. Tier + `user_id` filtered like `/v1/read`.

**Query**: `question` (the exact question), `tier` (default `public`), `user_id`.

**Response 200**

```json
{
  "found": true,
  "tier": "public",
  "mental_model": {"fact_id": 1, "question": "...", "answer": "...", "confidence": 0.9}
}
```

**Response 404** — `{"found": false, "question": "...", "tier": "public"}`.

**Errors**: `403 permission_denied`, `500 bus_init_failed`,
`500 mental_model_op_failed`, `500 mental_model_module_missing`.

---

### `GET /v1/mental_model/list`

**Query**: `tier` (default `public`), `user_id`.

**Response 200**

```json
{"tier": "public", "mental_models": [], "enabled": true}
```

Same error set as `/v1/mental_model`.

---

### `GET /v1/knowledge_page`  *(Ship P3.1, v1.15.39)*

**Query**: `slug` (required), `tier` (default `public`), `user_id`.

**Response 200**

```json
{
  "found": true,
  "page": {"slug": "x", "title": "...", "body": "...", "parent_fact_ids": []},
  "linked_facts": []
}
```

When the knowledge-page module is disabled: `{"enabled": false}`.
Not found: `{"found": false, "slug": "x", "tier": "public"}` (404).

**Errors**: `400 slug query param required`, `403 acl_denied`,
`500 knowledge_page_failed`, `500 knowledge_pages_module_missing`.

---

### `GET /v1/knowledge_page/list`

**Query**: `tier` (default `public`), `user_id`.
(v1.15.51 A2 fix: `source` tier bypasses the `user_id` filter.)

**Response 200**

```json
{"enabled": true, "tier": "public", "count": 4, "pages": []}
```

**Errors**: `403 acl_denied`, `500 list_kp_failed`,
`500 knowledge_pages_module_missing`.

---

### `POST /v1/knowledge_page/upsert`

**Body**: `slug` (required), `title` (required), `body`, `tier`
(default `public`), `user_id`, `parent_fact_ids`, `confidence`.

**Response 200**

```json
{"ok": true, "fact_id": 4321, "slug": "x", "parent_fact_ids": [1, 2]}
```

**Errors**: `400 slug and title required`, `403 acl_denied`,
`500 kp_upsert_failed`, `500 knowledge_pages_module_missing`.

---

### `GET /v1/graph_recall`  *(Ship P1.2, v1.15.37)*

Pure SQL entity recall via `json_each` on `memory_canonical.entities_json`.
Case-insensitive substring match on `entity.value`.

**Query**: `entity` (required), `tier` (default `public`), `user_id`,
`entity_types` (default `''`), `top_k` (default 20).

**Response 200**

```json
{"entity": "Hermes", "tier": "public", "count": 3, "edges": [], "facts": []}
```

**Errors**: `400 entity query param required`, `403 acl_denied`,
`500 graph_recall_failed`, `500 graph_recall_module_missing`.

---

### `GET /v1/graph_recall/entities`

List top entities by fact count (pure SQL `GROUP BY` on `json_extract`).

**Query**: `tier` (default `public`), `entity_type`, `limit` (default 50).

**Response 200**

```json
{"tier": "public", "entity_type": "person", "limit": 50, "entities": []}
```

**Errors**: `403 acl_denied`, `500 list_entities_failed`,
`500 graph_recall_module_missing`.

---

### `POST /v1/consult`

Explicit success/failure/lesson lookup. Bypasses the consult-default gate (always
fires meta-recall + lessons) and **skips the heavy vector recall path**.

Workflow: an agent hits a problem → calls `/v1/consult` with the obstacle →
astor returns top success_pattern + failure_pattern + lesson hits → the agent
reads what worked before, what failed before, what was learned.

**Body**: `query` (required), `user` (default `admin`), `tier` (default `public`),
`top_k` (default 2 — **per kind**).

**Response 200**

```json
{
  "query": "...",
  "tier": "public",
  "success": [],
  "failure": [],
  "lesson": [],
  "experience": [],
  "counts": {"success": 0, "failure": 0, "lesson": 0, "experience": 0}
}
```

**Errors**: `400 query required`, `500 consult_internal_error`.

---

### `POST /v1/precedent`

Look up prior art for an operation that just failed.

**Body**

| Field | Required | Default | Notes |
|---|---|---|---|
| `operation` | no | `''` | what the agent was trying to do |
| `error` | no | `''` | the failure text |
| `tool` | no | `''` | the tool that failed |
| `query` | no | — | use verbatim instead of the three fields above |
| `user_id` | no | — | whose private tier to read |
| `user` | no | — | caller |
| `limit` | no | 5 | max hits |
| `kinds` | no | — | list or comma-separated string |
| `min_similarity` | no | 0.87 | drop weaker matches |
| `peer_fanout` | no | node default | ask the peer network when local is empty |

**Response 200** — `find_precedent()` result:

```json
{
  "found": true,
  "count": 1,
  "results": [
    {"fact_id": 91, "kind": "success_pattern", "similarity": 0.886, "tier": "public", "content": "...", "policy_model": null}
  ],
  "query": "...",
  "kinds": ["failure_pattern", "success_pattern", "lesson", "postmortem", "procedure", "experience"],
  "peer": {"enabled": false, "results": [], "per_peer": [], "peer_count": 0, "reason": "node_switch_off"}
}
```

`found: false` is a real answer — nothing is known about this failure yet.
Early-return paths (empty query, no wanted kinds, no scored candidates) omit
`kinds` and `peer`; the embedding-failure path adds `"error": "embedding_failed"`.
A local hit row has `fact_id`, `kind`, `similarity` (rounded to 4 dp), `tier`,
`content`, `policy_model`. A row that came from the peer network instead has
`fact_id`, `kind`, `peer_relevance`, `tier: "peer_public"`, `content`,
`source: "peer:<id>"`, a locally re-scored `similarity` and `policy_model`.

**`policy_model`** (v1.17.117) is whatever the writer declared via
`/v1/write`, or `null` when it never declared one — the field never invents
provenance. A recipe recorded on one model does not transfer to another for
free, so a caller reusing prior art across models should check it.

**Errors**: `500 precedent_failed`.

---

### `POST /v1/experience`

Insert a new experience (OpenClaw self-improving pattern).

**Body**

| Field | Required | Default | Notes |
|---|---|---|---|
| `text` / `action_summary` | yes (one of) | — | what was tried |
| `outcome` | no | `neutral` | `success` \| `partial` \| `failure` \| `neutral` |
| `reflection` | no | `''` | why it succeeded / failed |
| `next_step_hint` | no | `''` | what to do next time |
| `trigger_keywords` | no | — | list, for retrieval matching |
| `trigger_fact_ids` | no | — | list of int |
| `context` | no | `''` | free text |
| `user` / `actor` | no | `admin` | caller |
| `tier` | no | `private_<actor>` | `public` \| `source` \| `private_<user>` |
| `source_session_id` | no | — | |
| `importance` | no | 0.7 (0.85 on pushback) | float |
| `kind` | no | — | fact kind |

**Response 200**

```json
{
  "experience_id": 55,
  "occurrence_count": 1,
  "deduped": false,
  "dedup_hash": "...",
  "promoted_to_hot": false,
  "kind": "experience",
  "importance": 0.7
}
```

On a duplicate, `deduped: true` and `occurrence_count` is incremented instead of
a new row.

**Errors**: `400 text required`, `500 experience_insert_failed`.

---

### `POST /v1/experience/match`

Match experiences against a query (hybrid keyword + embedding).

**Body**: `query` (required), `user` (default `admin`), `tier`, `top_k`
(default 5), `outcome` (optional filter).

**Response 200**

```json
{
  "query": "...",
  "tier": "private",
  "count": 2,
  "matches": [
    {"experience_id": 55, "action_summary": "...", "outcome": "failure",
     "reflection": "...", "next_step_hint": "...", "occurrence_count": 2,
     "importance": 0.85, "score": 0.77}
  ]
}
```

**Errors**: `400 query required`, `500 experience_match_failed`.

---

## Peer network (`/v1/peer/*`)

PPS (Peer Public Search) is a separate, opt-in protocol layered on top of the
standard `/v1/read` + `/v1/write` API. See
[`docs/peer-network.md`](peer-network.md) for the full threat model + design
rationale.

All PPS endpoints run under admin identity (server actor `admin:admin`).
A per-peer rate limit (1000 req / 24h default) is enforced on
`/v1/peer/public_search`; admin endpoints are not rate-limited.

### Identity + discovery

| Method | Path | Description |
|---|---|---|
| GET | `/v1/peer/identity` | This node's public identity: `peer_id`, `public_key`, `x25519_public_key`, `first_run_ts`, `friend_code`. Public on purpose. Never returns the private key, the local path, the tier layout, or any fact. `503 identity_unavailable` |
| GET | `/v1/peer/lookup?url=` | Look up a **remote** node's public identity by URL. The lookup runs on the operator's machine (the browser cannot hit a remote origin due to CORS, and the operator's credentials must not travel to a host they do not control). Returns `{peer_id, public_key, endpoint}`. Nothing is stored. `400 url_required`, `502 lookup_failed` |
| GET | `/v1/identity` | Alias surface for the dashboard — see [Identity](#get-v1identity) |

### Peer table

| Method | Path | Body / query | Response | Errors |
|---|---|---|---|---|
| GET | `/v1/peer/list` | query `kind` (`friend`\|`blacklist`\|`whitelist`\|`pending`), `min_trust` | `{peers: [{peer_id, alias, kind, trust, endpoint, has_pubkey, allow_search, added_at, updated_at, metadata_keys}], count}` | — |
| POST | `/v1/peer/add` | `{peer_id (req), alias?, trust?=60, pubkey?, endpoint?, kind?='friend'}` | `{ok, peer_id, kind, trust}` | `400 invalid_peer_id`, `400 trust_out_of_range`, `400 add_failed` |
| POST | `/v1/peer/<peer_id>/trust` | `{trust: 0-100}` | `{ok, peer_id, trust, kind}` | `400 invalid_trust`, `400 trust_out_of_range`, `404 unknown_peer` |
| POST | `/v1/peer/<peer_id>/allow-search` | `{allow: bool = true}` | `{ok, peer_id, allow_search}` | `404 unknown_peer` |
| POST | `/v1/peer/<peer_id>/outbound-search` | `{enabled: bool = true}` | `{ok, peer_id, outbound_search}` | `404 unknown_peer` |
| POST | `/v1/peer/<peer_id>/endpoints` | `{endpoints: [...]}` | `{ok, peer_id, endpoints}` | `400 endpoints_required`, `404 unknown_peer` |
| POST | `/v1/peer/<peer_id>/blacklist` | `{reason?}` | `{ok, peer_id, kind, reason}` | — |
| POST | `/v1/peer/<peer_id>/unblacklist` | — | `{ok, peer_id, kind}` (restores friend, trust=30) | — |
| DELETE | `/v1/peer/<peer_id>` | — | `{ok, peer_id}` | — |
| POST | `/v1/peer/<peer_id>/test` | `{mode}` | diagnostics: address → connection → signature → authorization, reporting where it stopped | `400 bad_mode`, `403 admin_only`, `500 test_failed` |

`allow_search` is **inbound** ("that peer may search me"); `outbound_search` is
the mirror ("I may search that peer"). The two are independent.

The address used by `/test` comes from the peer row, never from the request —
there is no "connect to this URL" input.

### Friend requests (v1.16.83)

| Method | Path | Body / query | Response | Errors |
|---|---|---|---|---|
| POST | `/v1/peer/friend-request` | `{peer_id (req), endpoint (req), alias?, note?, trust?=60}` | `{ok, peer_id, sent, status}` | `400 invalid_peer_id`, `400 missing_endpoint`, `400 add_failed`, `502 delivery_failed` |
| GET | `/v1/peer/friend-requests` | query `status` = `pending` (default) \| `all` | `{requests: [...]}` | — |
| POST | `/v1/peer/friend-requests/<request_id>/resolve` | `{accept: bool = false, trust: 60, alias?}` | `{ok, request_id, status, peer_id, friend}` | `400` |

`endpoint` is required on send: without it there is nowhere to deliver the
request, and a peer row with no endpoint is a local claim the other node can never
see. Accepting creates the `peer_relationships` row bound to the public key the
request was verified against.

### Rekey

| Method | Path | Response | Errors |
|---|---|---|---|
| GET | `/v1/peer/rekey/pending` | `{count, results}` | — |
| POST | `/v1/peer/rekey/<rid>/accept` | rekey result | `400`, `404 rekey_not_found` |
| POST | `/v1/peer/rekey/<rid>/reject` | rekey result (body `reason`, default `''`) | `400`, `404 rekey_not_found_or_not_pending` |

### Search + recall

| Method | Path | Query / body | Response | Errors |
|---|---|---|---|---|
| GET | `/v1/peer/public_search` | query `req` (base64 signed request) | signed PPS search results from the public tier (max 20) | `400 missing_req`, `400 bad_req_encoding` |
| GET | `/v1/peer/search` | query `q` (req), `topic`, `limit` (1..20, default 10) | `{results, count, targets, per_peer}` — server-as-client search across local `trust>=50` friends | `400 q_required`, `503 no_local_identity` |
| GET | `/v1/peer/recall` | query `q` (req), `topic`, `topic_min_weight` (0.5), `tier`, `user`, `user_id`, `limit` (5) | `{mode, local_count, peer_count, results, peer_results, per_peer, local_error, hint?}` — local recall first, fan out when empty | `400 q_required` |
| POST | `/v1/peer/adopt` | `{source_peer_id (req), tier? ('source'\|'public'), facts: [{fact_id?, content (req), kind?, tags?, importance?}]}` | `{ok, tier, source_peer_id, adopted_at, written, count, skipped, peer_trust_after_adopt}` | `400 source_peer_id_required`, `400 facts_required`, `400 invalid_tier` |
| POST | `/v1/peer/recv` | `{msg_type (req), msg (req)}` | `{received, msg_type, action, ...}` — signed inbound peer message | `400 missing msg_type or msg`, `400 invalid sender_peer_id`, `400 unknown msg_type`, `500 recv_failed` |

Adoption runs the canonical event → candidate → promote pipeline so embeddings
are computed automatically. Each adopted fact is tagged with
`metadata.adopted_via='peer:search'` + the original `fact_id` + `source_peer_id`
for traceability.

`/v1/peer/public_search` requires an ed25519 signature in the request body — see
`docs/peer-network.md` for the wire format.

### Fanout + open search switches

| Method | Path | Body / query | Response | Errors |
|---|---|---|---|---|
| GET | `/v1/peer/fanout` | — | fanout status (enabled + whether it actually fired, and why not) | — |
| POST | `/v1/peer/fanout` | `{enabled: bool}` | `{ok, ...}` | `400 enabled_required` |
| GET | `/v1/peer/open-search` | — | `{open, open_to, note}` | — |
| POST | `/v1/peer/open-search` | `{allow: bool = true, peer_id: "astor:<hex>" \| "*", note?}` | `{ok, allow, peer_id, open_to}` | — |

`peer_id: "*"` opens the public tier to every signature-verified peer; naming a
single peer invites just that node. Nothing is written to the peer table —
querying does not make someone a friend.

Fanout costs nothing on a local hit; on a miss it may spend up to 10s asking
peers (3s per peer). A switch that is ON but never triggers is indistinguishable
from one that is OFF, which is why the GET reports whether it fired.

### Rate limit, health, quarantine, audit

| Method | Path | Body / query | Response | Errors |
|---|---|---|---|---|
| GET | `/v1/peer/rate-limit` | query `peer_id`, `all` | `{summary, peers}` | `400 peer_id_required` |
| POST | `/v1/peer/rate-limit/reset` | `{peer_id}` | `{ok, peer_id, cleared_count}` | `400 peer_id_required` |
| POST | `/v1/peer/rate-limit/rebuild` | — | `{ok, rebuilt_count}` — re-derive buckets from the last-24h audit log | — |
| GET | `/v1/peer/health` | query `peer_id`, `all` | `{count, peers, by_health}` | `400 peer_id_required` |
| GET | `/v1/peer/audit` | query `peer_id`, `action`, `since`, `until`, `limit` (50) | `{peer_id, count, results}` | `400 peer_id_required` |
| POST | `/v1/peer/quarantine` | `{peer_id, reason}` | `{ok, peer_id, kind, trust, quarantine_reason, hint}` | `400 peer_id_required`, `404 peer_not_found` |
| POST | `/v1/peer/unquarantine` | `{peer_id, restore_trust: true}` | `{ok, peer_id, kind, trust, restored}` | `400 peer_id_required`, `404 peer_not_found` |
| GET | `/v1/peer/quarantine/list` | — | `{count, peers}` | — |

---

## Bindings + API keys (`/v1/binding/*`)

### `POST /v1/binding/platform`

Register a chat platform.

**Body**: `platform_id` (required), `platform_kind`, `account_id`,
`account_token`, `base_url`.

**Response 201** — `{"ok": true, "platform_id": "...", "platform_kind": "..."}`.
Failure: `{"ok": true, "error": "..."}` (500).

**Errors**: `400 platform_id required`.

---

### `POST /v1/binding/user`

Register or update a user in `user_meta`.

**Body**: `user_id` (required), `role`, `subscription_plan`, `display_name`,
`real_name`, `short_alias`, `timezone`, `tz_offset_hours`, `default_tier`,
`trusted_agent`.

**Response 201** — `{"ok": true, "user_id": "...", "role": "...", "plan": "..."}`.

**Errors**: `400 user_id required`, `403 privilege_not_assignable` (a non-admin
cannot assign the admin role), `500`.

---

### `POST /v1/binding/bind`

Bind a `(platform_id, chat_id)` pair to a `user_id`.

**Body**: `platform_id` (required), `chat_id` (required), `user_id` (required),
`scope`, `role_inherit`.

**Response 201**

```json
{"ok": true, "binding_id": 12, "platform_id": "discord", "chat_id": "...",
 "user_id": "alice", "role_inherit": true}
```

**Errors**: `400 platform_id, chat_id, user_id required`.

---

### `GET /v1/binding/lookup`

Resolve a chat to a user.

**Query**: `platform_id` (or `platform`), `chat_id` — both required.

**Response 200**

```json
{
  "found": true,
  "platform_id": "discord",
  "chat_id": "...",
  "user_id": "alice",
  "short_alias": "...",
  "role": "user",
  "subscription_plan": "free",
  "default_tier": "public",
  "storage_tier": "private",
  "trusted_agent": false,
  "timezone": "America/Regina",
  "scope": "dm"
}
```

**Response 404** — `{"found": false, "platform_id", "chat_id", "note"}`.

**Errors**: `400 platform_id and chat_id required` (returns `{error, usage, note}`),
`500`.

---

### `POST /v1/binding/api-key`

Issue an API key for one user. **The plaintext is returned once only.**

**Body**: `user_id` (required), `label`, `platform`, `chat_id`, `scope`,
`expires_at`, `user`.

**Response 201** — the issued key object, including the plaintext secret.

**Errors**: `400 user_id required`, `400 invalid_request`.

---

### `GET /v1/binding/api-key/list`

**Query**: `user_id`, `include_revoked`.

**Response 200** — `{"keys": [...]}`. Never returns a secret — only `key_id` and
fingerprint.

---

### `POST /v1/binding/api-key/revoke`

**Body**: `key_id` (required), `user`.

**Response 200** — `{"ok": true, "key_id": "..."}`.

**Errors**: `400 key_id required`, `404 unknown or already revoked key_id`.

---

### `GET /v1/binding/list`

Operator view of all active bindings.

**Response 200**

```json
{
  "count": 14,
  "bindings": [{"...": "..."}],
  "self_user_id": "admin",
  "self_distill_opt_in": 1
}
```

**Errors**: `500`.

---

## Grants (cross-user private access)

A `user` role can authorize another principal to read / write their private tier.

### `POST /v1/grant`

**Body**

```json
{
  "grantor": "<user_id>",
  "grantee": "admin:<id>" | "user:<id>",
  "scope": "read",
  "expires_at": null,
  "reason": "free text"
}
```

`scope` is `read` \| `write` \| `admin`. `grantor` defaults to the caller when the
caller has the `user` role — a user can only authorize access to **their own**
private data.

**Response 200**

```json
{"grant_id": 5, "grantor": "alice", "grantee": "admin:admin", "scope": "read", "expires_at": null}
```

**Errors**: `400 missing grantor/grantee`, `400 invalid_grant`, `403 forbidden`.

---

### `POST /v1/grant/revoke`

**Body**: `grant_id` (required). The caller must own the grant (be the grantor).

**Response 200** — `{"ok": true, "grant_id": 5}`.

**Errors**: `400 missing grant_id`, `403 forbidden`, `404 grant_not_found`.

---

### `GET /v1/grant/list`

List grants scoped to the caller's role: admin sees all, a user sees their
outgoing grants.

**Query**: `include_revoked` (default `'false'`).

**Response 200** — `{"grants": [...], "count": 2}`.

---

## Auto-link (v1.2.3 — 2026-08-16)

Zettelkasten-style provenance-edge insertion (A-MEM pattern). After every
successful `POST /v1/write` (and the source-mirror path), the server
runs an auto-link pass on the new fact: it computes the embedding,
scans up to 200 existing facts of the same `kind` in the same tier,
and adds bidirectional provenance edges to any with cosine > 0.85.

**Audit-safe**: never rewrites existing facts — only adds edges to the
provenance graph.

### How it works (per write)

1. New fact N is promoted. Embedding already computed by `nest.store`.
2. Server scans `nest.search(embedding, limit=200)` for existing facts.
3. Filter: same `kind` + cosine > 0.85 + exclude self.
4. For each match M_i, append the edge in BOTH directions:
   - `M_i.parent_fact_ids` += `[N]`
   - `N.parent_fact_ids` += `[M_i]`
   - Both rows get `provenance_kind='auto_link'` + `provenance_agent='nest.auto_link'`.
5. Single audit row written per run (event=‘auto_link’) with `linked_to` list.

**Default threshold**: 0.85. **Max links per fact**: 5. **Failure mode**:
auto-link exceptions are caught and logged to stderr; the write
succeeds regardless.

### Querying auto-link edges

Use the existing provenance endpoints — they now surface auto-link edges:

```bash
# Get all ancestors (incl. auto-link) of fact 359
curl -X POST http://127.0.0.1:7803/v1/fact/359/provenance -H "Content-Type: application/json" -d '{"tier": "public"}' | jq

# Get all descendants (incl. auto-link) of fact 359
curl -X POST http://127.0.0.1:7803/v1/fact/359/lineage -H "Content-Type: application/json" -d '{"tier": "public"}' | jq
```

The rendered `provenance_kind` field tells you whether an edge is
`auto_link` (cosine match) vs `extracted` (rule-driven) vs `merged`
(reflection).

### Backfill existing facts

For one-shot population of edges between existing facts:

```bash
am auto-link backfill --tier public --limit 500 --cosine-threshold 0.85
```

This processes the most recent 500 non-tombstoned facts in the public
tier and runs auto-link for each. Idempotent — re-running finds 0
new edges because existing parent_fact_ids already contain the
discoveries.

### CLI flags

```bash
am auto-link backfill [--tier=public] [--user-id=...] [--limit=N]
                     [--cosine-threshold=0.85] [--max-links-per-fact=5]
```

### Performance

- **Per-write**: +1 nest.search (200 candidates) + up to 5 UPDATE
  pairs. Adds ~50-200ms to a write.
- **Backfill**: O(N) per fact in the limit. cron it weekly:
  `am auto-link backfill --tier=public --limit=500` on weekly-Sun 04:00 UTC.

### When to disable

If you want zero auto-link overhead per write, set the threshold
high (> 0.95) or pass `--max-links-per-fact=0` in the backfill
(one-time disable). The write-path auto-link is unconditional in v1.2.3.

---

## Cascade write queue  *(v1.2.0 — 2026-08-16)*

Durable queue for failed embed writes. When `nest.store()` fails inside
`promote_candidate` (e.g. embedding model OOM, fastembed import error,
LanceDB unavailable), the fact + content + tier + user_id are queued
here for replay. Without this, the fact lived forever with no
embedding and recall returned empty for it. Pattern from EverOS
`md_change_state` (simplified for astor's SQLite-only stack).

### `POST /v1/cascade/replay`  *(v1.2.0)*

Drain pending cascade rows. **First_admin only** — this is a
destructive operation (can write to many nest DBs at once).

**Body**

```json
{
  "limit": 100,            // max rows to process (default 100)
  "max_attempts": 5        // per-row max retry count (default 5)
}
```

**Response 200**

```json
{
  "processed": 5,
  "succeeded": 4,
  "failed": 1,
  "still_pending": 0,
  "results": [
    {"ok": true,  "row_id": 17, "fact_id": 359, "operation": "embed_insert",
     "status": "succeeded", "attempt_count": 1},
    {"ok": false, "row_id": 18, "fact_id": 360, "operation": "embed_insert",
     "status": "failed", "attempt_count": 5, "error": "embed model still down"}
  ]
}
```

**Row state machine**: `pending → succeeded` (embed succeeded on retry)
or `pending → failed` (still failing after `max_attempts` retries; row
kept for post-mortem, cleared by `am cascade purge`). Pending rows
that fail but haven't hit max_attempts stay as `pending` for the next
replay pass.

**Errors**: `403 cascade_replay requires admin`.

### `GET /v1/cascade/stats`  *(v1.2.0)*

Aggregate stats: counts by status + last_attempt_at.

**Response 200**

```json
{
  "pending": 3,
  "succeeded": 42,
  "failed": 1,
  "last_attempt_at": "2026-08-16T10:15:42.123Z"
}
```

### CLI equivalents

```bash
# Same as POST /v1/cascade/replay
am cascade replay [--limit=N] [--max-attempts=N]

# Same as GET /v1/cascade/stats
am cascade stats

# Delete old rows (default: succeeded older than 7 days)
am cascade purge [--status=succeeded|failed|pending] [--older-than-days=N]
```

### When to replay

- After server restart (any pending rows from previous crashes)
- After fixing the underlying cause (e.g. embedding model OOM resolved)
- Via cron: `am cascade replay --limit=50` daily 03:30 MDT drains any
  backlog that built up overnight (set up separately — not auto-run
  in v1.2.0)

### Failure modes that route to the queue

| Failure | Routes? | Reason |
|---|---|---|
| Embedding model not loaded (lazy load failed first time) | ✓ | Transient — retry on next replay |
| OOM during batched embed | ✓ | Transient — retry when memory freed |
| SQLite disk full / I/O error | ✓ | Transient — retry once disk freed |
| fastembed / numpy version mismatch | ✓ (with care) | May or may not succeed; `max_attempts` prevents loop |
| ACL permission denied | ✗ | Caller sees 403 — wrong layer |
| Schema corruption | ✗ | Loud failure + audit row, manual fix |
| Schema version mismatch | ✗ | Loud failure — server must migrate |

---

## Lifecycle: dedup + merge

### `POST /v1/merge/find`  *(opt3-6)*

Find candidate duplicate fact groups using cosine similarity + optional
LLM judge. `first_admin` only (matrix decision — merge is a destructive
operation).

**Body**

| Field | Required | Default | Notes |
|---|---|---|---|
| `tier` | no | `public` | Scope of the search |
| `user_id` | when private | — | Filter to one user |
| `user` | no | `admin` | Caller |
| `threshold` | no | 0.92 | Cosine similarity threshold |
| `top_k` | no | 50 | Max candidates to consider |
| `use_llm` | no | `true` | LLM judge to confirm duplicates (vs near-miss paraphrases) |
| `max_groups` | no | 100 | Max groups to return |

**Response 200**

```json
{
  "tier": "public",
  "user_id": null,
  "candidate_count": 50,
  "group_count": 3,
  "groups": [
    {
      "group_id": 0,
      "size": 3,
      "method": "cosine+llm",
      "suggested_winner": 359,
      "losers": [360, 361],
      "llm_verdicts": [{"pair": [359, 360], "verdict": "duplicate", "confidence": 0.94}]
    }
  ],
  "threshold": 0.92,
  "top_k": 50,
  "use_llm": true
}
```

The `groups` are slim — embedding vectors stripped. Use the returned
`group_id` + `losers` to construct a merge list for `/v1/merge/apply`.

**Errors**: `403 merge requires admin`.

---

### `POST /v1/merge/apply`  *(opt3-6)*

Apply a reviewed merge list. `first_admin` only. Each entry picks a
winner and lists losers to fold into it. Writes a `merge_apply` row to
`bus.audit_log` per group.

**Body**

```jsonc
{
  "merges": [
    {
      "winner": 359,
      "losers": [360, 361],
      "method": "cosine+llm"   // for audit
    }
  ],
  "actor": "merge_v2_operator"
}
```

**Response 200**

```json
{
  "applied": 1,
  "merged_groups": [{"winner": 359, "losers": [360, 361], "audit_id": 102}],
  "audit": "merge_apply rows written to bus.audit_log"
}
```

**Errors**: `400 merges list required`, `403 merge requires admin`.

---

### `POST /v1/backfill_memory_class`  *(v1.15.49 S23)*

One-shot backfill of `memory_class` for existing rows. Iterates per-tier DBs and
calls `AstorBus.backfill_memory_class(dry_run)`. Admin only (it writes to bus).
Idempotent: re-running with `dry_run=true` after a backfill returns zero
candidates.

**Body**: `tier` (`public` \| `source` \| `private` \| `all`, default `all`),
`dry_run` (default `true`), `user_id` (only when `tier='private'`).

**Response 200**

```json
{"total_to_update": 812, "dry_run": true, "tiers": {"public": {"...": "..."}}}
```

**Errors**: `400 user_id required` (when `tier=private`).

---

## Reflection + failure loop

### `POST /v1/reflection/run`  *(v1.2.2)*

Run the reflection pipeline. **First_admin only** — destructive
(can rewrite many rows at once).

**Body** (all optional): `tier` (default `public`), `user_id`,
`min_size` (default 2), `max_clusters` (default 50), `kinds` (default `null` =
all kinds).

**Response 200**

```json
{
  "clusters_found": 3,
  "clusters_merged": 2,
  "facts_deprecated": 5,
  "merge_log": [
    {"winner_id": 88, "merged_from": [84, 86], "preview": "first 200 chars of the merged content", "deprecated_count": 2}
  ]
}
```

`merge_log` is one entry per merged cluster; `preview` is the merged content
truncated to 200 characters. Nothing to merge ⇒ all counters `0` and an empty
`merge_log`.

**Pipeline** (Select → Merge → Deprecate):
1. **Select** — group facts by (kind, scope_type); cluster facts sharing
   ≥3 distinctive tokens (length ratio ≤ 2x as sanity check).
2. **Merge** — for each cluster, pick the winner (highest importance,
   then most recent, then highest confidence, then lowest id); compose
   merged content by joining distinct member content with `\n---\n`.
3. **Deprecate** — tombstone all losers (`tombstoned=1`); write audit row
   per deprecation with full `old_state` JSON.

**Errors**: `403 reflection_run requires admin`.

**Idempotency**: second run returns 0 clusters (losers are tombstoned
and filtered out by the SQL query). Safe to invoke weekly via cron.

**When to use**

- **Weekly cron**: `am reflection run --tier=public --max-clusters=200` on
  a weekly schedule (evergreen; keeps public tier tidy).
- **Post-migration**: after importing legacy data, run once per tier to
  collapse near-duplicates.
- **Per-tier blast control**: run public, source, admin separately.

**Retrieval impact**

Losers are NOT deleted; they remain queryable via
`/v1/fact/<id>/provenance` for audit purposes but drop out of standard
recall (`/v1/read` filters `tombstoned=0`). You can restore a loser
later via `/v1/fact/<id>/restore` if needed.

---

### `POST /v1/failure_loop/run`  *(v1.16.23)*

Closed-loop failure retrospective, 3 steps in one call:

1. **SCAN** — find recent failure/lesson facts (`kind` in
   `failure_pattern`/`lesson`, or outcome tags), up to N days old.
2. **EXTRACT** — for each failure, rank skills via `controller_select_scored`
   on the failure content; the top skill names become the recommendation.
   Recurring failures (≥2 hits on the same topic) are promoted to a
   `success_pattern`-style fact for future recall.
3. **SNAPSHOT** — write a pre-loop DB snapshot row (kind counts + fact count)
   to `audit_log`, so a bad reflection merge can be rolled back.

**Body**: `tier` (default `public`), `user_id`, `days` (default 7),
`max_items` (default 20).

**Response 200**

```json
{
  "scanned": 12,
  "recurring": 3,
  "promoted_lessons": ["..."],
  "skills_recommended": ["..."],
  "snapshot_id": 44,
  "snapshot": {"...": "..."}
}
```

**Errors**: `403 failure_loop requires admin`, `500 scan failed`.

---

## Stats, health + audit

### `GET /v1/health`

Health check + DB status. **Always 200** when server is up.

Three stores, three probes: the bus (the facts), the nest (their
embeddings) and the lexical index (their inverted index for BM25).
The lexical one is `ok`, `missing` or `error`. If it goes missing,
sqlite opens an empty database in its place, BM25 returns nothing, and
the hybrid path silently becomes vector-only -- the server still
serves, so the status stays `ok` and `degraded` names the store that
is not. A restart would not bring an index back, so failing the status
would only invite a restart loop.

**Unauthenticated callers get only `{"status", "version"}`** — see
[Authentication and global gates](#authentication-and-global-gates).

**Response 200** (authenticated)

```json
{
  "status": "ok",
  "version": "1.17.115",
  "astor_dir": "$ASTOR_DIR (e.g. /home/you/.astor)",
  "dbs": {
    "bus": "ok",
    "nest": "ok",
    "lex": "ok"
  },
  "v116x_tier_routing": {"...": "..."},
  "pii_gate": {"...": "..."}
}
```

With the lexical index missing:

```json
{
  "status": "ok",
  "dbs": {"bus": "ok", "nest": "ok", "lex": "missing"},
  "degraded": ["lex"]
}
```

---

### `GET /v1/health/diagnose`

Detailed breakdown of health counters (embedding failures + warnings). Returns
the same data as `scripts/astor_health_diagnose.py --summary`, but as JSON for
the dashboard.

v1.14.43 (Ship C, ADR-0005) added:
- `proxy_hijack_check` — detects `HTTPS_PROXY` / `HTTP_PROXY` set to non-loopback
  values (MemU doctor pattern).
- `db_corruption_check` — `PRAGMA integrity_check` + `PRAGMA foreign_key_check`
  on the user's bus DB.
- `embedding_version_check` — verifies the expected embedding model loads and
  reports its dim + name.

**Query**: `user` (default `admin`), `astor_dir`.

**Response 200**

```json
{
  "generated_at": "...",
  "user": "admin",
  "embedding_failed": 0,
  "embedding_active": 0,
  "warnings": [],
  "audit_total_by_severity": {},
  "proxy_hijack_check": {},
  "db_corruption_check": {},
  "embedding_version_check": {},
  "tier_fk_sweep": {},
  "ship_c_warn": []
}
```

**Errors**: `404 user_db_not_found`, `500 diagnosis_failed`.

---

### `GET /v1/dashboard`

Aggregated dashboard payload built by `dashboard_data.build_dashboard_payload`:
hero (totals + last_event delta + trend_status), eval_trend (hit_rate / mrr / p95
/ variants / delta), per_user (top 16), growth_30d, top_keywords +
recent_facts, importance_histogram + health. Cached 5 minutes in-process to
avoid re-aggregating 16 user DBs per poll.

**Query**: `astor_dir` (testing override).

**Response 200** — the payload, plus a `_cache` block describing the cache state.

**Errors**: `500 dashboard_build_failed` (returns `{error, detail, astor_dir}`).

---

### `GET /v1/viewer/stats`  *(MemoraX Viewer)*

**Content-free** stats — counts only, NO fact content. Per MemoraX
architecture rule, the Viewer is a local projection, not memory
authority. Use for dashboards / health monitoring / writeback-status
without leaking PII.

**Response 200**

```json
{
  "version": "1.17.115",
  "astor_dir": "$ASTOR_DIR (e.g. /home/you/.astor)",
  "generated_at": "2026-08-16T...Z",
  "counts": {
    "facts_total": 6808,
    "facts_by_tier": {"public": 618, "source": 3080, "private": 3104, "repo": 6},
    "facts_by_scope": {"long_term": 6243, "short_term": 4, "profile": 5},
    "events_total": 3096,
    "embeddings_total": 6804,
    "candidates_total": 1260,
    "forge_audit_total": 6956,
    "dedup_hits_total": 64
  },
  "dbs": {
    "private/admin/bus": {"path": "...", "size_bytes": 11259904},
    "private/admin/nest": {"path": "...", "size_bytes": 12931072}
  },
  "last_activity_ts": "2026-08-16T...",
  "schema_versions": {}
}
```

Scans all 9+ DBs (3 stores × 4 tiers) including N users and N repos.

---

### `GET /v1/lex/stats`

Per-tier BM25 (lex) index stats — document count, term count, tombstone
count.

**Response 200**

```json
{
  "private/admin": {"documents": 3104, "terms": 9197, "tombstoned": 0},
  "private/alice": {"documents": 8, "terms": 240, "tombstoned": 0},
  "public/_": {"documents": 5, "terms": 21, "tombstoned": 0},
  "source/_": {"documents": 12, "terms": 145, "tombstoned": 0},
  "version": 1
}
```

---

### `GET /v1/snapshot/stats`  *(opt3-6)*

Daily snapshot statistics — the events captured for that date with
severity + counts. Useful for "what happened yesterday?" dashboards.

**Query params**

| Param | Default | Notes |
|---|---|---|
| `date` | today (UTC) | `YYYY-MM-DD` |
| `tier` | `public` | Which tier DB |
| `user_id` | — | When `tier=private` |

**Response 200**

```json
{
  "date": "2026-08-16",
  "tier": "public",
  "user_id": null,
  "counts_by_event_severity": {
    "forget": {"warning": 22},
    "merge": {"warning": 9},
    "promote_idempotent_replay": {"info": 64},
    "restore": {"info": 1}
  },
  "sample": [
    {"audit_id": 96, "ts": "2026-08-16T...", "event": "forget",
     "actor": "rest_api", "severity": "warning", "target_id": "1"}
  ]
}
```

**Errors**: `404`.

---

### `GET /v1/staleness`

List facts whose `promoted_at` exceeds the staleness threshold.

**Query**: `tier` (default `public`), `user` (private tier namespace filter),
`threshold_days` (default 30), `kind`, `limit` (default 100).

**Response 200**

```json
{
  "tier": "public",
  "user": null,
  "threshold_days": 30,
  "kind_filter": null,
  "stale_count": 12,
  "total_returned": 12,
  "items": [{"id": 1, "kind": "fact", "content": "...", "age_days": 91, "is_stale": true}]
}
```

**Errors**: `403 forbidden`.

---

### `GET /v1/audit/health`

Self-audit on a 3-dimension memory-native checklist. Returns a per-dimension
score (0/1) plus evidence; total 0-3. GET only — no side effects, no auth
required (content-free).

**Response 200**

```json
{
  "version": "1.17.115",
  "audit_ts": "...",
  "dimension_scores": {},
  "total_score": 2,
  "verdict": "...",
  "evidence": {},
  "meta_recall_stats": {},
  "pii_gate": {},
  "reference": "..."
}
```

---

### `GET /v1/audit/memory_snr`  *(v1.16.33)*

Signal-vs-noise metrics for the memory library — the criterion is "after three
months, how many of the top-5 recalled rows are still useful".

**Response 200**

```json
{
  "total_facts": 6808,
  "tombstoned_count": 120,
  "tombstoned_ratio": 0.0176,
  "high_importance_count": 2100,
  "high_importance_ratio": 0.31,
  "stale_count_90d": 400,
  "stale_ratio": 0.059,
  "recently_invalidated_30d": 12,
  "top10_content_diversity": 0.8,
  "tier_distribution": {},
  "kind_distribution": {},
  "memory_class_distribution": {},
  "snr_score": 0.72,
  "computed_at": "..."
}
```

---

### `GET /v1/audit/orphans`

List low-importance facts that look orphaned.

**Query**: `tier` (default `public`), `importance_max` (default 0.5),
`limit` (default 50).

**Response 200**

```json
{
  "tier": "public",
  "importance_max": 0.5,
  "count": 8,
  "orphans": [],
  "note": "..."
}
```

**Errors**: `500`.

---

### `GET /v1/consistency/check`

Cross-channel consistency audit, **admin only**. Joins active bindings ×
`user_meta` × platforms and reports:
- `role_inherit ≠ user_meta.role`
- `user_meta.active = 0` (stale binding)
- `platforms.enabled = 0` (binding to a disabled platform)

**Response 200** — `{"inconsistencies": [...], "count": 0}`. An empty list means
all consistent. Never mutates state; an audit row is written for the run.

**Errors**: `401 acl_unresolved`, `403 admin required`.

---

## Admin, installer + session auth

### `POST /v1/reload`

Hot-reload the server code: spawns a fresh process via `subprocess` and exits the
current one, so all module caches (bus/store, forge/extractor, server) pick up
fresh source. **Admin role only.**

**Body**: empty.

**Response 200**

```json
{"reloading": true, "pid": 39024}
```

`reloading` — not `reloaded`. The response is written *before* the old process
exits; a supervisor (NSSM / `restart.py`) brings up the new process on the same
port + `ASTOR_DIR`.

**Errors**: `403 reload requires admin role`.

---

### `POST /v1/install`

Plan an install into another agent (Claude Code / Cline / Cursor / ...).
Returns file changes without writing them — review first, then apply.

**Body**

| Field | Required | Notes |
|---|---|---|
| `ide` | yes | `claude-code`, `cline`, `cursor`, etc. |
| `mode` | no | `priority` / `coexist` / `replace` / `verify` / `auto` (default `auto`) |
| `agent_dir` | no | Agent home, default `~` |

**Response 200**

```json
{
  "plan": {
    "agent": "claude-code",
    "mode": "coexist",
    "tier": "C",
    "changes": [
      {"path": "~/.claude/instructions.md", "action": "append",
       "preview": "## Astor-Memory hook ..."}
    ],
    "notes": ["priority marker prepended to instructions.md"]
  }
}
```

**Errors**: `400 ide required`.

See [`agent-adapters.md`](./agent-adapters.md) for the per-IDE install
contract.

---

### Session auth

`POST /v1/auth/passcode`, `GET /v1/auth/session`, `POST /v1/auth/logout` — see
[Authentication and global gates](#authentication-and-global-gates).

---

## Export

### `POST /v1/export/markdown`  *(v1.16.69 Ship C #1)*

Export `memory_canonical` rows as Obsidian-style Markdown.

**Body**

| Field | Required | Default | Notes |
|---|---|---|---|
| `tier` | yes | `public` | `public` \| `source` \| `private_<user>` |
| `user_id` | no | tier default | |
| `include_inactive` | no | `true` | include `inactive` / `archived` facts |
| `overwrite` | no | `false` | overwrite existing files |
| `include_chunks` | no | `false` | also export chat_chunk events as separate `.md` files |

Output goes to `<ASTOR_DIR>/export/<tier>/<user_id>/`. Mount that directory as an
Obsidian vault for human-auditable memory.

**Response 200**

```json
{"tier": "public", "user_id": "admin", "facts": 618, "chunks": 0, "entities_index": []}
```

**Errors**: `500 export_failed`.

---

## Static + dashboard surfaces

| Method | Path | Notes |
|---|---|---|
| GET | `/dashboard/` | Serves the dashboard HTML page |
| GET | `/dashboard/index.html` | Same handler |
| GET | `/` | Same handler (root — convenient default for a public hostname) |
| GET | `/dashboard/<path:filename>` | Dashboard static assets (`style.css`, `app.js`). Cache headers tell the edge not to hold on to them; the `?v=` version param gives the browser a fresh URL on a real change |
| GET | `/<path:filename>` | Root-served dashboard assets (e.g. `/style.css`, `/app.js`). Restricted to the dashboard directory's allowed filenames to avoid path traversal. `404` otherwise |

All of these are **exempt** from the passcode gate so the dashboard shell can
load and show the passcode screen.

---

## Versioning this reference

This document is updated alongside the code. If you find a mismatch:

1. Check `am --version` — should be ≥ 1.17.115
2. Compare against `astor_memory/server.py` `@app.route` decorators
3. File an issue with the actual vs documented behavior

Every response shape in this document was traced to a literal `return {...}` in
the handler or in the helper it delegates to. A shape that cannot be traced that
way is marked `<!-- TODO verify -->` rather than guessed.
