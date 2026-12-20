# 研究：EverOS + A-MEM (2026-08-16)

> **背景**：用户要求调研 “InvMem”，描述为 2026 年 8 月
> AgentMemoryLeaderboard 上以 45.1 分排名第一。经四路搜索
> （GitHub API、Bing、DuckDuckGo、带 20 条引用的 Perplexity sonar），
> **不存在名为 “InvMem” 的项目** —— 很可能是幻觉信息。
> Perplexity 给出的最接近候选是 EverMemOS 和 A-MEM。
> 本文档把这两者作为回退方案、也作为开源 agent-memory 领域
> 实际存在的领先者做研究背书。
>
> **方法**：Perplexity sonar API（每次查询 20 条引用，$0.008/次）+
> GitHub REST API 校验 + 拉取原始 `README.md` / `CLAUDE.md` /
> `docs/architecture.md`。内联引用。

---

## TL;DR —— 该集成什么 vs 我们已有什么

| 能力 | EverOS v1.2.3 (2026-08) | A-MEM (2025-02) | **astor-memory v1.1.1** |
|---|---|---|---|
| **Tier 隔离** | App / Project / User / Agent 作用域（正交） | 单命名空间 | `public` / `source` / `private × N` / `repo × N` |
| **存储栈** | Markdown（真相）+ SQLite（状态）+ LanceDB（向量 + BM25） | ChromaDB + pickle | SQLite（bus/forge/nest/lex） |
| **检索** | 混合向量 + BM25 + 标量过滤（单条 LanceDB 查询） | 混合 BM25（rank_bm25）+ cosine | 混合向量 + BM25（`/v1/read` + `/v1/read/multi`） |
| **记忆演化** | **Reflection orchestrator**（Select→Merge→Re-extract→Deprecate） | **Zettelkasten 式链接**（自动链接新记忆，触发旧记忆重写） | Merge dedup v2（`/v1/merge/find` + `/v1/merge/apply`）、溯源图 |
| **知识抽取** | 通过 `everalgo` 包提供 8 种业务 kind（episode / atomic_fact / foresight / user_profile / agent_case / agent_skill / knowledge_document / knowledge_topic） | 通用 MemoryNote，带结构化字段（content / keywords / links / context / tags / category / evolution_history） | 5+ kind（fact / system_event / user_profile / rule / preference）；forge 抽取 |
| **Markdown 作为真相来源** | ✅（`~/.everos/`）— 可 diff、可 Git 版本化、Obsidian 兼容 | ❌（仅 ChromaDB） | ❌（仅 SQLite） |
| **跨平台绑定** | ❌ | ❌ | ✅ `bot-binding.db`（Telegram/Discord/WeChat/Feishu） |
| **多用户 ACL** | ❌ 单用户导向 | ❌ 单命名空间 | ✅ 3-tier × 3-store ACL，4 角色（first_admin / admin / user / system） |
| **MCP server** | ✅ 提到 MCP 集成（topic `mcp`） | ✅ MCP server（aibase.cn 列表） | ✅ `am mcp serve` |
| **溯源图** | ❌ | ✅ 基于相似度的链接图 | ✅ `/v1/fact/<id>/{provenance,lineage,graph.dot}` |
| **版本化 + 回滚** | ❌ | ❌ | ✅ `/v1/fact/<id>/versions` + `/restore` |
| **License** | Apache-2.0 | MIT | MIT（计划 v1.2+） |

---

## 1. EverOS (EverMind-AI/EverOS)

### 仓库元数据（2026-08-16 经 GitHub API 校验）

| 字段 | 值 |
|---|---|
| **Repo** | `EverMind-AI/EverOS`（注意：不是 `EverMemOS` —— 重定向已并入 EverOS 品牌） |
| **Stars** | **12,046**（Perplexity 低报为 1.5k —— 数据陈旧） |
| **Forks** | 892 |
| **语言** | Python |
| **License** | Apache-2.0 |
| **最新 release** | **v1.2.3**（2026-08-07，9 天前） |
| **最新 commit** | 2026-08-15（1 天前，活跃维护中） |
| **Topics** | `agent-memory`、`agentic-ai`、`clawdbot-skill`、`mcp`、`long-term-memory` |
| **大小** | 3.8 MB |

