# Astor vs 记忆框架 — 对比表（T-sheet）

**目的：** 把 astor-memory 与主流 agent 记忆框架（MemU、MemPalace、
Mem0、Zep、Letta）并排比较。每当用户问“X 有什么更新 / 我们能学到
什么 / 我们有什么不同”时都用这张表 —— 答案应取自这唯一事实来源。

**最后审阅：** 2026-09-16
**来源：**
- MemU GitHub: <https://github.com/NevaMind-AI/memU>（最新：v2.0.0-beta.0，2026-07-23）
- MemPalace GitHub: <https://github.com/MemPalace/mempalace>（最新：v3.4.0，2026-06-06）
- Mem0: <https://github.com/mem0ai/mem0>
- Zep / Graphiti: <https://github.com/getzep/graphiti>
- Letta: <https://github.com/letta-ai/letta>

---

## 1. 核心架构决策

| 维度 | astor-memory (v1.14.x) | MemU (v2.0.0-beta.0) | MemPalace (v3.4.0) | Mem0 (v1.x) | Zep Graphiti |
|---|---|---|---|---|---|
| **存储** | 9-DB SQLite（3-tier × 3-store） | SQLite + 可选向量后端 | 可插拔（默认 ChromaDB；Qdrant、pgvector、sqlite_exact） | 向量 DB + metadata DB | Neo4j（图）+ 可选向量 |
| **检索** | 混合（embedding + BM25，R201 锁定） | 混合（embedding + BM25，ADR 0007） | 活图 + Hebbian/Ebbinghaus | 向量 + 关键词 + LLM rerank | 图遍历 + BM25 |
| **图层** | 非默认（R201） | 已放弃（ADR 0007） | 内置（hallways + tunnels） | 可选 | 一等公民 |
| **Tier 模型** | public / source / private（× 每用户 DB） | 单 tier | wings / rooms / halls / tunnels / closets / drawers | 用户级 | 实体-关系三元组 |
| **多用户 ACL** | 内置（每用户目录、角色门控） | 单用户 | 单用户（palace） | 单用户 | 单用户 |
| **多宿主 adapter** | ✅ hermes（2026-08-15 发布，v1.5.0 时代 —— 早于 MemU 的 #536） | Claude Code、Cursor、OpenClaw、Hermes、WorkBuddy、Codex | Claude Code + Claude.ai + ChatGPT | Mem0 API | Zep SDK |
| **自托管** | 是，单一 Python 依赖树 | 是 | 是 | 是 | 是 |
| **License** | MIT | Apache 2.0 | MIT | Apache 2.0 | Apache 2.0 |

**要点：** astor 的差异化在于 **多租户 + 每用户 ACL + 9-DB 布局** ——
MemU 和 MemPalace 都没有这个。“放弃图”的决策（MemU ADR 0007）
**验证了 astor 的 R201 锁定**：规模化时混合检索胜过图。

---

## 2. Recall / 搜索机制

| 维度 | astor | MemU | MemPalace | Mem0 |
|---|---|---|---|---|
| **默认检索器** | embedding（multilingual-e5-large）+ BM25 rerank | embedding + BM25 混合 | 语义（cosine）+ 图导航 | 向量 + LLM rerank |
| **LLM rerank** | 可选（ASTOR_RERANK=1 默认） | 可选 | 内置（Haiku rerank → LongMemEval R@5 100%） | 可选（gpt-4o-mini） |
| **多粒度** | fact 级 + ✅ L1/L2 聚类（Ship A v1.14.42，ADR-0004） | L1（粗粒度文档）+ L2（条目切片，ADR 0007 反转） | drawers + closets + hallways | memory 级 |
| **多语言 cosine** | e5-large 默认（已验证） | e5-large 家族 | embeddinggemma（跨语言 0.35 → 0.88） | multilingual-e5 |
| **LongMemEval R@5** | 尚未基准测试 | 未公布 | **基线 96.6% / 加 Haiku rerank 100%** | ~85%（LoCoMo） |
| **时间衰减** | ✅ 已启用（v1.14.39，默认）— 30 天减半，90 天 tombstone | 不明确 | 活记忆动力学（Hebbian + Ebbinghaus） | 仅访问计数 |

