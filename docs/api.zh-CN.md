# REST API 参考

> **状态:** v1.17.115。
> `astor_memory/server.py` 中注册了 **124 个路由**。本文档覆盖全部路由。每个响应结构
> 都追溯到了处理函数或它所委托的 helper 里的字面量 `return {...}`；无法这样追溯的条目
> 会标记 `<!-- TODO verify -->` 而不是猜测。

基础 URL：`http://127.0.0.1:7803`（默认）。server 模块和旧版 `restart.py` 守护进程
都绑定在这个端口上。

所有 POST 端点都要发送 `Content-Type: application/json`。

---

## 目录

1. [认证与全局闸门](#认证与全局闸门)
2. [ACL：actor / role 解析](#aclactor--role-解析)
3. [核心 write / read](#核心-write--read)
   - [`POST /v1/write`](#post-v1write)
   - [`POST /v1/read`](#post-v1read)
   - [`POST /v1/forget`](#post-v1forget)
   - [`POST /v1/read/multi`](#post-v1readmulti)
   - [`POST /v1/classify`](#post-v1classify)
   - [`GET /v1/context`](#get-v1context)
   - [`GET /v1/identity`](#get-v1identity)
4. [Facts (`/v1/fact/*`)](<#facts-v1fact>)
   - [`GET /v1/fact/<id>`](#get-v1factid--v11730)
   - [`POST /v1/fact/<id>/set_status`](#post-v1factidset_status--v11668-ship-b-1)
   - [`POST /v1/fact/<id>/distill`](#post-v1factiddistill)
   - [`POST /v1/fact/<id>/distill_auto`](#post-v1factiddistill_auto)
   - [`GET /v1/fact/<id>/provenance`](#get-v1factidprovenance--opt3-6)
   - [`POST /v1/fact/<id>/provenance`](#post-v1factidprovenance--opt3-6)
   - [`GET /v1/fact/<id>/lineage`](#get-v1factidlineage--opt3-6)
   - [`GET /v1/fact/<id>/graph.dot`](#get-v1factidgraphdot--opt3-6)
   - [`GET /v1/fact/<id>/versions`](#get-v1factidversions--opt3-6)
   - [`POST /v1/fact/<id>/restore`](#post-v1factidrestore--opt3-6)
5. [可见性 + distill 治理](#可见性--distill-治理)
   - [`POST /v1/visibility/check`](#post-v1visibilitycheck)
   - [`POST /v1/visibility/abstract`](#post-v1visibilityabstract)
   - [`POST /v1/admin/user/<user_id>/toggle_distill`](#post-v1adminuseruser_idtoggle_distill--v11630)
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
8. [双时态 (Bitemporal)](#双时态-bitemporal)
   - [`POST /v1/bitemporal/invalidate`](#post-v1bitemporalinvalidate)
   - [`GET /v1/bitemporal/lifecycle/<fact_id>`](#get-v1bitemporallifecyclefact_id)
   - [`POST /v1/bitemporal/active`](#post-v1bitemporalactive)
   - [`POST /v1/bitemporal/cascade_forget`](#post-v1bitemporalcascade_forget)
9. [Chat chunks (`/v1/chat/*`)](<#chat-chunks-v1chat>)
   - [`POST /v1/chat/ingest`](#post-v1chatingest--v11666-ship-p24-1)
   - [`POST /v1/chat/recall`](#post-v1chatrecall)
   - [`POST /v1/chat/cluster/rebuild`](#post-v1chatclusterrebuild--v11668-ship-b-2)
   - [`POST /v1/chat/cluster/recall`](#post-v1chatclusterrecall)
10. [结构化召回面](#结构化召回面)
    - [`GET /v1/mental_model`](#get-v1mental_model--ship-p11-v11536)
    - [`GET /v1/mental_model/list`](#get-v1mental_modellist)
    - [`GET /v1/knowledge_page`](#get-v1knowledge_page--ship-p31-v11539)
    - [`GET /v1/knowledge_page/list`](#get-v1knowledge_pagelist)
    - [`POST /v1/knowledge_page/upsert`](#post-v1knowledge_pageupsert)
    - [`GET /v1/graph_recall`](#get-v1graph_recall--ship-p12-v11537)
    - [`GET /v1/graph_recall/entities`](#get-v1graph_recallentities)
    - [`POST /v1/consult`](#post-v1consult)
    - [`POST /v1/precedent`](#post-v1precedent)
    - [`POST /v1/experience`](#post-v1experience)
    - [`POST /v1/experience/match`](#post-v1experiencematch)
11. [Peer 网络 (`/v1/peer/*`)](<#peer-网络-v1peer>)
12. [Bindings + API keys (`/v1/binding/*`)](<#bindings--api-keys-v1binding>)
13. [Grants（跨用户私有访问）](#grants跨用户私有访问)
14. [Auto-link (v1.2.3)](#auto-link-v123--2026-08-16)
15. [级联写入队列](#级联写入队列--v120--2026-08-16)
16. [生命周期：dedup + merge](#生命周期dedup--merge)
17. [Reflection + 失败闭环](#reflection--失败闭环)
18. [Stats、health + audit](#statshealth--audit)
19. [Admin、installer + session 认证](#admininstaller--session-认证)
20. [导出](#导出)
21. [静态 + dashboard 界面](#静态--dashboard-界面)
22. [本文档的版本管理](#本文档的版本管理)

---

## 认证与全局闸门

三个互相独立的机制挡在每个路由前面。它们在任何处理函数运行之前，于
`before_request` / `_astor_dashboard_auth_gate` 中被求值。

### 1. 全局 passcode 闸门

`_astor_dashboard_auth_gate`（server.py L2416）要求**每个**路由都带有效的
dashboard session token（或一个被接受的 Bearer key），以下豁免路径除外：

| 豁免路径 | 原因 |
|---|---|
| `/dashboard/*` | dashboard 外壳本身必须能加载，才能显示 passcode 页面 |
| `/static/*` | 静态资源 |
| `/`, `/index.html`, `/favicon.ico`, `/style.css`, `/app.js` | 根路径提供的 dashboard 资源 |
| `/v1/health` | 存活探针必须能在未认证时工作 |
| `/v1/auth/*` | passcode 交换本身 |

其余全部路由 —— 包括每个 `/v1/*` 数据路由 —— 在闸门开启且未提供凭据时返回
**401** `{"error": "passcode_required"}`。

**未认证**调用 `GET /v1/health` 只返回：

```json
{"status": "ok", "version": "1.17.115"}
```

完整载荷（`astor_dir`、`dbs`、`v116x_tier_routing`、`pii_gate`）只返回给已认证的
调用者。

### 2. Bearer API keys

`Authorization: Bearer ***`（server.py L2146）用于认证机器调用者。语义：

- **无效**或已吊销的 key → **401** `{"error": "invalid_api_key"}`。
- API key **永远不会**被授予 `admin` 角色，即使 key 的所有者是 admin。请求上下文
  被强制为 `role='user'`。
- 请求体中的 `user` 和 `user_id` 字段会被**重写**为 key 的所有者。key 持有者无法
  通过在 body 里撒谎来访问别的用户的数据。
- 非 admin key 尝试跨用户写入 → **403** `{"error": "cross_user_forbidden"}`。

Key 由 [`POST /v1/binding/api-key`](#post-v1bindingapi-key) 签发。明文 secret 只在
签发时返回一次；列表端点永远只返回 `key_id` + 指纹。

### 3. `X-Actor` header

`X-Actor` 覆盖从 body 推导出的 actor。**从 v1.17.53 起，它在 `GET` 请求上和
`POST` 一样被采纳** —— 在此之前，`GET` 路由会静默忽略它，并从 query string /
默认值解析 actor。

### Tier 归一化

`tier` 接受 `public`、`source`、`private`、`repo`，以及 —— 在生产环境里 ——
`admin`。`tier=admin` **在线上是合法的**，会被归一化为 `tier=private` +
`user_id=<解析出的 actor id>`。它本身不是一个存储 tier；没有任何数据存在字面量
`admin` tier 下。

### Session token 交换

| 路由 | Body / query | 响应 | 错误 |
|---|---|---|---|
| `POST /v1/auth/passcode` | body `passcode` | `{"ok": true, "token": "...", "expires_in": <int>}` | `401 bad_passcode`, `429 too_many_attempts` |
| `GET /v1/auth/session` | — | `{"ok": true, "expires_in": <int>}`（调用者在 loopback 上时为 `{"ok": true, "loopback": true}`） | — |
| `POST /v1/auth/logout` | — | `{"ok": true}` | — |

passcode 不会被任何端点返回。它以常量时间比较，并且重复的错误猜测会按客户端限流，
所以在线猜测比离线猜测更慢。

---

## ACL：actor / role 解析

每个 POST 端点都会经过 `before_request`，它从 `bot-binding.db user_meta.role`
解析调用者的 `(actor, role)`。完整流程见
[`architecture.md`](./architecture.md) § "ACL enforcement flow"。每个请求相关的
body 字段：

| 字段 | 必需 | 说明 |
|---|---|---|
| `user` | 总是 | 调用者。通过 `user_meta.role` 解析为 actor+role。`admin` 别名 → `first_admin`。未知用户 → fail-closed 为 `first_admin`（并写审计行）。 |
| `tier` | 可选 | `public`（默认）、`source`、`private`、`repo`。`admin` 归一化为 `private` + actor id。 |
| `user_id` | 跨用户时 | 对 `tier=private`：过滤哪个用户的 DB。默认等于 `user`。跨用户读取需要 admin 角色；user 角色得到 `403 cross_user_forbidden`。 |
| `repo_id` | `tier=repo` 时 | git remote URL 的哈希。见 CHANGELOG v1.1.0。 |

**ACL 失败的错误响应**：

| 状态 | `error` | 含义 |
|---|---|---|
| 401 | `passcode_required` | 全局 passcode 闸门：没有提供 session token / key |
| 401 | `invalid_api_key` | Bearer key 未知或已吊销 |
| 401 | `acl_unresolved` | 无法构建 ACL 上下文（见 `/v1/context`、`/v1/classify`） |
| 403 | `permission_denied` | 下游代码的 `astor_check_*` 抛出（例如 user → source tier） |
| 403 | `cross_user_forbidden` | `user` 角色尝试跨用户访问 |
| 403 | `acl_init_failed` | `astor_init_acl` 本身失败（bad tier / private 缺 user_id） |
| 403 | `acl_denied` | knowledge-page / graph-recall ACL 拒绝 |
| 403 | `admin_only` / `admin required` | 端点要求 admin 角色 |

---

## 核心 write / read

### `POST /v1/write`

通过 `bus`（权威存储）+ `forge`（抽取）+ `nest`（嵌入）写入一条事实。`mode`
参数控制抽取成本：

- `auto`（默认）：短文本（<200 字符）用 regex，长篇批量粘贴用原始 `none` ——
  平均零 LLM 成本
- `regex`：纯 regex，零 LLM
- `none`：完全跳过抽取，写入原始文本
- `llm`：主动选择 LLM 抽取（成本 ≈ ~$0.001/次）

**Body**

| 字段 | 必需 | 默认 | 说明 |
|---|---|---|---|
| `text` | 是 | — | 要记住的事实 |
| `user` | 否 | `admin` | 调用者 id（从 user_meta 解析 role） |
| `mode` | 否 | `auto` | 抽取模式（见上） |
| `tier` | 否 | `public` | `public`/`source`/`private`/`repo`（`admin` → `private`+actor） |
| `tier_hint` | 否 | — | 建议性 tier 提示；server 会校验，可能拒绝 |
| `scope` | 否 | `long_term` | `long_term`/`short_term`/`profile`。`profile` 自动路由到 `private`。 |
| `user_id` | private 时 | `user` | 目标用户（跨用户需要 admin） |
| `repo_id` | `tier=repo` 时 | — | 按 repo 隔离（MemoraX 模式） |
| `mirror_to_source` | 否 | `false` | 仅 admin。若 `tier=public` + `true`，同时写入 `source` tier |
| `kind` | 否 | — | 事实种类（如 `lesson`、`failure_pattern`、`mental_model`） |
| `importance` | 否 | — | 0..1 |
| `confidence` | 否 | — | 0..1 |
| `tags` | 否 | — | 标签列表 |
| `session_id` | 否 | — | 把一次会话的事实分组（见 `/v1/fact/<id>` 的 `neighbours`） |
| `platform`, `chat_id` | 否 | `''` | 渠道来源 |
| `entities` | 否 | — | 预先抽取好的实体 |
| `metadata` | 否 | — | 自由格式 JSON |
| `policy_model` | 否 | — | 这条事实是哪个模型产出的（v1.17.117）。存进 canonical metadata，由 `/v1/precedent` 返回。缺省或空串则什么都不存 |
| `event_time` / `event_ts` | 否 | — | 双时态事件时间戳 |
| `outcome` | 否 | — | 经验结果（`success`/`partial`/`failure`/`neutral`） |
| `success_signal` | 否 | — | 标记一条成功经验 |
| `visibility` / `visibility_hint` | 否 | — | 共享 tier 可见性控制；server 会重新判定 |
| `pii_policy`, `pii_scan` | 否 | — | PII 闸门控制 |
| `behavior_class` | 否 | — | 会校验；非法 → `400 invalid_behavior_class` |
| `capture_intent` | 否 | — | 调用者为什么写入 |
| `coref_resolve`, `coref_window` | 否 | `false`, `10` | 对最近 N 条事实做指代消解 |
| `explicit`, `evidence_quote`, `source_ref`, `source_hash` | 否 | — | 溯源 / 证据字段 |
| `provenance_kind`, `provenance_agent` | 否 | — | 溯源边元数据 |
| `filter_noise` | 否 | — | promote 之前丢弃低信号事实 |
| `async_write` | 否 | — | 返回 **202** + 排队状态，而不是阻塞 |
| `async_embed` | 否 | — | 入队嵌入；响应带 `async_embed_jobs` |
| `debug_timing` | 否 | — | 在响应中加入 `w_stages_ms` 阶段耗时 |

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

`related_lessons`（server.py L5825-5830）是**写入时的 lesson 浮现**：

- 最多 **2** 条，按 `similarity` 降序排列。
- 取自 `kind IN ('lesson','failure_pattern')` 且 `tombstoned=0` 的行，范围是
  `_meta_recall_tiers(tier, user)` 返回的所有 scope。
- 每条带 `fact_id`、`content`（**截断到 300 字符**）、`kind`、`similarity`
  （保留 3 位小数）和 `tier`。
- 刚刚写入的事实和任何 `source` 镜像行都被**排除**。
- 查找过程中任何异常都会把该字段降级为 `[]` —— 写入本身永远成功。

**Response 202**（异步写）：`{"event_id", "fact_ids", "count", "tier", "scope",
"async_write": true, "status", "detail", "server_resolved_tier", "latency_ms",
"effective_user_id"}`。

**错误**：`400 text required`、`400 invalid scope`、`400 invalid_tier`、
`400 invalid_tier_hint`、`400 invalid_behavior_class`、`400 invalid_agent_context`、
`400 tier=repo requires user=<repo_id> or repo_id=<id>`、`403 permission_denied`
（user → source tier）、`403 cross_user_forbidden`、`403 acl_init_failed`、
`409 cross_channel_inconsistency`、`409 pii_blocked`。

---

### `POST /v1/read`

通过混合向量 + BM25 搜索召回相似事实。

**Body**

| 字段 | 必需 | 默认 | 说明 |
|---|---|---|---|
| `query` | 是 | — | 自由格式查询串 |
| `user` | 否 | — | 按 user_id 过滤 |
| `user_id` | private 时 | `user` | 过滤到某个用户的私有 DB |
| `top_k` | 否 | 5 | 返回结果数 |
| `tier` | 否 | `public` | 召回目标 tier |
| `repo_id` | `tier=repo` 时 | — | Repo scope |
| `kinds` | 否 | — | 限定这些事实种类 |
| `memory_class` | 否 | — | 列表或逗号分隔字符串（v1.14.74 Hindsight ACL） |
| `routing_strategy` | 否 | `auto` | v1.16.54。`auto` \| `graph` \| `dense` \| `hybrid`。`auto` 在查询特征上使用 `nest.retrieval_router.choose_route()`；`hybrid` 是 v1.10.9 的向后兼容基线 |
| `hybrid` | 否 | `true` | 同时用向量（60%）+ BM25（40%）；设 `false` 为纯向量 |
| `bm25_weight` / `vec_weight` | 否 | 0.4 / 0.6 | 覆盖 hybrid 权重 |
| `use_rrf`, `rrf_k` | 否 | — | 用倒数排名融合代替加权和 |
| `mmr_lambda` | 否 | 0.7 | v1.15.33 (Ship M)：MMR 多样性/相关性权衡，钳制到 [0,1]。1.0 = 纯相关性。环境变量 `ASTOR_MMR_LAMBDA`；`ASTOR_MMR=0` 关闭 MMR |
| `rerank` | 否 | `null` | 可选的重排阶段 |
| `hyde` | 否 | `false` | v1.15.34 (Ship O)：对短查询（<8 token）启用 HyDE。环境变量 `ASTOR_HYDE=1`。需要 `OPENAI_API_KEY` 或 `OPENROUTER_API_KEY` |
| `missing_hint` | 否 | — | v1.15.0 (Ship A)：用于扩展 BM25/向量查询的证据缺口提示 |
| `entity_filter` | 否 | — | v1.15.0 (Ship A)：只保留包含这些实体名之一的事实 |
| `topic` / `topics` / `topics_str` | 否 | — | 主题加权输入 |
| `topic_boost_factor` | 否 | 1.10 | 应用到命中主题结果上的乘数 |
| `wing` | 否 | — | 记忆宫殿 wing 过滤；必须是字符串 |
| `session_id` | 否 | — | 限定到某个会话 |
| `consult` | 否 | — | 强制走 consult（success/failure/lesson）路径 |
| `intent` | 否 | — | 调用者声明的意图 |
| `query_timestamp`, `since_ts`, `until_ts` | 否 | — | 时间范围限定 |
| `time_parse` | 否 | `true` | 解析查询中的自然语言时间表达 |
| `time_boost`, `time_boost_days`, `time_boost_factor` | 否 | `true`, 7, 1.10 | 近因加权 |
| `recall_aware_decay` | 否 | `true` | 按历史召回频率衰减分数 |
| `query_rewrite`, `query_rewrite_min_hits` | 否 | `true`, 2 | 第一轮命中太少时改写查询 |
| `query_adaptive` | 否 | `true` | 按查询形态自适应权重 |
| `token_budget` | 否 | `null` | 限制返回的总 token 数 |
| `include_episodes` | 否 | — | 同时返回关联的 episodes |
| `expected_source_hashes` | 否 | — | 溯源校验 |
| `peer_fanout` | 否 | `false` | v1.15.24 (Ship H)：PPS 自动触发。`true` → 本地召回为空时向符合条件的 peer 扇出 |
| `level` | 否 | `L2` | v1.17.30 渐进加载。`L0` → 一句话摘要，`L1` → 摘要 + 提要，`L2` → 全文。每条结果都带 `abstract`、`overview`、`level_text`、`level`；`content` 始终保持全文 |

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

`meta_recall`（server.py L8845-8848）报告这次查询是否触发了 meta-recall 注入：

```json
{"triggered": true, "injected_count": 2}
```

**`injected_count` 只统计 `_meta`（模式）通道。** 同一轮注入的 lessons、mental
models 和 knowledge pages *不*计入其中，所以 `triggered: true` 且
`injected_count: 0` 是正常结果。

**`score_kind`** —— 每条结果都带这个字段，说明该行的 `similarity` 是怎么算出来的：

| 取值 | 含义 |
|---|---|
| `hybrid` | BM25 + 向量 + 关键词加权（默认打分路径） |
| `cosine` | 纯向量，请求传了 `hybrid: false` 时 |
| `grep_verify` | 字面量 grep 校验通道 |
| `session_neighbor` | 作为会话图邻居被带入 |
| `injected` | 按词重叠打分的自动注入通道（meta-recall、trigger-aware、mental-model-auto、knowledge-page-auto）。相似度来自 `_injection_similarity` 的词重叠，缩放到 cosine 区间——既不是 cosine 也不是 hybrid |

`meta-recall-lessons` 也是注入通道，但**不报** `injected`：从 v1.17.119 起它
同时检索 nest 索引和 lex 索引，用 `hybrid_merge` 融合，所以它的行报 `hybrid`，
请求传 `hybrid: false` 时报 `cosine`。它仍保留词面闸门——查询必须跟该教训共享
一个词——这正是它不会在闲聊查询上触发的原因。

`injected` 行不是打分命中。同一 `fact_id` 同时来自打分通道和注入通道时，dedup
保留打分那一行。

缓存 / controller 变体的响应还会带 `cached`、`cache_age_s`、`recall_controller`
和 `routing_decision`。

**v1.2.1 —— keyword 重排**：当 `hybrid=true`（默认）时，server 会从每个候选
canonical 行加载 `keywords` 并对 query 分词，然后把两者一起传入 `hybrid_merge`。
分数变为：

```
score = bm25_weight * bm25_normalized
      + vec_weight * cosine
      + keyword_boost * Jaccard(fact_keywords, query_keywords)
```

`keyword_boost` 默认 0.15。该加权是有界的（Jaccard ∈ [0,1]）。当两边都没有
keywords 时，行为与旧版 hybrid 逐字节一致（加权贡献 0）。

**v1.15.31 (Ship K) —— 多语言扩展**：`synonym_expander` 现在支持 CJK +
混合文字查询。28 条中文同义词词典（健身↔锻炼、八字↔四柱、RAG↔知识库 等）+ CJK
bi-gram 回退。自替换保护防止平凡变体。由 `ASTOR_EXPANSION=1`（默认开）控制；
`ASTOR_LLM_EXPAND=1` 启用 LLM 回退。

**v1.15.32 (Ship L) —— MMR 多样性重排**：在 `hybrid_merge` 之后，贪心 MMR
选择（Carbonell-Goldstein）会从 top-k 中剔除近乎重复的表述。Token-Jaccard
多样性，λ 默认 0.7。评测：lifestyle mrr 0.556 → 0.646。由 `ASTOR_MMR=1`
（默认开）控制。

**v1.15.34 (Ship O) —— 短查询 HyDE**：当 `hyde=true` 且 query < 8 token 时，
通过 LLM 生成假想答案并嵌入，以 0.5 权重把命中合并进 `vector_hits`。通过
`lru_cache(512)` 缓存。没有 `OPENAI_API_KEY` / `OPENROUTER_API_KEY` 时静默无操作。

完整设计理由 + 评测增量见
[`docs/recall-improvements.md`](recall-improvements.md)。

**错误**：`400 query required`、`400 invalid_wing`、`400 wing_must_be_string`、
`400 invalid_agent_context`。

---

### `POST /v1/forget`

按 ID 或按内容匹配遗忘一条事实。总会向 `bus.audit_log` 写一行 `forget`，带上
完整的 `old_state` 快照（用于 opt6 版本化 / 撤销）。支持 **dry-run** 预览会发生
什么。

**Body —— 两种模式之一**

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

`tier=repo` 时接受 `repo_id`。

**策略**

1. 给了 `fact_id`：查出事实，通过 `bus` 打 tombstone，从 `lex` 移除
   （软删或硬删取决于 `tombstone_only`）。
2. 给了 `query`：在 `(tier, user_id)` 内做 BM25 搜索；取 top-1；若分数
   ≥ `forget_threshold`（默认 5.0）就遗忘它。否则返回空命中 + 候选列表。
3. 总是带 `old_state` JSON 快照写入 `bus.audit_log`（opt6 版本化）。
4. `dry_run=true` 返回预览而不做任何变更。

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

**错误**：`400 fact_id or query required`、`404 fact_id N not found`、
`403 cross_user_forbidden`、`403 permission_denied`、
`500 bus tombstone/delete failed`。

非 admin 调用者只能遗忘自己拥有的事实；遗忘别人的事实返回
`403 cross_user_forbidden`。

**Tombstone vs 硬删除**：
- `tombstone_only: true` → 行保留在 `bus.memory_canonical` 中，
  `tombstoned=1`。召回会跳过它，但可以用 `/v1/fact/<id>/restore` 恢复。
  嵌入保留。
- `tombstone_only: false`（默认）→ 行从 `bus`、`nest`、`lex` 中硬删除。
  无法恢复。用于 GDPR / 被遗忘权。

---

### `POST /v1/read/multi`

跨 tier 并行召回。对多个 `(tier, user_id)` scope 并行跑同一个查询，按合并分数
重排，返回单一合并列表。这是身份同时横跨 `public`（agent 的共享知识）和
`private_<self>` 的调用者的主要召回路径。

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

也接受 `relevance`（v1.17.x relevance 覆盖）。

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

合并前会按 scope 做 Z-score 归一化，所以更大的权重可以把该 scope 中排名较低的
命中拉上来。

**错误**：`400 query required`。

---

### `POST /v1/classify`

基于 `user_meta` + LOCK 规则的 server 端 tier 判定。

**Body**：`text`（必需）、`hint_user`、`allow_public`（默认 `false`）。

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

判定优先级：
1. 如果 `hint_user`（或调用者的 `user_id`）在 `user_meta` 中是 `trusted_agent`
   → 使用 `user_meta.default_tier`（confidence 0.95）。
2. 否则对照种在 public-tier bus DB 里的 LOCK 规则求值；优先级最高的匹配胜出
   （confidence 0.8）。`rule_ship` 是一个映射到 `public` 存储的元 tier。
3. 否则 → `public`，`source='safe_default'`。

**错误**：`400 text required`、`401 acl_unresolved`。

---

### `GET /v1/context`

返回调用者解析后的身份。对应 MCP 的 `astor_context` 工具。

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

`default_tier` 和 `trusted_agent` 是仅 admin 可见的字段。LOCK 规则预取在 MCP 的
`astor_lock_rules` 工具里；REST 调用者应改用 `/v1/read/multi?tag=LOCK` —— 把两条
路径分开可以避免每次 REST 握手都同步召回一次。

**错误**：`401 acl_unresolved`。

---

### `GET /v1/identity`

本 server 自己的身份，供 dashboard 使用，也用于分享给其他 astor 节点做 PPS
公开搜索。

**Response 200**

```json
{
  "peer_id": "astor:<32-hex>",
  "public_key_fingerprint": "<first 16 chars of the public key>",
  "public_endpoint": "https://<your-host>/",
  "friend_code": "..."
}
```

`init_identity()` 返回的内部 `_peer_id` dict 含私钥，**永远不会**被整体序列化
—— 只会取出 `_peer_id['peer_id']`。

---

## Facts (`/v1/fact/*`)

### `GET /v1/fact/<id>`  *(v1.17.30)*

按 id 取一条事实，可指定任意内容层级。这是让渐进加载成立的下钻入口：召回可以
只显示简短摘要，而通过它能把原文取回来。

**Query parameters**

| 字段 | 必需 | 默认 | 说明 |
|---|---|---|---|
| `tier` | 否 | 全部搜索 | `public` \| `source` \| `private` |
| `user_id` | `tier=private` 时 | — | 查哪个用户的私有 DB |
| `level` | 否 | `L2` | `L0`（摘要）\| `L1`（摘要 + 提要）\| `L2`（全文） |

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

`neighbours` 是同一会话的其他事实 —— 一条检索结果带着它的上下文，而不只是匹配
的那一行。

**Response 404** —— `{"error": "not_found", "detail": "..."}`：该事实不在任何可读
scope 中。tier 不可读时返回 **403**。

---

### `POST /v1/fact/<id>/set_status`  *(v1.16.68 Ship B #1)*

在 `active` / `inactive` / `archived` 之间切换一条事实的状态而不删除它。

**Body**：`status`（必需，取值 `active` \| `inactive` \| `archived`）、
`reason`（可选，默认 `''`，会写入审计日志）。

用例：用户说"我不再喝咖啡了"。与其删除旧的"user likes coffee"事实，不如用
`status='inactive'` 调用本端点，让旧事实仍留在召回中，形式为
`⚠[INACTIVE] [EVIDENCE] user likes coffee [/EVIDENCE]` —— LLM 同时看到旧的和
当前的偏好，可以对变化进行推理。

**Response 200**

```json
{"fact_id": 359, "status": "inactive", "updated_tiers": ["public"], "ok": true}
```

**错误**：`400 invalid_status`、`404 fact_not_found`、`500 set_status_failed`。

---

### `POST /v1/fact/<id>/distill`

把一条私有事实蒸馏成可分享的 "commons" 事实，剥离工具结果和噪音。**仅 admin**
—— 它消耗运营者的 LLM key。

**Body**：`keep_tool_results`（默认 `3`）。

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

**错误**

| 状态 | `error` | 含义 |
|---|---|---|
| 403 | `distill requires admin` | 调用者不是 admin |
| 403 | `can_only_distill_own_facts` | 对别人的事实调用 `distill_auto` |
| 404 | `fact_not_found` | scope 中没有这条事实 |
| 409 | `already_distilled` | 这条事实已经被蒸馏过 |
| 409 | `source_already_commons` | 源事实已经在共享 tier 里 |
| 422 | `distill_empty` | 清洗后没剩下任何内容 |
| 422 | `distill_opt_check_failed` / `distill_opt_in_not_set` | 目标用户没有 opt in |
| 500 | `write_failed` | promote 失败 |
| 503 | `astor_init_acl required` | ACL 初始化失败 |

---

### `POST /v1/fact/<id>/distill_auto`

与 `/distill` 相同的处理函数和响应结构，但 ACL 闸门是 **user-self** 而不是
admin：拥有 `distill_opt_in=1`（见
[`POST /v1/admin/user/<user_id>/toggle_distill`](#post-v1adminuseruser_idtoggle_distill--v11630)）
的用户可以把自己**自己的**事实蒸馏成 commons。尝试蒸馏别的用户的事实返回
`403 can_only_distill_own_facts`。

---

### `GET /v1/fact/<id>/provenance`  *(opt3-6)*

获取一条事实的完整祖先树（父 → 祖父 → ...）。

**Query params**

| 参数 | 默认 | 说明 |
|---|---|---|
| `tier` | `public` | 读哪个 tier DB |
| `user_id` | — | `tier=private` 时的过滤 |
| `max_depth` | 8 | 在这个祖先深度停止 |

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

**错误**：该 tier 中不存在此事实时返回 `404`。

---

### `GET /v1/fact/<id>/lineage`  *(opt3-6)*

获取**后代**树（子、孙……）。适合"这段对话产出了什么？"这类查询。

参数/响应结构与 `/provenance` 相同，只是方向相反。

---

### `GET /v1/fact/<id>/graph.dot`  *(opt3-6)*

把溯源图渲染成 **Graphviz DOT** 以便可视化检查。管道给 `dot -Tpng` 就能得到
PNG。

**Query params**

| 参数 | 默认 | 说明 |
|---|---|---|
| `direction` | `both` | `up`（父）、`down`（子）、`both` |
| `tier` | `public` | 读哪个 tier DB |
| `user_id` | — | `tier=private` 时 |
| `max_depth` | 6 | 遍历深度 |

**Response 200**，带 `Content-Type: text/vnd.graphviz`：

```dot
digraph provenance {
  71 [label="fact 71: ..."];
  42 [label="event 42\nforge.regex_v2"];
  38 [label="event 38\ndiscord.DM"];
  71 -> 42 [label="extracted"];
  42 -> 38 [label="observed"];
}
```

**错误**：该 tier 中不存在 `fact_id` 时返回 `404`。

---

### `POST /v1/fact/<id>/provenance`  *(opt3-6)*

记录一条新的溯源边。**仅 admin。** 适用于工具 / skill 想声明"我由事实 A 和 B
推导出事实 X"的场景。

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

**错误**：`403 cross_user_forbidden`。

---

### `GET /v1/fact/<id>/versions`  *(opt3-6)*

列出一条事实的所有已存版本（每次 write / forget / restore 事件时的快照）。适合
"这条事实以前是怎么说的？"

**Query params**：`tier`（默认 `public`）、`user_id`。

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

`old_state` 是该版本成为 current 之前这一行的完整 JSON 快照。**错误**：`404`。

---

### `POST /v1/fact/<id>/restore`  *(opt3-6)*

把一条事实恢复到之前的版本，或预览恢复会发生什么。仅 `first_admin`。永不破坏
数据 —— 它创建一个指回旧版本的新 revision。

**Body**

```json
{
  "tier": "public",
  "user_id": null,
  "target_state": "preview"   // or "current" to commit
}
```

**Response 200**（预览）

```json
{
  "preview": true,
  "would_restore_from": {"version": 2, "content": "...", "ts": "..."},
  "current_state": {"content": "...", "ts": "..."},
  "diff": {"fields_changed": ["content", "confidence"]}
}
```

**Response 200**（提交）

```json
{
  "preview": false,
  "restored_to": {"version": 2, "content": "..."},
  "audit_id": 110,
  "new_version": 4
}
```

**错误**：`403 restore requires admin`。

---

## 可见性 + distill 治理

### `POST /v1/visibility/check`

这段文本会不会落到共享 tier；如果不会，是什么挡住了它。这是给自带 LLM 的调用者
用的反馈闭环：想发布一段抽象的 agent 先问 —— "这看起来像私有内容吗，是哪个信号
触发的？" —— 然后反复改写直到通过。确定性，且不会泄露任何已存事实：这段文本
属于调用者。

**Body**：`text`（必需）、`kind`、`user`、`user_id`。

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

**错误**：`400 text is required`。

---

### `POST /v1/visibility/abstract`

为一条私有笔记提出一个可分享的抽象版本。**仅 admin** —— 它消耗运营者的 LLM
key。该提案在返回前会由守护写入路径的同一套规则判定，所以返回的要么是一段能
通过的文本，要么是拒绝。LLM 提议，规则裁决。

**Body**：`text`（必需）。Header `X-Astor-Agent` 标识调用方 agent。

**Response 200** —— `abstract_to_shareable()` 的返回值，handler 会去掉
`signals` 并补上两个调用方字段：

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

任何拒绝情况下 `shareable` 为 `false`（`text` 为空，`reason` 说明原因）：没有
配置 provider、provider 调用失败、提案太短、提案未落在原笔记的用词上、或提案
仍被判为私有。`signals` 只在「仍读作私有」这一种拒绝里被填充，且 handler 会把它
从响应里删掉。

**错误**：`400 text is required`、`403 abstract requires admin`、
`503 astor_init_acl required`。

---

### `POST /v1/admin/user/<user_id>/toggle_distill`  *(v1.16.30)*

admin 为某个用户启用/禁用 `distill_opt_in`。当用户 `distill_opt_in=1` 时，他们
可以对自己的**自己的**事实调用 `/v1/fact/{id}/distill_auto`，把方法/流程模式
抽取到 commons。

**Body**：`allow_distill`（bool，必需）。

**Response 200**

```json
{"user_id": "alice", "distill_opt_in": 1}
```

**错误**：`400 allow_distill_must_be_bool`、`403 admin_only`、
`404 user_not_found`、`500 toggle_failed`、`503 astor_init_acl required`。

---

## Episodes (`/v1/episode/*`)

Episodes 存储原始对话文本以及由它派生出的 fact ids。

### `POST /v1/episode`

**Body**

| 字段 | 必需 | 默认 |
|---|---|---|
| `raw_text` | 是 | — |
| `text` | 否 | — |
| `tier` | 否 | `public` |
| `user_id` | 否 | — |
| `session_id` | 否 | — |
| `entities` | 否 | — |
| `derived_fact_ids` | 否 | — |

**Response 201**

```json
{"episode_id": 77, "tier": "public", "raw_text_len": 1234}
```

**错误**：`400 raw_text required`。

---
### `GET /v1/episode/<id>`

**Query**：`tier`（默认 `public`）、`user_id`。

**Response 200** —— episode 行，原样来自 `read_episode()`：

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

`derived_fact_ids` 和 `entities_json` 是已解析的 JSON 数组，不是字符串。

**错误**：`404 episode not found`。

---

### `GET /v1/episode/list`

**Query**

| 参数 | 默认 |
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

**Query**：`tier`（默认 `public`）、`user_id`。

**Response 200**

```json
{"count": 1, "fact_id": 359, "episodes": [{"...": "..."}]}
```

---

### `POST /v1/episode/link`

**Body**：`episode_id`（int，必需）、`fact_id`（int，必需）、
`tier`（默认 `public`）、`user_id`。

**Response 200**

```json
{"ok": true, "episode_id": 77, "fact_id": 359}
```

**错误**：`400 episode_id and fact_id required (int)`。

---

## Skills (`/v1/skill/*`)

### `GET /v1/skill`

**Query**：`tag`。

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

**错误**：`404 skill not found`。

---

### `POST /v1/skill/<name>/invoke`

**Body**：`tier`（默认 `public`）、`context`、`user_id`。

**Response 200** —— skill 自身返回的 dict。`Skill.invoke()` 总会补上 `ok`
（默认 `true`）、`skill`（skill 名）和 `elapsed_ms`；若 skill 抛异常，则返回
`{"ok": false, "skill": ..., "error": "<Type>: <msg>", "elapsed_ms": ...}`。
内置 skill 的返回字段：

| Skill | 字段 |
|---|---|
| `coref_resolve` | `original`、`resolved`、`changed`、`resolutions[{pronoun, replaced_with, position, lang}]`、`antecedents_used`、`window` |
| `path_score` | `direct`、`path`、`boost`、`chain`、`depth_used` |
| `bitemporal_invalidate` | `ok`、`fact_id`、`valid_until`、`invalidated_by`、`reason`（或 `ok: false, error`） |
| `episode_link` | `ok`、`episode_id`、`fact_id`（或 `ok: false, error`） |

未知的 skill 名返回 `{"ok": false, "error": "skill not found: <name>"}`（没有
`skill` / `elapsed_ms`），状态码 **400**。任何 `ok: false` 的结果都是 400，所以
判断成功要看 `ok`，不能只看 HTTP 状态码。

---

### `POST /v1/skill/chain`

**Body**：`skills`（非空列表，必需）、`tier`（默认 `public`）、
`context`、`stop_on_error`（默认 `false`）、`user_id`。

**Response 200**

```json
{
  "count": 3,
  "ok_count": 2,
  "results": [{"skill": "a", "ok": true, "...": "..."}]
}
```

**错误**：`400 body.skills must be a non-empty list`。

---

### `POST /v1/skill/recommend`

为某个任务推荐 skills，以及支撑该推荐的事实和成功模式。

**Body**：`task`（必需）、`platform`（默认 `muse`）、`chat_id`（默认 `''`）、
`tier`（默认 `public`）、`user_id`。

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

**错误**：`400 task required`。

---

## 双时态 (Bitemporal)

事实带有一个有效期窗口。让一条事实失效会设置 `valid_until=NOW` 和
`invalidated_by=<replacement>`；随后召回可以在不删除该行的情况下排除它。

### `POST /v1/bitemporal/invalidate`

**Body**：`fact_id`（int，必需）、`replaced_by_fact_id`、`tier`、`reason`。

**Response 200** ——

```json
{"ok": true, "fact_id": 42, "valid_until": "2026-12-01T10:00:00", "invalidated_by": null, "reason": "superseded"}
```

幂等：对已失效的事实再次调用，返回同样的字段，但 `reason` 为
`"already_invalid"`，`valid_until` 保持原来的值。`ok: false`（带一个 `error`
字符串，例如 `fact 42 not found or tombstoned`）返回的状态码是 **400**，不是
200。

**错误**：`400 fact_id required (int)`。

---

### `GET /v1/bitemporal/lifecycle/<fact_id>`

返回一条事实的完整时间生命周期。

**Query**：`tier`、`user_id`。

**Response 200** ——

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

`content_preview` 截断到 120 个字符。`lifetime_seconds` 是 `valid_until`（或
`tombstoned_at`）减去 `valid_from`（或 `created_at`）；两端都能解析为 ISO 时间戳
时才有值，否则为 `null`。`is_active` 即 `valid_until IS NULL AND NOT tombstoned`。

**错误**：`404 fact not found`。

---

### `POST /v1/bitemporal/active`

排除已失效事实的召回查询。

**Body**：`query`（必需）、`tier`、`user_id`、`namespace`、`top_k`。

**Response 200**

```json
{"count": 3, "facts": [{"...": "..."}], "query": "..."}
```

**错误**：`400 query required`。

---

### `POST /v1/bitemporal/cascade_forget`

级联遗忘：打 tombstone + 移除图边 + 清理实体引用。

**Body**：`fact_id`（int，必需）、`tier`、`user_id`。

**Response 200** ——

```json
{"ok": true, "fact_id": 42, "graph_edges": 3, "entities_cleaned": 2}
```

`graph_edges` 是删除的 `conversation_graph` 行数（该表不存在时为 0），
`entities_cleaned` 是被改写 `entities_json` 的其他事实数。若该事实已经打了
tombstone，返回的是 `{"ok": true, "fact_id": 42, "note": "already tombstoned"}`
——没有计数字段。`ok: false`（例如 `fact 42 not found`）的状态码是 **400**。

**错误**：`400 fact_id required (int)`、`403 cross_user_forbidden`。

---

## Chat chunks (`/v1/chat/*`)

### `POST /v1/chat/ingest`  *(v1.16.66 Ship P24 #1)*

摄入一段原始对话 chunk。

**Body**

| 字段 | 必需 | 默认 |
|---|---|---|
| `namespace` | 是 | — 例如 `private:<user>` 或 `public:lobby` |
| `agent_id` | 是 | — |
| `window_id` | 是 | — 父对话窗口的 UUID |
| `turns` | 是 | — 非空 `list[{role, content}]` |
| `role` | 否 | `mixed`（`user`\|`assistant`\|`mixed`\|`system`） |
| `source` | 否 | `chat_session` |
| `prefix` | 否 | `''` —— 预先算好的 LLM 上下文前缀 |

**Response 200**

```json
{"event_id": 991, "indexed": true, "status": "ok"}
```

索引失败时 chunk 仍会被存储：
`{"event_id", "indexed": false, "index_error": "...", "status": "..."}`。

**错误**：`400 missing_required_fields`、`400 turns_must_be_nonempty_list`、
`403 cross_user_forbidden`、`500 chunk_insert_failed`、`503 bus_unavailable`。

---

### `POST /v1/chat/recall`

上下文感知的 chunk 检索。

**Body**：`query`（必需）、`namespace`（必需）、`user_id`、`top_k`
（默认 5）、`max_age_days`、`include_turns`（默认 `true`）。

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

**错误**：`400 missing_required_fields`、`400 bad_max_age_days`、
`500 recall_failed`、`503 embed_unavailable`。

---

### `POST /v1/chat/cluster/rebuild`  *(v1.16.68 Ship B #2)*

从 `chat_chunks` 重建 `cluster_summary` 表：读取 `chat_chunk_embeddings`，按时间
间隔分组，对成员多于一个的每个簇调用 LLM 生成两句摘要，并持久化。

**Body**：`namespace`（必需）、`user_id`、`gap_minutes`（默认 30）、
`max_clusters`（默认 100，安全上限）。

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

**错误**：`400 namespace_required`、`500 build_clusters_failed`。

---

### `POST /v1/chat/cluster/recall`

对簇摘要做稠密搜索。

**Body**：`namespace`（必需）、`query`（必需）、`user_id`、`top_k`
（默认 5）、`max_age_days`。

**Response 200**

```json
{"results": [{"...": "..."}], "count": 2, "namespace": "public:lobby"}
```

每条结果都带 `member_event_ids`，所以当某个簇看起来有希望时调用者可以拉取原始
chunk（多跳导航）。

**错误**：`400 namespace_and_query_required`、`500 cluster_search_failed`、
`503 embed_unavailable`。

---

## 结构化召回面

### `GET /v1/mental_model`  *(Ship P1.1, v1.15.36)*

Hindsight 式的固定问题答案表。读取是**直接 DB 查找** —— 无 LLM、无向量搜索。
tier + `user_id` 过滤方式与 `/v1/read` 相同。

**Query**：`question`（精确的问题）、`tier`（默认 `public`）、`user_id`。

**Response 200**

```json
{
  "found": true,
  "tier": "public",
  "mental_model": {"fact_id": 1, "question": "...", "answer": "...", "confidence": 0.9}
}
```

**Response 404** —— `{"found": false, "question": "...", "tier": "public"}`。

**错误**：`403 permission_denied`、`500 bus_init_failed`、
`500 mental_model_op_failed`、`500 mental_model_module_missing`。

---

### `GET /v1/mental_model/list`

**Query**：`tier`（默认 `public`）、`user_id`。

**Response 200**

```json
{"tier": "public", "mental_models": [], "enabled": true}
```

错误集合与 `/v1/mental_model` 相同。

---

### `GET /v1/knowledge_page`  *(Ship P3.1, v1.15.39)*

**Query**：`slug`（必需）、`tier`（默认 `public`）、`user_id`。

**Response 200**

```json
{
  "found": true,
  "page": {"slug": "x", "title": "...", "body": "...", "parent_fact_ids": []},
  "linked_facts": []
}
```

knowledge-page 模块被禁用时：`{"enabled": false}`。
未找到：`{"found": false, "slug": "x", "tier": "public"}`（404）。

**错误**：`400 slug query param required`、`403 acl_denied`、
`500 knowledge_page_failed`、`500 knowledge_pages_module_missing`。

---

### `GET /v1/knowledge_page/list`

**Query**：`tier`（默认 `public`）、`user_id`。
（v1.15.51 A2 修复：`source` tier 绕过 `user_id` 过滤。）

**Response 200**

```json
{"enabled": true, "tier": "public", "count": 4, "pages": []}
```

**错误**：`403 acl_denied`、`500 list_kp_failed`、
`500 knowledge_pages_module_missing`。

---

### `POST /v1/knowledge_page/upsert`

**Body**：`slug`（必需）、`title`（必需）、`body`、`tier`
（默认 `public`）、`user_id`、`parent_fact_ids`、`confidence`。

**Response 200**

```json
{"ok": true, "fact_id": 4321, "slug": "x", "parent_fact_ids": [1, 2]}
```

**错误**：`400 slug and title required`、`403 acl_denied`、
`500 kp_upsert_failed`、`500 knowledge_pages_module_missing`。

---

### `GET /v1/graph_recall`  *(Ship P1.2, v1.15.37)*

通过 `json_each` 在 `memory_canonical.entities_json` 上做纯 SQL 实体召回。
对 `entity.value` 做大小写不敏感的子串匹配。

**Query**：`entity`（必需）、`tier`（默认 `public`）、`user_id`、
`entity_types`（默认 `''`）、`top_k`（默认 20）。

**Response 200**

```json
{"entity": "Hermes", "tier": "public", "count": 3, "edges": [], "facts": []}
```

**错误**：`400 entity query param required`、`403 acl_denied`、
`500 graph_recall_failed`、`500 graph_recall_module_missing`。

---
### `GET /v1/graph_recall/entities`

按事实数列出 top 实体（在 `json_extract` 上做纯 SQL `GROUP BY`）。

**Query**：`tier`（默认 `public`）、`entity_type`、`limit`（默认 50）。

**Response 200**

```json
{"tier": "public", "entity_type": "person", "limit": 50, "entities": []}
```

**错误**：`403 acl_denied`、`500 list_entities_failed`、
`500 graph_recall_module_missing`。

---

### `POST /v1/consult`

显式的 success/failure/lesson 查找。绕过 consult-default 闸门（总是触发
meta-recall + lessons），并**跳过重量级向量召回路径**。

工作流：agent 遇到问题 → 用障碍内容调用 `/v1/consult` → astor 返回 top
success_pattern + failure_pattern + lesson 命中 → agent 阅读以前什么有效、什么
失败过、学到了什么。

**Body**：`query`（必需）、`user`（默认 `admin`）、`tier`（默认 `public`）、
`top_k`（默认 2 —— **每种 kind**）。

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

**错误**：`400 query required`、`500 consult_internal_error`。

---

### `POST /v1/precedent`

为一个刚刚失败的操作查找先例。

**Body**

| 字段 | 必需 | 默认 | 说明 |
|---|---|---|---|
| `operation` | 否 | `''` | agent 当时想做什么 |
| `error` | 否 | `''` | 失败文本 |
| `tool` | 否 | `''` | 失败的工具 |
| `query` | 否 | — | 原样使用，替代上面三个字段 |
| `user_id` | 否 | — | 读谁的私有 tier |
| `user` | 否 | — | 调用者 |
| `limit` | 否 | 5 | 最大命中数 |
| `kinds` | 否 | — | 列表或逗号分隔字符串 |
| `min_similarity` | 否 | 0.87 | 丢弃更弱的匹配 |
| `peer_fanout` | 否 | 节点默认 | 本地为空时询问 peer 网络 |

**Response 200** —— `find_precedent()` 的返回值：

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

`found: false` 是一个真实的答案——目前对这个失败一无所知。提前返回的分支
（query 为空、没有命中的 kind、没有候选）不会带 `kinds` 和 `peer`；embedding
失败的分支会多一个 `"error": "embedding_failed"`。本地命中的行有 `fact_id`、
`kind`、`similarity`（保留 4 位小数）、`tier`、`content`、`policy_model`。来自
peer 网络的行则是 `fact_id`、`kind`、`peer_relevance`、`tier: "peer_public"`、
`content`、`source: "peer:<id>"`，以及本地重新打分的 `similarity` 和
`policy_model`。

**`policy_model`**（v1.17.117）是写入方通过 `/v1/write` 声明的值；写入方从未
声明时为 `null`——该字段绝不编造出处。在一个模型上记下的做法不会免费迁移到
另一个模型，所以跨模型复用前人经验时应该先看这个字段。

**错误**：`500 precedent_failed`。

---

### `POST /v1/experience`

插入一条新的 experience（OpenClaw 自改进模式）。

**Body**

| 字段 | 必需 | 默认 | 说明 |
|---|---|---|---|
| `text` / `action_summary` | 是（二者之一） | — | 尝试了什么 |
| `outcome` | 否 | `neutral` | `success` \| `partial` \| `failure` \| `neutral` |
| `reflection` | 否 | `''` | 为什么成功 / 失败 |
| `next_step_hint` | 否 | `''` | 下次该怎么做 |
| `trigger_keywords` | 否 | — | 列表，用于检索匹配 |
| `trigger_fact_ids` | 否 | — | int 列表 |
| `context` | 否 | `''` | 自由文本 |
| `user` / `actor` | 否 | `admin` | 调用者 |
| `tier` | 否 | `private_<actor>` | `public` \| `source` \| `private_<user>` |
| `source_session_id` | 否 | — | |
| `importance` | 否 | 0.7（遇到 pushback 时 0.85） | float |
| `kind` | 否 | — | 事实种类 |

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

遇到重复时，`deduped: true` 且 `occurrence_count` 递增，而不是新建一行。

**错误**：`400 text required`、`500 experience_insert_failed`。

---

### `POST /v1/experience/match`

按查询匹配 experiences（混合 keyword + embedding）。

**Body**：`query`（必需）、`user`（默认 `admin`）、`tier`、`top_k`
（默认 5）、`outcome`（可选过滤）。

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

**错误**：`400 query required`、`500 experience_match_failed`。

---

## Peer 网络 (`/v1/peer/*`)

PPS（Peer Public Search）是一个独立的、opt-in 的协议，叠加在标准
`/v1/read` + `/v1/write` API 之上。完整威胁模型 + 设计理由见
[`docs/peer-network.md`](peer-network.md)。

所有 PPS 端点都以 admin 身份运行（server actor `admin:admin`）。
`/v1/peer/public_search` 上强制每 peer 限流（默认 1000 req / 24h）；
admin 端点不限流。

### 身份 + 发现

| Method | Path | 说明 |
|---|---|---|
| GET | `/v1/peer/identity` | 本节点的公开身份：`peer_id`、`public_key`、`x25519_public_key`、`first_run_ts`、`friend_code`。有意公开。永不返回私钥、本地路径、tier 布局或任何事实。`503 identity_unavailable` |
| GET | `/v1/peer/lookup?url=` | 按 URL 查询**远端**节点的公开身份。该查询在运营者机器上运行（浏览器因 CORS 无法访问远端 origin，且运营者的凭据不能传到一个他无法控制的主机）。返回 `{peer_id, public_key, endpoint}`。不存任何东西。`400 url_required`, `502 lookup_failed` |
| GET | `/v1/identity` | dashboard 用的别名面 —— 见 [Identity](#get-v1identity) |

### Peer 表

| Method | Path | Body / query | 响应 | 错误 |
|---|---|---|---|---|
| GET | `/v1/peer/list` | query `kind`（`friend`\|`blacklist`\|`whitelist`\|`pending`）、`min_trust` | `{peers: [{peer_id, alias, kind, trust, endpoint, has_pubkey, allow_search, added_at, updated_at, metadata_keys}], count}` | — |
| POST | `/v1/peer/add` | `{peer_id (req), alias?, trust?=60, pubkey?, endpoint?, kind?='friend'}` | `{ok, peer_id, kind, trust}` | `400 invalid_peer_id`, `400 trust_out_of_range`, `400 add_failed` |
| POST | `/v1/peer/<peer_id>/trust` | `{trust: 0-100}` | `{ok, peer_id, trust, kind}` | `400 invalid_trust`, `400 trust_out_of_range`, `404 unknown_peer` |
| POST | `/v1/peer/<peer_id>/allow-search` | `{allow: bool = true}` | `{ok, peer_id, allow_search}` | `404 unknown_peer` |
| POST | `/v1/peer/<peer_id>/outbound-search` | `{enabled: bool = true}` | `{ok, peer_id, outbound_search}` | `404 unknown_peer` |
| POST | `/v1/peer/<peer_id>/endpoints` | `{endpoints: [...]}` | `{ok, peer_id, endpoints}` | `400 endpoints_required`, `404 unknown_peer` |
| POST | `/v1/peer/<peer_id>/blacklist` | `{reason?}` | `{ok, peer_id, kind, reason}` | — |
| POST | `/v1/peer/<peer_id>/unblacklist` | — | `{ok, peer_id, kind}`（恢复为 friend，trust=30） | — |
| DELETE | `/v1/peer/<peer_id>` | — | `{ok, peer_id}` | — |
| POST | `/v1/peer/<peer_id>/test` | `{mode}` | 诊断：address → connection → signature → authorization，报告停在哪一步 | `400 bad_mode`, `403 admin_only`, `500 test_failed` |

`allow_search` 是**入站**（"那个 peer 可以搜索我"）；`outbound_search` 是镜像
（"我可以搜索那个 peer"）。两者互相独立。

`/test` 使用的地址来自 peer 行，绝不来自请求 —— 没有"连接到这个 URL"这种输入。

### 好友请求 (v1.16.83)

| Method | Path | Body / query | 响应 | 错误 |
|---|---|---|---|---|
| POST | `/v1/peer/friend-request` | `{peer_id (req), endpoint (req), alias?, note?, trust?=60}` | `{ok, peer_id, sent, status}` | `400 invalid_peer_id`, `400 missing_endpoint`, `400 add_failed`, `502 delivery_failed` |
| GET | `/v1/peer/friend-requests` | query `status` = `pending`（默认）\| `all` | `{requests: [...]}` | — |
| POST | `/v1/peer/friend-requests/<request_id>/resolve` | `{accept: bool = false, trust: 60, alias?}` | `{ok, request_id, status, peer_id, friend}` | `400` |

发送时 `endpoint` 是必需的：没有它就无处投递请求，而一个没有 endpoint 的 peer
行只是本地声明，对方节点永远看不到。接受时会创建 `peer_relationships` 行，绑定
到该请求验证时所用的公钥。

### Rekey

| Method | Path | 响应 | 错误 |
|---|---|---|---|
| GET | `/v1/peer/rekey/pending` | `{count, results}` | — |
| POST | `/v1/peer/rekey/<rid>/accept` | rekey 结果 | `400`, `404 rekey_not_found` |
| POST | `/v1/peer/rekey/<rid>/reject` | rekey 结果（body `reason`，默认 `''`） | `400`, `404 rekey_not_found_or_not_pending` |

### 搜索 + 召回

| Method | Path | Query / body | 响应 | 错误 |
|---|---|---|---|---|
| GET | `/v1/peer/public_search` | query `req`（base64 签名请求） | 来自 public tier 的签名 PPS 搜索结果（最多 20 条） | `400 missing_req`, `400 bad_req_encoding` |
| GET | `/v1/peer/search` | query `q`（req）、`topic`、`limit`（1..20，默认 10） | `{results, count, targets, per_peer}` —— server 作为客户端跨本地 `trust>=50` 的好友搜索 | `400 q_required`, `503 no_local_identity` |
| GET | `/v1/peer/recall` | query `q`（req）、`topic`、`topic_min_weight`（0.5）、`tier`、`user`、`user_id`、`limit`（5） | `{mode, local_count, peer_count, results, peer_results, per_peer, local_error, hint?}` —— 先本地召回，为空时扇出 | `400 q_required` |
| POST | `/v1/peer/adopt` | `{source_peer_id (req), tier? ('source'\|'public'), facts: [{fact_id?, content (req), kind?, tags?, importance?}]}` | `{ok, tier, source_peer_id, adopted_at, written, count, skipped, peer_trust_after_adopt}` | `400 source_peer_id_required`, `400 facts_required`, `400 invalid_tier` |
| POST | `/v1/peer/recv` | `{msg_type (req), msg (req)}` | `{received, msg_type, action, ...}` —— 签名的入站 peer 消息 | `400 missing msg_type or msg`, `400 invalid sender_peer_id`, `400 unknown msg_type`, `500 recv_failed` |

Adoption 会跑完整的 event → candidate → promote 流水线，所以嵌入会自动计算。
每条被采纳的事实都会打上 `metadata.adopted_via='peer:search'` + 原始 `fact_id` +
`source_peer_id` 以便追溯。

`/v1/peer/public_search` 要求请求体中带 ed25519 签名 —— 线路格式见
`docs/peer-network.md`。

### Fanout + 开放搜索开关

| Method | Path | Body / query | 响应 | 错误 |
|---|---|---|---|---|
| GET | `/v1/peer/fanout` | — | fanout 状态（是否启用 + 实际是否触发过，以及没触发的原因） | — |
| POST | `/v1/peer/fanout` | `{enabled: bool}` | `{ok, ...}` | `400 enabled_required` |
| GET | `/v1/peer/open-search` | — | `{open, open_to, note}` | — |
| POST | `/v1/peer/open-search` | `{allow: bool = true, peer_id: "astor:<hex>" \| "*", note?}` | `{ok, allow, peer_id, open_to}` | — |

`peer_id: "*"` 把 public tier 开放给每一个通过签名验证的 peer；指定单个 peer
则只邀请那个节点。不会向 peer 表写任何东西 —— 查询并不会让某人成为好友。

本地命中时 fanout 零成本；未命中时它可能花最多 10s 询问 peers（每个 peer 3s）。
一个开着但从不触发的开关与一个关着的开关无法区分，所以 GET 会报告它是否触发过。

### 限流、健康、隔离、审计

| Method | Path | Body / query | 响应 | 错误 |
|---|---|---|---|---|
| GET | `/v1/peer/rate-limit` | query `peer_id`、`all` | `{summary, peers}` | `400 peer_id_required` |
| POST | `/v1/peer/rate-limit/reset` | `{peer_id}` | `{ok, peer_id, cleared_count}` | `400 peer_id_required` |
| POST | `/v1/peer/rate-limit/rebuild` | — | `{ok, rebuilt_count}` —— 从最近 24h 的审计日志重新推导桶 | — |
| GET | `/v1/peer/health` | query `peer_id`、`all` | `{count, peers, by_health}` | `400 peer_id_required` |
| GET | `/v1/peer/audit` | query `peer_id`、`action`、`since`、`until`、`limit`（50） | `{peer_id, count, results}` | `400 peer_id_required` |
| POST | `/v1/peer/quarantine` | `{peer_id, reason}` | `{ok, peer_id, kind, trust, quarantine_reason, hint}` | `400 peer_id_required`, `404 peer_not_found` |
| POST | `/v1/peer/unquarantine` | `{peer_id, restore_trust: true}` | `{ok, peer_id, kind, trust, restored}` | `400 peer_id_required`, `404 peer_not_found` |
| GET | `/v1/peer/quarantine/list` | — | `{count, peers}` | — |

---

## Bindings + API keys (`/v1/binding/*`)

### `POST /v1/binding/platform`

注册一个聊天平台。

**Body**：`platform_id`（必需）、`platform_kind`、`account_id`、
`account_token`、`base_url`。

**Response 201** —— `{"ok": true, "platform_id": "...", "platform_kind": "..."}`。
失败：`{"ok": true, "error": "..."}`（500）。

**错误**：`400 platform_id required`。

---

### `POST /v1/binding/user`

在 `user_meta` 中注册或更新一个用户。

**Body**：`user_id`（必需）、`role`、`subscription_plan`、`display_name`、
`real_name`、`short_alias`、`timezone`、`tz_offset_hours`、`default_tier`、
`trusted_agent`。

**Response 201** —— `{"ok": true, "user_id": "...", "role": "...", "plan": "..."}`。

**错误**：`400 user_id required`、`403 privilege_not_assignable`（非 admin 不能
授予 admin 角色）、`500`。

---

### `POST /v1/binding/bind`

把一对 `(platform_id, chat_id)` 绑定到一个 `user_id`。

**Body**：`platform_id`（必需）、`chat_id`（必需）、`user_id`（必需）、
`scope`、`role_inherit`。

**Response 201**

```json
{"ok": true, "binding_id": 12, "platform_id": "discord", "chat_id": "...",
 "user_id": "alice", "role_inherit": true}
```

**错误**：`400 platform_id, chat_id, user_id required`。

---

### `GET /v1/binding/lookup`

把一个聊天解析到用户。

**Query**：`platform_id`（或 `platform`）、`chat_id` —— 两者都必需。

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

**Response 404** —— `{"found": false, "platform_id", "chat_id", "note"}`。

**错误**：`400 platform_id and chat_id required`（返回 `{error, usage, note}`）、
`500`。

---

### `POST /v1/binding/api-key`

为一个用户签发 API key。**明文只返回一次。**

**Body**：`user_id`（必需）、`label`、`platform`、`chat_id`、`scope`、
`expires_at`、`user`。

**Response 201** —— 签发出的 key 对象，包含明文 secret。

**错误**：`400 user_id required`、`400 invalid_request`。

---

### `GET /v1/binding/api-key/list`

**Query**：`user_id`、`include_revoked`。

**Response 200** —— `{"keys": [...]}`。永不返回 secret —— 只有 `key_id` 和指纹。

---

### `POST /v1/binding/api-key/revoke`

**Body**：`key_id`（必需）、`user`。

**Response 200** —— `{"ok": true, "key_id": "..."}`。

**错误**：`400 key_id required`、`404 unknown or already revoked key_id`。

---

### `GET /v1/binding/list`

运营者视角的所有活跃绑定。

**Response 200**

```json
{
  "count": 14,
  "bindings": [{"...": "..."}],
  "self_user_id": "admin",
  "self_distill_opt_in": 1
}
```

**错误**：`500`。

---

## Grants（跨用户私有访问）

`user` 角色可以授权另一个主体读 / 写自己的私有 tier。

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

`scope` 为 `read` \| `write` \| `admin`。当调用者是 `user` 角色时 `grantor` 默认为
调用者自己 —— 用户只能授权访问**自己的**私有数据。

**Response 200**

```json
{"grant_id": 5, "grantor": "alice", "grantee": "admin:admin", "scope": "read", "expires_at": null}
```

**错误**：`400 missing grantor/grantee`、`400 invalid_grant`、`403 forbidden`。

---

### `POST /v1/grant/revoke`

**Body**：`grant_id`（必需）。调用者必须拥有该 grant（即是 grantor）。

**Response 200** —— `{"ok": true, "grant_id": 5}`。

**错误**：`400 missing grant_id`、`403 forbidden`、`404 grant_not_found`。

---

### `GET /v1/grant/list`

按调用者角色列出 grants：admin 看到全部，用户看到自己发出的 grants。

**Query**：`include_revoked`（默认 `'false'`）。

**Response 200** —— `{"grants": [...], "count": 2}`。

---

## Auto-link (v1.2.3 — 2026-08-16)

Zettelkasten 式的溯源边插入（A-MEM 模式）。每次 `POST /v1/write`（以及
source-mirror 路径）成功后，server 会对新事实跑一遍 auto-link：计算嵌入、扫描
同一 tier 中同 `kind` 的最多 200 条已有事实、并给任何 cosine > 0.85 的事实加上
双向溯源边。

**审计安全**：绝不改写已有事实 —— 只往溯源图里加边。

### 工作方式（每次写入）

1. 新事实 N 被 promote。嵌入已由 `nest.store` 算好。
2. server 扫描 `nest.search(embedding, limit=200)` 找已有事实。
3. 过滤：同 `kind` + cosine > 0.85 + 排除自身。
4. 对每个匹配 M_i，双向追加边：
   - `M_i.parent_fact_ids` += `[N]`
   - `N.parent_fact_ids` += `[M_i]`
   - 两行都得到 `provenance_kind='auto_link'` + `provenance_agent='nest.auto_link'`。
5. 每次运行写一行审计（event=‘auto_link’），带 `linked_to` 列表。

**默认阈值**：0.85。**每条事实最大链接数**：5。**失败模式**：
auto-link 异常会被捕获并记录到 stderr；写入无论如何都成功。

### 查询 auto-link 边

使用现有的溯源端点 —— 它们现在会呈现 auto-link 边：

```bash
# Get all ancestors (incl. auto-link) of fact 359
curl -X POST http://127.0.0.1:7803/v1/fact/359/provenance -H "Content-Type: application/json" -d '{"tier": "public"}' | jq

# Get all descendants (incl. auto-link) of fact 359
curl -X POST http://127.0.0.1:7803/v1/fact/359/lineage -H "Content-Type: application/json" -d '{"tier": "public"}' | jq
```

渲染出的 `provenance_kind` 字段告诉你一条边是 `auto_link`（cosine 匹配）、
`extracted`（规则驱动）还是 `merged`（reflection）。

### 回填已有事实

一次性为已有事实之间补边：

```bash
am auto-link backfill --tier public --limit 500 --cosine-threshold 0.85
```

这会处理 public tier 中最近 500 条未 tombstone 的事实，并对每条跑 auto-link。
幂等 —— 重跑会发现 0 条新边，因为已有的 parent_fact_ids 里已经包含这些发现。

### CLI 标志

```bash
am auto-link backfill [--tier=public] [--user-id=...] [--limit=N]
                     [--cosine-threshold=0.85] [--max-links-per-fact=5]
```

### 性能

- **每次写入**：+1 次 nest.search（200 候选）+ 最多 5 对 UPDATE。
  给一次写入增加约 50-200ms。
- **回填**：limit 内每条事实 O(N)。每周 cron：
  `am auto-link backfill --tier=public --limit=500`，每周日 04:00 UTC。

### 何时禁用

如果想让每次写入零 auto-link 开销，把阈值调高（> 0.95），或在回填时传
`--max-links-per-fact=0`（一次性禁用）。v1.2.3 中写入路径的 auto-link 是无条件
执行的。

---

## 级联写入队列  *(v1.2.0 — 2026-08-16)*

为失败的嵌入写入准备的持久化队列。当 `promote_candidate` 内部的 `nest.store()`
失败时（例如嵌入模型 OOM、fastembed import 错误、LanceDB 不可用），事实 +
内容 + tier + user_id 会被排进这里等待重放。没有它的话，这条事实会永远没有
嵌入，召回对它永远返回空。模式来自 EverOS 的 `md_change_state`（针对 astor 的
纯 SQLite 栈做了简化）。

### `POST /v1/cascade/replay`  *(v1.2.0)*

排空待处理的 cascade 行。**仅 first_admin** —— 这是破坏性操作（可能一次写入
多个 nest DB）。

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

**行状态机**：`pending → succeeded`（重试时嵌入成功）或 `pending → failed`
（在 `max_attempts` 次重试后仍然失败；行保留供事后分析，由
`am cascade purge` 清理）。失败但未达到 max_attempts 的 pending 行会保持
`pending`，等待下一轮 replay。

**错误**：`403 cascade_replay requires admin`。

### `GET /v1/cascade/stats`  *(v1.2.0)*

聚合统计：按状态计数 + last_attempt_at。

**Response 200**

```json
{
  "pending": 3,
  "succeeded": 42,
  "failed": 1,
  "last_attempt_at": "2026-08-16T10:15:42.123Z"
}
```

### CLI 等价命令

```bash
# Same as POST /v1/cascade/replay
am cascade replay [--limit=N] [--max-attempts=N]

# Same as GET /v1/cascade/stats
am cascade stats

# Delete old rows (default: succeeded older than 7 days)
am cascade purge [--status=succeeded|failed|pending] [--older-than-days=N]
```

### 何时 replay

- server 重启后（之前崩溃遗留的 pending 行）
- 修好底层原因之后（例如嵌入模型 OOM 已解决）
- 通过 cron：`am cascade replay --limit=50` 每天 03:30 MDT 排空夜里积压
  （需单独设置 —— v1.2.0 不会自动运行）

### 会路由到队列的失败模式

| 失败 | 路由？ | 原因 |
|---|---|---|
| 嵌入模型未加载（懒加载首次失败） | ✓ | 瞬时 —— 下次 replay 重试 |
| 批量嵌入时 OOM | ✓ | 瞬时 —— 内存释放后重试 |
| SQLite 磁盘满 / I/O 错误 | ✓ | 瞬时 —— 磁盘释放后重试一次 |
| fastembed / numpy 版本不匹配 | ✓（谨慎） | 可能成功也可能失败；`max_attempts` 防止死循环 |
| ACL 权限被拒 | ✗ | 调用者看到 403 —— 层次不对 |
| Schema 损坏 | ✗ | 响亮失败 + 审计行，需手工修复 |
| Schema 版本不匹配 | ✗ | 响亮失败 —— server 必须迁移 |

---

## 生命周期：dedup + merge

### `POST /v1/merge/find`  *(opt3-6)*

用 cosine 相似度 + 可选 LLM 裁判找出候选重复事实组。仅 `first_admin`
（矩阵决策 —— merge 是破坏性操作）。

**Body**

| 字段 | 必需 | 默认 | 说明 |
|---|---|---|---|
| `tier` | 否 | `public` | 搜索范围 |
| `user_id` | private 时 | — | 过滤到某个用户 |
| `user` | 否 | `admin` | 调用者 |
| `threshold` | 否 | 0.92 | Cosine 相似度阈值 |
| `top_k` | 否 | 50 | 最多考虑的候选数 |
| `use_llm` | 否 | `true` | 用 LLM 裁判确认重复（区分近似改写） |
| `max_groups` | 否 | 100 | 最多返回的组数 |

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

`groups` 是精简的 —— 剥离了嵌入向量。用返回的 `group_id` + `losers` 为
`/v1/merge/apply` 构造 merge 列表。

**错误**：`403 merge requires admin`。

---

### `POST /v1/merge/apply`  *(opt3-6)*

应用一份已审阅的 merge 列表。仅 `first_admin`。每个条目选出一个 winner，并列出
要折叠进去的 losers。每组向 `bus.audit_log` 写一行 `merge_apply`。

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

**错误**：`400 merges list required`、`403 merge requires admin`。

---

### `POST /v1/backfill_memory_class`  *(v1.15.49 S23)*

对已有行一次性回填 `memory_class`。逐 tier DB 迭代并调用
`AstorBus.backfill_memory_class(dry_run)`。仅 admin（它会写 bus）。幂等：回填后
再用 `dry_run=true` 重跑会返回零候选。

**Body**：`tier`（`public` \| `source` \| `private` \| `all`，默认 `all`）、
`dry_run`（默认 `true`）、`user_id`（仅 `tier='private'` 时）。

**Response 200**

```json
{"total_to_update": 812, "dry_run": true, "tiers": {"public": {"...": "..."}}}
```

**错误**：`400 user_id required`（`tier=private` 时）。

---

## Reflection + 失败闭环

### `POST /v1/reflection/run`  *(v1.2.2)*

运行 reflection 流水线。**仅 first_admin** —— 破坏性（可能一次改写很多行）。

**Body**（全部可选）：`tier`（默认 `public`）、`user_id`、
`min_size`（默认 2）、`max_clusters`（默认 50）、`kinds`（默认 `null` = 所有
kind）。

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

`merge_log` 每个被合并的簇一条；`preview` 是合并后内容截断到 200 个字符。没有
可合并的东西时，三个计数都是 `0`，`merge_log` 为空数组。

**流水线**（Select → Merge → Deprecate）：
1. **Select** —— 按 (kind, scope_type) 给事实分组；把共享 ≥3 个独特 token 的
   事实聚成簇（长度比 ≤ 2x 作为健全性检查）。
2. **Merge** —— 每个簇选出 winner（最高 importance，其次最近，其次最高
   confidence，其次最小 id）；用 `\n---\n` 连接各成员的不同内容来合成合并后的
   内容。
3. **Deprecate** —— 给所有 losers 打 tombstone（`tombstoned=1`）；每次弃用写一
   行带完整 `old_state` JSON 的审计。

**错误**：`403 reflection_run requires admin`。

**幂等性**：第二次运行返回 0 个簇（losers 已 tombstone，被 SQL 查询过滤掉）。
可以安全地每周通过 cron 调用。

**何时使用**

- **每周 cron**：`am reflection run --tier=public --max-clusters=200`，按周调度
  （常青；让 public tier 保持整洁）。
- **迁移后**：导入遗留数据后，每个 tier 跑一次以折叠近似重复。
- **按 tier 控制爆炸半径**：public、source、admin 分别跑。

**对检索的影响**

Losers 不会被删除；它们仍可通过 `/v1/fact/<id>/provenance` 查询以供审计，但会
从标准召回中消失（`/v1/read` 过滤 `tombstoned=0`）。需要的话之后可以用
`/v1/fact/<id>/restore` 恢复某个 loser。

---

### `POST /v1/failure_loop/run`  *(v1.16.23)*

闭环失败复盘，一次调用三步：

1. **SCAN** —— 找出最近的 failure/lesson 事实（`kind` 为
   `failure_pattern`/`lesson`，或 outcome 标签），最多 N 天内。
2. **EXTRACT** —— 对每个失败，用 `controller_select_scored` 在失败内容上给
   skills 排序；排名最高的 skill 名成为推荐。重复出现的失败（同一主题 ≥2 次
   命中）会被提升为 `success_pattern` 式的事实，供将来召回。
3. **SNAPSHOT** —— 向 `audit_log` 写一行循环前的 DB 快照（kind 计数 + 事实
   计数），以便糟糕的 reflection merge 可以回滚。

**Body**：`tier`（默认 `public`）、`user_id`、`days`（默认 7）、
`max_items`（默认 20）。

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

**错误**：`403 failure_loop requires admin`、`500 scan failed`。

---

## Stats、health + audit

### `GET /v1/health`

健康检查 + DB 状态。server 起来时**总是 200**。

三个存储，三个探针：bus（事实本身）、nest（它们的嵌入）和词法索引（BM25 用的
倒排索引）。词法那个是 `ok`、`missing` 或 `error`。如果它没了，sqlite 会原地
打开一个空库顶替，BM25 返回空，混合路径静默退化成纯向量 —— server 仍在服务，
所以 status 保持 `ok`，由 `degraded` 指出是哪个存储不行。重启也修不回索引，
所以让 status 变红只会招来重启风暴。

**未认证的调用者只得到 `{"status", "version"}`** —— 见
[认证与全局闸门](#认证与全局闸门)。

**Response 200**（已认证）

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

词法索引缺失时：

```json
{
  "status": "ok",
  "dbs": {"bus": "ok", "nest": "ok", "lex": "missing"},
  "degraded": ["lex"]
}
```

---

### `GET /v1/health/diagnose`

健康计数器的详细分解（嵌入失败 + 警告）。返回与
`scripts/astor_health_diagnose.py --summary` 相同的数据，但以 JSON 形式供
dashboard 使用。
v1.14.43（Ship C，ADR-0005）新增：
- `proxy_hijack_check` —— 检测 `HTTPS_PROXY` / `HTTP_PROXY` 被设为非 loopback 值
  （MemU doctor 模式）。
- `db_corruption_check` —— 在用户的 bus DB 上跑 `PRAGMA integrity_check` +
  `PRAGMA foreign_key_check`。
- `embedding_version_check` —— 验证预期的嵌入模型能加载，并报告其维度 + 名称。

**Query**：`user`（默认 `admin`）、`astor_dir`。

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

**错误**：`404 user_db_not_found`、`500 diagnosis_failed`。

---

### `GET /v1/dashboard`

由 `dashboard_data.build_dashboard_payload` 构建的聚合 dashboard 载荷：
hero（总量 + 末次事件增量 + trend_status）、eval_trend（hit_rate / mrr / p95
/ 变体 / delta）、per_user（top 16）、growth_30d、top_keywords +
recent_facts、importance_histogram + health。进程内缓存 5 分钟，以避免每次轮询
都重新聚合 16 个用户 DB。

**Query**：`astor_dir`（测试用覆盖）。

**Response 200** —— 载荷本身，外加一个描述缓存状态的 `_cache` 块。

**错误**：`500 dashboard_build_failed`（返回 `{error, detail, astor_dir}`）。

---

### `GET /v1/viewer/stats`  *(MemoraX Viewer)*

**无内容**的统计 —— 只有计数，没有事实内容。按 MemoraX 架构规则，Viewer 是本地
投影，不是记忆权威。用于 dashboard / 健康监控 / 回写状态而不泄露 PII。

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

会扫描全部 9+ 个 DB（3 存储 × 4 tier），包括 N 个用户和 N 个 repo。

---

### `GET /v1/lex/stats`

按 tier 的 BM25 (lex) 索引统计 —— 文档数、词项数、tombstone 数。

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

每日快照统计 —— 该日期捕获的事件及其严重度 + 计数。适合"昨天发生了什么？"
这类 dashboard。

**Query params**

| 参数 | 默认 | 说明 |
|---|---|---|
| `date` | 今天（UTC） | `YYYY-MM-DD` |
| `tier` | `public` | 哪个 tier DB |
| `user_id` | — | `tier=private` 时 |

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

**错误**：`404`。

---

### `GET /v1/staleness`

列出 `promoted_at` 超过陈旧阈值的事实。

**Query**：`tier`（默认 `public`）、`user`（private tier 命名空间过滤）、
`threshold_days`（默认 30）、`kind`、`limit`（默认 100）。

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

**错误**：`403 forbidden`。

---

### `GET /v1/audit/health`

在三维 memory-native 检查表上做自审。返回每个维度的分数（0/1）加证据；总分
0-3。仅 GET —— 无副作用、无需认证（无内容）。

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

记忆库的信号噪声比指标 —— 判据是"三个月后，top-5 被召回的行里还有多少仍然
有用"。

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

列出看起来像孤儿的低重要性事实。

**Query**：`tier`（默认 `public`）、`importance_max`（默认 0.5）、
`limit`（默认 50）。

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

**错误**：`500`。

---

### `GET /v1/consistency/check`

跨渠道一致性审计，**仅 admin**。关联活跃 bindings × `user_meta` × platforms
并报告：
- `role_inherit ≠ user_meta.role`
- `user_meta.active = 0`（陈旧绑定）
- `platforms.enabled = 0`（绑定到了被禁用的平台）

**Response 200** —— `{"inconsistencies": [...], "count": 0}`。空列表表示全部
一致。永不修改状态；每次运行会写一行审计。

**错误**：`401 acl_unresolved`、`403 admin required`。

---

## Admin、installer + session 认证

### `POST /v1/reload`

热重载 server 代码：通过 `subprocess` 启动一个全新进程并退出当前进程，于是所有
模块缓存（bus/store、forge/extractor、server）都会拿到最新源码。**仅 admin 角色。**

**Body**：空。

**Response 200**

```json
{"reloading": true, "pid": 39024}
```

是 `reloading` —— 不是 `reloaded`。响应在旧进程退出*之前*就写出了；由 supervisor
（NSSM / `restart.py`）在同一端口 + `ASTOR_DIR` 上拉起新进程。

**错误**：`403 reload requires admin role`。

---

### `POST /v1/install`

规划一次安装到另一个 agent（Claude Code / Cline / Cursor / ...）。返回文件变更
但不写入 —— 先审阅，再应用。

**Body**

| 字段 | 必需 | 说明 |
|---|---|---|
| `ide` | 是 | `claude-code`、`cline`、`cursor` 等 |
| `mode` | 否 | `priority` / `coexist` / `replace` / `verify` / `auto`（默认 `auto`） |
| `agent_dir` | 否 | Agent 主目录，默认 `~` |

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

**错误**：`400 ide required`。

每个 IDE 的安装契约见 [`agent-adapters.md`](./agent-adapters.md)。

---

### Session 认证

`POST /v1/auth/passcode`、`GET /v1/auth/session`、`POST /v1/auth/logout` —— 见
[认证与全局闸门](#认证与全局闸门)。

---

## 导出

### `POST /v1/export/markdown`  *(v1.16.69 Ship C #1)*

把 `memory_canonical` 行导出为 Obsidian 风格的 Markdown。

**Body**

| 字段 | 必需 | 默认 | 说明 |
|---|---|---|---|
| `tier` | 是 | `public` | `public` \| `source` \| `private_<user>` |
| `user_id` | 否 | tier 默认 | |
| `include_inactive` | 否 | `true` | 包含 `inactive` / `archived` 事实 |
| `overwrite` | 否 | `false` | 覆盖已有文件 |
| `include_chunks` | 否 | `false` | 同时把 chat_chunk 事件导出为独立 `.md` 文件 |

输出落到 `<ASTOR_DIR>/export/<tier>/<user_id>/`。把该目录挂载为 Obsidian vault，
就得到一份可供人工审计的记忆。

**Response 200**

```json
{"tier": "public", "user_id": "admin", "facts": 618, "chunks": 0, "entities_index": []}
```

**错误**：`500 export_failed`。

---

## 静态 + dashboard 界面

| Method | Path | 说明 |
|---|---|---|
| GET | `/dashboard/` | 提供 dashboard HTML 页面 |
| GET | `/dashboard/index.html` | 同一处理函数 |
| GET | `/` | 同一处理函数（根路径 —— 公开主机名时方便的默认值） |
| GET | `/dashboard/<path:filename>` | Dashboard 静态资源（`style.css`、`app.js`）。缓存头告诉边缘节点不要持有它们；`?v=` 版本参数让浏览器在真正有变更时拿到新 URL |
| GET | `/<path:filename>` | 根路径提供的 dashboard 资源（如 `/style.css`、`app.js`）。限定为 dashboard 目录允许的文件名以避免路径穿越。否则 `404` |

以上全部**豁免** passcode 闸门，以便 dashboard 外壳能加载并显示 passcode 页面。

---

## 本文档的版本管理

本文档随代码一起更新。如果发现不一致：

1. 检查 `am --version` —— 应该 ≥ 1.17.115
2. 对照 `astor_memory/server.py` 的 `@app.route` 装饰器
3. 用实际行为 vs 文档行为提交 issue

本文档中的每个响应结构都追溯到了处理函数或它所委托的 helper 里的字面量
`return {...}`。无法这样追溯的结构会标记 `<!-- TODO verify -->` 而不是猜测。