### 架构（经拉取原始 `docs/architecture.md` 校验）

**分层 DDD**，用 `import-linter` 强制：

```
entrypoints/  →  service/  →  memory/  →  infra/
                    ↓              ↓
                (use cases)    (extract, search, cascade, reflection)
```

横切关注：`component/`（LLM/embedding/config 注入）、`core/`
（可观测性、错误、lifespan）、`config/`（Settings + default.toml）。

**存储三件套**（最具辨识度的设计选择）：

```
Markdown (.md files)  +  SQLite (state + audit + change queue)  +  LanceDB (vector + BM25 + scalar)
       ↓                        ↓                                    ↓
   truth source            system data                          rebuildable index
```

- Memory root：`~/.everos/{agents,users,knowledge}/` —— md 文件即唯一真相来源
- System DB：`~/.everos/.index/sqlite/system.db`
- Index：`~/.everos/.index/lancedb/`

**写路径**：

```
1. service.memorize           (entrypoint)
2. memory.extract.pipeline    (calls everalgo)
3. infra.persistence.markdown.write       (atomic: tmp + fsync + rename) ← ✅ return immediately
4a. SQLite audit              (synchronous)
4b. memory.cascade            (async daemon, 500ms debounce, inotify/FSEvents + watchdog)
```

**关键保证**：md 写入是强一致的（fsync）。LanceDB 是最终一致的；
如果它崩了，变更会缓存在 `md_change_state` 队列里并在恢复时重放。

**读路径**：

```
User query → service.search → memory.search (hybrid: BM25 + vector ANN + scalar filter)
                                                    ↓ (optional)
                                              read md for context
```

### 8 种业务记忆 kind

来自 `memory/strategies/`：

| Strategy | Pipeline | Output |
|---|---|---|
| `extract_atomic_facts` | user | atomic_fact |
| `extract_foresight` | user | foresight |
| `extract_user_profile` | user | user_profile |
| `extract_agent_case` | agent | agent_case |
| `extract_agent_skill` | agent | agent_skill |
| `reflect_episodes` | cron (offline) | merged episodes |
| `trigger_profile_clustering` | cron | profile clusters |
| `trigger_skill_clustering` | cron | skill clusters |

### `everalgo` 边界（算法抽取）

算法活在**独立的 PyPI 包**里（`everalgo-user-memory`、
`everalgo-agent-memory`、`everalgo-rank`、`everalgo-knowledge`），
在 `everalgo` 命名空间下导入。边界契约：
- **无状态** — 纯函数，无类继承体系
- **无 I/O** — 不碰 md 文件 / LanceDB / SQLite
- **不内联 prompt** — 接受 `prompt-override` 参数的抽取器使用项目侧提供的值

这让 `everalgo` 能在 EverOS Cloud、OpenClaw 插件等处复用。

### 错误处理

`AppError` 体系分 4 支：`DomainError` → 4xx
（NotFound/Conflict/InvalidInput/PathTraversal/UnsupportedModality）、
`InfrastructureError` → 503（Storage/VectorStore/ExternalService，
其下还有 LLM/Embedding/Rerank 子错误）、`CapabilityError` → 503
（多模态未启用）、`ConfigurationError` → 500。

### 我们该从 EverOS 学什么