**要点：** MemPalace 的活记忆动力学**直接验证了 astor v1.14.39
默认开启的衰减扫描**。MemU 的 L1/L2 反转是 astor 多粒度 recall
的未来提示。

---

## 3. 摄入与文档处理

| 维度 | astor | MemU | MemPalace |
|---|---|---|---|
| **文本** | ✅ 经 forge/extractor | ✅ | ✅（`mine <dir>`） |
| **PDF/Office/HTML** | ❌（仅文本） | ✅ MarkItDown（v2.0.0） | ✅ `--mode extract`（v3.3.6） |
| **对话 transcript 切分** | 逐 fact 写入 | 逐 fact 写入 | ✅ `mempalace split` |
| **Office 文档挖掘** | ❌ | ✅（v2.0.0） | ✅（v3.3.6） |
| **API-工具调用路由** | ✅ /v1/read 上的 wing=agent 过滤（Ship F v1.14.44，ADR-0006）— 把 hook 抽取的 fact 与人手输入分开 | 统一 bus | ✅ 独立的 `wing_api` |

**要点：** 两个竞品都在 2026 上半年加了 Office/PDF 摄入。
Astor 没有 —— 对当前 admin 语料（纯文本）ROI 低，留作 S 候选。

---

## 4. 多租户与 ACL

| 维度 | astor | MemU | MemPalace | Mem0 |
|---|---|---|---|---|
| **单用户** | ✅ | ✅ | ✅ | ✅ |
| **多用户，同实例** | ✅ **9-db 每用户布局** | ❌（1 实例 = 1 用户） | ❌ | ❌ |
| **每 tier ACL** | ✅ public/source/private | ❌ | ❌ | ❌ |
| **Actor 绑定** | ✅ X-Actor header + body 回退（v1.14.37） | 无 | 无 | 仅 API key |
| **免费档配额** | ✅ 通过角色门控 | ❌ | ❌ | ✅（云端档位） |

**要点：** **astor 是这份对比中唯一的多租户系统。**
没有别的框架同时提供每用户 DB 隔离 + 每 tier ACL。这就是护城河。

---

## 5. 可观测性 / 运维

| 维度 | astor | MemU | MemPalace |
|---|---|---|---|
| **健康 endpoint** | ✅ `/v1/health` + `/v1/health/diagnose`（Ship C v1.14.43，ADR-0005：+proxy_hijack_check +db_corruption_check +embedding_version_check） | `memU doctor` CLI | 隐式 |
| **Recall 日志** | ✅ `recall_log.jsonl` + `latency_ms`（v1.14.29） | 未公布 | 未公布 |
| **用量统计** | ✅ 周度聚合器（v1.14.28） | 无 | 无 |
| **Decay sweep** | ✅ 默认开（v1.14.39）+ ✅ Consolidate CLI（v1.14.51，ADR-0007）— dedup/upgrade/classify/promote | 不适用 | 活记忆动力学 |
| **审计日志** | ✅ astor_audit.db | 无 | 无 |
| **崩溃安全重载** | ✅ vector_store 自动重开 | ✅（v1.14.3+） | 不适用 |

**要点：** Astor 开箱即带可观测性。MemU 的 `doctor` 代理劫持
检测器是 astor 诊断的未来提示（例如检测本地 DB 损坏）。

---

## 6. 公网 / 联邦（未来）