| # | 概念 | astor 已有？ | 值得集成？ |
|---|---|---|---|
| 1 | **Markdown 作为真相来源** | ❌ | 🟡 未来考虑 —— 可 diff + 可 Git 版本化 + 人类可读，对可移植性意义重大。目前我们靠 SQLite dump 做可移植性。 |
| 2 | **带崩溃恢复队列的异步 cascade** | ❌（写路径里是同步 `nest.store()`） | ✅ **高** —— md-write→index-cascade 加 `md_change_state` 队列，可以在 LanceDB / embedding 模型崩溃时不丢写入 |
| 3 | **通过独立包提供 8 种类型化记忆 kind** | 🟡 部分（bus 里 5 种 kind，全混在一起） | 🟡 值得干净地切一刀：单独一个只含无状态抽取器的 `astor-algo` PyPI 包，I/O 留在 `astor-memory` |
| 4 | **用 `import-linter` 的分层架构** | ❌（单一 `astor_memory` 包，无层级约束） | 🟡 低优先级 —— 当前规模够用；LOC 翻 2-3 倍时再议 |
| 5 | **Reflection（Select → Merge → Re-extract → Deprecate）** | 🟡 部分（只有 merge dedup v2；无 episodic 整合） | ✅ **中** —— episodic reflection 是真空白。我们有 `/v1/snapshot/stats` 但没有对碎片化 episode 的离线合并 |
| 6 | **Obsidian/Git 的 `md-first`** | ❌ | 🟡 战略性 —— 可能让 astor 的 fact 在用户之间可移植 |

---

## 2. A-MEM (agiresearch/A-mem)

### 仓库元数据

| 字段 | 值 |
|---|---|
| **Repo** | `agiresearch/A-mem`（官方 memory 库，1149 ★）+ `WujiangXu/A-mem`（实验仓库，711 ★） |
| **语言** | Python |
| **License** | MIT |
| **创建** | 2025-02-25 |
| **最后 push** | 2025-12-12 |
| **大小** | 1.0 MB |
| **无正式 release** —— 只有论文（arXiv:2502.12110） |

### 依赖

```toml
sentence-transformers>=2.2.2   # all-MiniLM-L6-v2 default embedding
chromadb>=0.4.22              # vector store (alternative to LanceDB)
rank_bm25>=0.2.2              # BM25
nltk>=3.8.1
litellm>=1.16.11              # LLM backend abstraction
numpy>=1.24.3
scikit-learn>=1.3.2
openai>=1.3.7
```

### 架构（Zettelkasten 式）

核心想法**借自 Zettelkasten 笔记法**（德语“卡片盒”）：每条记忆是一张
结构化卡片，含：
- `content`、`keywords`、`links`（指向其他记忆）、`context`、`category`、`tags`
- `timestamp`、`last_accessed`、`retrieval_count`
- `evolution_history`（历史版本列表）

**新增记忆时：**
1. 通过 LLM 生成结构化笔记（上下文描述、关键词、标签）
2. **分析历史记忆**，找出相关连接
3. **基于相似度建立有意义的链接**
4. **触发旧记忆重写**：新记忆加入时，相关的历史记忆的 context 会被重写（演化）

**混合检索**结合 BM25（`rank_bm25`）+ cosine 相似度（`sklearn`）。
单个 ChromaDB collection。无多 tier ACL。

### 我们该从 A-MEM 学什么

| # | 概念 | astor 已有？ | 值得集成？ |
|---|---|---|---|
| 1 | **Zettelkasten 式自动链接**（找相似记忆、建边） | 🟡 部分 —— `/v1/fact/<id>/provenance` 记录了 parent 但不会自动链接 | ✅ **中** —— 可以用现有 provenance 模块加一个“写入时自动链接相似记忆”特性 |
| 2 | **每条记忆的 `evolution_history`** | 🟡 部分 —— `audit_log.old_state` JSON 快照（类似但独立成表） | 🟡 可以把 `evolution_history` 暴露为 audit_log 上的派生视图来合并 |
| 3 | **结构化笔记（keywords/context/tags 作为一等公民）** | 🟡 部分 —— `memory_canonical` 里有 `tags` JSON，无 `keywords` 列 | ✅ **中** —— 加 `keywords` + `context` 列，给检索重排更好的信号 |
| 4 | **LLM 驱动的旧记忆重写** | ❌ | 🟡 有意思但**有风险** —— 静默重写旧 fact 可能丢审计轨迹。astor 的“绝不静默覆盖”规则（v1.0）应当胜出 |
| 5 | **向量用 ChromaDB** | ❌（我们用 SQLite + numpy） | 🟡 低 —— ChromaDB 多 100MB+ 依赖；我们的 SQLite+numpy 更轻 |

---

## 3. astor-memory 做了而 EverOS 和 A-MEM 都没做的

这是我们**不该退化**的竞争护城河：

1. **跨 4 个 tier 的多用户 ACL**（public/source/private/repo），4 个角色（first_admin/admin/user/system）
   - EverOS：单用户导向，无 ACL
   - A-MEM：单命名空间，无 ACL
   - **astor**：12-db 布局，ACL 矩阵于 2026-08-15 锁定

2. **跨平台 token 绑定**（Telegram/Discord/WeChat/Feishu）
   - 两个竞品：仅 agent，无平台抽象

3. **带 DOT 导出的溯源图**
   - EverOS：无图
   - A-MEM：有链接（类似但无正式图视图）
   - **astor**：`/v1/fact/<id>/{provenance,lineage,graph.dot}` —— 可审计

4. **版本化 + 恢复（每次写入快照 `old_state`）**
   - 两者：无回滚
   - **astor**：`/v1/fact/<id>/versions` + `/restore` + `audit_log.old_state` JSON

5. **Dry-run forget**（`/v1/forget` 上的 `dry_run: true`）
   - 两者：要么真删要么啥都不做
   - **astor**：预览 + opt-in 审计行

6. **通过 Flask `errorhandler` 强制的混合 ACL 矩阵**
   - 两者：无 server，仅 CLI
   - **astor**：18 个 REST endpoint + 每请求从 `bot-binding.db` user_meta 解析 actor

7. **Repo 记忆 tier（按 git repo 隔离）**
   - 两者：无此概念
   - **astor**：`repo_<sha256[:16]>` tier，用于按仓库的记忆

---

## 4. astor 的具体下一步（按优先级）

### P1（下一个 ship 周期）—— 直接增值

1. **带崩溃恢复队列的异步 cascade 写入**（EverOS 模式）
   - ✅ **2026-08-16 已作为 v1.2.0 发布** —— `bus/cascade.py` + `cascade_state` 表
     （schema v3→v4）+ `POST /v1/cascade/replay` + `GET /v1/cascade/stats` +
     `am cascade {replay,stats,purge}` + 11 个 pytest，覆盖入队、
     重放成功/失败、FIFO 排空、purge 保护、带 ACL 强制的完整 server 往返。
   - 加 `lex_change_state` 表镜像 `md_change_state`
   - `nest.store()` 失败时（例如 embedding 模型 OOM），缓存在队列里
   - cron 在下次守护进程启动时重放队列
   - **为什么**：防止 embedding 写入静默丢失（我们踩过一模一样的 bug —— 已在 opt3-6 commit `467b379` 修复）

2. **`memory_canonical` 上的 `keywords` + `context` 列**（A-MEM 模式）
   - ✅ **2026-08-16 已作为 v1.2.1 发布** —— schema v4 → v5 增加 `keywords`
     （TEXT JSON 数组，LLM 抽取或 regex 派生）+ `context`
     （TEXT 1-2 句摘要）。`hybrid_merge` 扩展了可选的
     `keyword_hits` + `query_keywords` 参数，score +=
     `keyword_boost` × Jaccard(fact_kw, query_kw)。11 个 pytest 覆盖
     抽取、迁移、存储、hybrid_merge 增益 + 向后兼容。
   - 更新 `forge.extractor` 填充这两个字段
   - 在 `hybrid_merge` rerank 中使用：`score = sim × bm25 + boost(keywords_overlap) + boost(context_match)`
   - **为什么**：提升 fact 检索精度；A-MEM 显示结构化字段带来 5-10% 精度增益

### P2（v1.2 考虑）

3. **Reflection orchestrator**（EverOS 模式，简化版）
   - ✅ **2026-08-16 已作为 v1.2.2 发布** —— `nest/reflection.py`（Select → Merge → Deprecate）。仅启发式模式（v1.2.2 无 LLM；LLM 模式留待将来）。13 个 pytest 覆盖 select / merge / apply / deprecate / 幂等性 / endpoint + ACL 强制。
   - `nest/reflection.py` —— `select_episode_cluster() → merge_narrative() → deprecate_old_ids()`
   - cron `astor-reflect-weekly-sun0300mdt`（类比 astor 已有的周 cron）
   - 作用于 public tier 里的 `kind=episode` 行（或 episodic 内容所在之处）
   - **为什么**：填补 L2→L3 蒸馏空白（我们的记忆架构 §4 已记录）