| 维度 | astor（已设计） | MemU | MemPalace | Mem0 |
|---|---|---|---|---|
| **Peer gossip** | ✅ v1.15.x 已设计（fact 12611） | ❌ | ❌ | ❌（仅云） |
| **隔离 + 信任** | ✅ 已设计（3 层防御，fact 12610） | ❌ | ❌ | ❌ |
| **垃圾内容过滤** | ✅ 已设计（PII + CVE + 关键词） | ❌ | ❌ | ❌ |
| **Dashboard peer 视图** | ✅ 已设计 | 不适用 | 不适用 | 不适用 |

**要点：** Astor 规划中的 peer 网络在这份对比中**独一无二**。
没有竞品提供带 3 层反垃圾防御的类 BT gossip。
它将成为第一个发布 opt-in 公共联邦的框架。

---

## 经验教训 — 关联 ADR

每条带 `Locked into` 子句的教训都指向 `docs/adr/` 下的一份
架构决策记录。在聊天或 commit message 里用 ADR-NNNN 短形式指代。

| 来源 | 教训 | ADR / 影响 |
|---|---|---|
| MemU ADR 0007 | 放弃图，混合检索胜出 | ADR-0002（R201 层级选择锁定） |
| MemPalace v3.3.6 | 活记忆动力学验证 access_count 衰减 | ADR-0003（v1.14.39 默认开） |
| astor 多租户 | 9-DB 布局带来物理 tier 隔离 | ADR-0001 |
| MemU v2.0.0 | 用 MarkItDown 摄入富文档 | 未来 S 候选（今日 ROI 低） |
| MemU v2.0.0 | ADR 驱动的架构决策 | ✅ 已发布 — `docs/adr/` 目录（2026-09-16） |
| MemPalace v3.4.0 | 可插拔向量后端 | 未来 S 候选（仅在规模需要时） |
| MemPalace v3.4.0 | drawer_id hash 冲突静默丢数据 | Astor 免疫（INTEGER PK，无 hash） |
| astor 内部 | 同 session 的 fact 竞争 recall 位 | ADR-0004（L1/L2 多粒度） |
| MemPalace v3.3.6 | `wing_api` 把工具调用流量与人类对话流量分开 | ✅ 已发布（Ship F v1.14.44，ADR-0006）— /v1/read 上的逻辑 wing 别名（无物理分离，9-DB 布局不变） |
| MemU v2.0.0 | 多宿主 adapter（Claude Code、Codex、Cursor） | ✅ 已发布（hermes_adapter.py，2026-08-15，比 MemU 的 #536 早约 12 个月） |
| MemU v2.0.0 | 用于代理劫持的 `memU doctor` CLI | ✅ 已发布（Ship C v1.14.43，ADR-0005）— diagnose endpoint 增加 proxy_hijack_check + db_corruption_check + embedding_version_check |

---

## 8. Astor 独有的可防御面

1. **多租户 + 9-DB 布局 + 每用户 ACL** —— 没有竞品提供。
2. **Tier 模型（public/source/private）+ actor 绑定** —— server.py 的 `_astor_bind_request_acl` 是权威解析器。
3. **Recall 日志 + 用量统计** —— 竞品不提供的开箱可观测性。
4. **默认混合检索，图可选** —— R201 锁定。
5. **规划中的 peer 网络** —— 第一个带 3 层反垃圾防御的 opt-in 类 BT 联邦。

---

## 9. 更新节奏

本表每季度审阅一次（或每当某个主要框架发新版本时）。
触发重新审阅的短语：
- “有什么更新 / what's updating / check memu / check mempalace / check mem0 / check zep”
- “看看 X 学到什么 / learn from X”
- “X 比 Y 强吗 / how do we compare to X”

审阅时：
1. 从各框架的 GitHub releases 页拉最新发布说明。
2. 把新特性与本表的 9 个维度对照。
3. 用任何应当改变 astor 方向的东西更新“经验教训”表。
4. 更新顶部“最后审阅”时间戳。

---

**维护者：** Astor-Memory Maintainers
**状态：** 活文档。随领域演进而更新。