4. **写入时 Zettelkasten 自动链接**（A-MEM 模式，审计安全）
   - ✅ **2026-08-16 已作为 v1.2.3 发布** —— `nest/auto_link.py` 在写入热路径跑 cosine > 0.85 查找，加双向 provenance 边。11 个 pytest 覆盖建边、幂等性、同 kind 过滤、阈值过滤、回填审计 + server endpoint。
   - `/v1/write` 成功后，对 `memory_canonical` 跑 cosine 搜索找相似内容（cosine > 0.85）
   - 插入一行 `kind=auto_link` 的 `provenance`，**不**重写已有 fact
   - 通过 `/v1/fact/<id>/provenance` 暴露（已存在）
   - **为什么**：在不冒重写风险的前提下建立隐式知识图

### P3（暂时跳过）

5. Markdown 真相来源 —— 需要整体重写。跳过。
6. 换 LanceDB / ChromaDB —— 没有性能压力。跳过。
7. 8-kind 分类体系 —— 对当前规模过度设计。跳过。

---

## 5. “InvMem 45.1 分”这个说法从哪来的

可能的混淆来源：

1. **幻觉描述** —— “2026 年 8 月 / 45.1 / AgentMemoryLeaderboard 第一”这条具体说法没有可验证依据。带 20 条网页引用的 Perplexity 也找不到。
2. **与 EverMemOS / A-MEM 基准混淆** —— 两者都有公开分数（EverMemOS 的 LoCoMo 92.3%、LongMemEval-S 82%；A-MEM 的 arXiv:2502.12110 结果），但**都不是在“45.1 分量表”的 AgentMemoryLeaderboard 上**。
3. **可能存在未来的榜单** —— 确实有 `aml-memory-baseline` 仓库（`richrichgo/aml-memory-baseline`）和 `aml-memory-mvp`（`0xboyu/aml-memory-mvp`），说明可能存在一个 **AML**（AgentMemory Leaderboard）。但截至 2026-08-16，没有任何榜单 URL 或 45.1 分可被验证。

**建议**：在一手来源出现之前，停止引用“InvMem 45.1”。诚实的表述是：
*“EverMemOS（现 EverOS，12k stars，Apache-2.0）和 A-MEM（MIT，1149 stars，arXiv:2502.12110）是我们对标的两个领先开源 agent-memory 框架；它们的公开分数是 LoCoMo 92.3% 与 LongMemEval-S 82%（EverMemOS），以及在 6 个基础模型上显著超过 SOTA（A-MEM，未找到 AML 排名）。”*

---

## 6. 参考

- **EverOS**：<https://github.com/EverMind-AI/EverOS> — v1.2.3 (2026-08-07)，12k stars，Apache-2.0
- **EverOS docs**：<https://docs.evermind.ai>
- **EverOS architecture**：<https://github.com/EverMind-AI/EverOS/blob/main/docs/architecture.md>
- **EverOS CLAUDE.md**：<https://github.com/EverMind-AI/EverOS/blob/main/CLAUDE.md>
- **A-MEM**：<https://github.com/agiresearch/A-mem> — 仅论文，1149 stars，MIT
- **A-MEM 论文**：<https://arxiv.org/abs/2502.12110>
- **A-MEM memory_system.py**：<https://github.com/agiresearch/A-mem/blob/main/agentic_memory/memory_system.py>
- **AML baselines（与 InvMem 无关）**：<https://github.com/richrichgo/aml-memory-baseline>、<https://github.com/0xboyu/aml-memory-mvp>

---

## 7. 对 architecture.md 的更新

这份研究应当从 `docs/architecture.md` § "Acknowledgements" 交叉链接过来，
让后来的读者能看到基准格局。（会在后续 patch 中添加。）
