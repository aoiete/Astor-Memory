# Recall 改进 — K/L/M/O 四个 Ship (2026-09-28)

**目的：** 作为 2026-09-28 落地的四个 recall 质量 ship 的唯一事实来源。
这些 ship 是为了回应 operator 对 astor 在生活方式 / 运势类 mrr 偏弱
的反馈（eval 基线 0.898，lifestyle 0.556）。

**Eval 集：** `tests/eval_set.jsonl`（110 条查询，冷缓存，混合脚本）。
**Harness：** `tests/eval_runner.py --all`（5 个生产 variant + 4 个 MMR
消融 + 2 个 HyDE 消融）。聚合进 `astor/metrics/eval_history.jsonl`。

**触发：** 微信公众号文章「HelloAgents 记忆+RAG」讲解提到了 4 个
我们还没做的概念：(1) 超出同义词字典的 MQE 派生 variant，
(2) 用 MMR 多样性重排修掉近似重复上的 rank 塌陷，
(3) 针对短抽象查询的 HyDE，(4) 每 fact 的 TTL 衰减。前三个有
可测量的 eval 影响；第 4 个已经做了（ADR-0003，v1.14.39）。
见文末“我们没做的”。

---

## Ship K v1.15.31 — 多语言查询扩展

**问题：** `synonym_expander.py`（v1.10.9）只支持英文。像
`fit 健身 计划`、`八字 壬水身强`、`今日日柱` 这样的中文短查询只会
扇出到单一 recall 路由 —— 没有同义词替换，没有 bi-gram 锚点。
operator 的领域（RAG / 八字 / poker / trading）大量是 CJK，
所以纯英文的扩展器在中文流量上基本是死重。

**修复：** 加了 28 条中文同义词字典、针对无同义词短查询的 CJK
bi-gram 回退、由 `ASTOR_LLM_EXPAND` 环境变量门控的可选 LLM 回退。
自替换防护（`syn != trigger`、`syn not in query`）防止出现
`RAG 知识库 → RAG RAG bge-reranker` 这类无意义 variant。

**文件：**
- `astor_memory/nest/synonym_expander.py` — 新增 `_CN_SYNONYM_GROUPS`、
  `_match_cn_groups()`、`_cn_bigrams()`、混合脚本分派。
- `tests/test_synonym_expander_chinese.py` — 30 个单元测试，覆盖 CJK
  触发词替换、bi-gram 回退、混合脚本、英文向后兼容、
  自替换防护、LLM 门控、空查询。

**实测影响（110 查询 eval，冷缓存）：**
- `hit_rate@10`：不变，仍为 0.972（已饱和）。
- `mrr`：不变，仍为 0.898（排名问题被隔离到 Ship L）。
- **定性收益：** `RAG 知识库 bge-reranker` 现在第一命中是 `fid=9580`
  （“用户对 RAG 文章「RAG 知识库搭建」有兴趣学习...”）——
  Ship K 之前是纯 tier 访问未命中（该 fact 在 private tier，
  但 Ship K 的中文感知 variant 生成通过跨 tier 的 BM25 命中
  把它在 public tier 也捞了进来）。
- **为什么没有定量收益：** lifestyle 查询本来就已在 rank 1-7 命中；
  Ship K 扩大了候选池但没改善排名。那是 Ship L 的活。

---

## Ship L v1.15.32 — MMR 多样性重排（Carbonell-Goldstein λ=0.7）

**问题：** lifestyle eval 基线显示 8 条查询命中在 rank 1-7 而不是 rank 1。
根因：hybrid_merge 按 score 降序排，但得分最高的 fact 彼此是近似重复
（“用户喜欢德州” / “用户偏好德州” / “用户常玩德州”）。
真正的那条答案被挤到 4-7 位，因为近似重复在原始
相似度+BM25 上得分更高。

**修复：** 在 `hybrid_merge` 之后应用 Carbonell-Goldstein MMR。
贪心选择在 λ×score 与 (1-λ)× 到已选集合的最大 Jaccard 之间做权衡。
多样性用 fact 内容的 token Jaccard（每个 CJK 字符算一个 token，
与 `lex_index._tokenize` 一致）—— 无 embedding 成本、无 LLM 成本。
默认 λ=0.7（Carbonell-Goldstein 推荐区间）。

**文件：**
- `astor_memory/nest/mmr_reranker.py` — 新模块：`mmr_rerank()`、
  `_tokens()`、`_jaccard()`。纯 Python，O(k × |pool|)。
- `astor_memory/server.py` — 接在 `hybrid_merge` 之后、LLM rerank 之前。
  仅当 `len(merged) > top_k` 时触发（候选池小时保留 hybrid 顺序）。
  由 `ASTOR_MMR=0` 环境变量门控。
- `tests/test_mmr_reranker.py` — 24 个单元测试：空输入、λ=1.0 回退、
  确定性、按原索引 tie-break、内容缺失、score 保留、中文多样性。

**实测影响（110 查询 eval，冷缓存）：**

| 类别 | Ship 前 (v1.15.30) | Ship 后 (v1.15.32) | Delta |
|---|---|---|---|
| overall mrr | 0.898 | **0.909** | **+0.011** |
| lifestyle mrr | 0.556 | **0.646** | **+0.090** |
| lifestyle hit | 0.80 | **0.90** | **+0.10** |
| fortune mrr | 0.814 | **0.833** | **+0.019** |
| misses | 5 | **4** | -1（Q60 workout 周训练现在命中） |

---

## Ship M v1.15.33 — MMR λ 旋钮 + 扫描 harness

**问题：** Ship L 硬编码 λ=0.7。Carbonell-Goldstein 论文说
λ∈[0.5, 0.9] 都合理；我们没有给 operator 做 A/B 的旋钮。

**修复：** body 字段 `mmr_lambda`（float，clamp 到 [0.0, 1.0]）
覆盖环境变量 `ASTOR_MMR_LAMBDA`，后者再覆盖
`mmr_rerank.DEFAULT_LAMBDA`。1.0 = 纯相关性（不做 MMR）。
在 eval_runner 里加了 `mmr_lambda_05/09/off` variant 用于扫描。

**文件：**
- `astor_memory/server.py` — 从 body 读 `mmr_lambda`，校验，传给
  `mmr_rerank()`。
- `tests/eval_runner.py` — 4 个新 variant + choices。

**实测影响：** 在 110 查询 eval 集上，λ∈[0.5, 0.9] 在统计上无法区分。
lifestyle mrr 在 λ=0.7（0.646）≈ λ=0.5（0.646）≈ λ=0.9（0.646）。
**默认保留 0.7** —— Carbonell-Goldstein 的推荐值，且与 ship L 的
实测基线一致。**MMR 开 vs 关的差距才是真收益；λ 微调是次要的。**

---

## Ship O v1.15.34 — 针对短抽象查询的 HyDE

**问题：** 极短查询（`健身`、`今日日柱`、`用户当前时区`）落在与目标
fact 不同的 embedding 区域。纯 cosine 打不到。MQE 给的是表层 variant；
MMR 只是重排候选；两者都不改变查询 embedding 本身是什么。

**修复：** HyDE（Hypothetical Document Embeddings，Gao 等 2022）。
对短查询（<8 token），问 LLM“答案大概长什么样”，把假设答案做
embedding，用那个 embedding 去搜，再以 0.5 权重并入主 vector_hits。
用 lru_cache(512) 缓存。默认模型：`minimax/minimax-m2`
（便宜、吞吐优先）。可用 `ASTOR_HYDE_MODEL` 覆盖。

**文件：**
- `astor_memory/nest/hyde.py` — 新模块：`hypothetical_answer()`、
  `merge_hyde_hits()`、`_is_short()`、`_call_hyde_llm()`。
  失败路径返回空（绝不产生回归）。
- `astor_memory/server.py` — 接在主 `vector_hits` 之后，
  由 `ASTOR_HYDE=1` 环境变量门控（默认关 —— operator 按环境
  opt-in 以控制成本）。
- `tests/test_hyde.py` — 22 个单元测试：短查询检测、门控逻辑、
  合并去重 + 取最大 score、缓存、权重语义、失败路径。

**实测影响：** HyDE 路径设计为 opt-in —— 默认关闭，因为每次
短查询 recall 都要付一次 LLM 调用。定量基准测试推迟到另一个
session，届时 operator opt in，我们逐条短查询测冷缓存 vs 热缓存
的差值。

---

## 我们没做的（以及为什么）

### 工作记忆 TTL（原 Ship N）

那篇文章描述了 4 层记忆：working / episodic / semantic / perceptual。
astor 已经提供了 episodic（`memory_bus` 事件日志）+ semantic
（`memory_canonical` 长期记忆）。文章说的“工作记忆”是
**LLM session 上下文** —— 模型每一轮都能看到的滚动对话缓冲。
astor 不做 LLM session 缓冲的生意；那是模型的职责。
在 astor 里加一层 TTL 会重复状态而没有明确收益。**跳过。**

### 每 fact TTL 衰减（文章里的“艾宾浩斯”）

已经做了：`ADR-0003` v1.14.39。默认开启的衰减扫描
（`ASTOR_DECAY_SWEEP`）：30 天无 recall → `access_count` 减半，
90 天无 recall → tombstone。可用 `ASTOR_DECAY_SWEEP=0` 回退。
**跳过** —— 已经做了。

---

## Eval 集血缘

| 日期 | Eval 集 hash | 备注 |
|---|---|---|
| 2026-09-22 | `0974aef8f62f93e9` | 110 条查询，5 个类别 |
| 2026-09-23 | `0974aef8f62f93e9` | 同 hash —— 无篡改 |
| 2026-09-28 | `0974aef8f62f93e9` | 同 hash —— K/L/M/O 全部用它 |

趋势检测：`tests/eval_trend.py --window=10`。快照文件
`astor/metrics/last_good_snapshot.json` 在中位数提升时更新
（从不向下快照）。

---

## Operator 配方

### “关掉 MMR（回退 Ship L）”

```bash
export ASTOR_MMR=0
# then restart server (or set in start_astor.bat)
```

### “在生产里试 λ=0.5”

```bash
export ASTOR_MMR_LAMBDA=0.5
# restart server, or pass per-call via /v1/read body: {"mmr_lambda": 0.5}
```

### “对短查询 opt in HyDE”

```bash
export ASTOR_HYDE=1
export ASTOR_HYDE_MODEL=minimax/minimax-m2  # default; override if you want different
# Or per-call: /v1/read body: {"hyde": true}
```

### “在当前 eval 集上扫 MMR λ”

```bash
cd <REPO_DIR>
<python> tests/eval_runner.py --all
# inspect astor/metrics/eval_history.jsonl for per-variant mrr
```

### “扫中文扩展器的效果”

```bash
# Add lifestyle + fortune queries in Chinese to tests/eval_set.jsonl
# (already mostly CN; ship K tests cover CJK variants)
<python> tests/test_synonym_expander_chinese.py
```

---

## 待办（下一个 session）

- **P（已推迟）：** HyDE 端到端 eval。需要 operator opt-in
  （server 环境里 `ASTOR_HYDE=1` + `OPENAI_API_KEY`/`OPENROUTER_API_KEY`）。
  在 `eval_set.jsonl` 的短查询子集上测冷缓存 vs 热缓存差值。
- **R：** 按查询给 MMR λ —— 按查询意图自适应 λ（多跳查询可能
  更偏好 λ=0.9，单跳事实型可能偏好 λ=0.5）。作为
  `body['mmr_lambda']` 带自动默认值发布。
- **S：** capture_intent hook —— 自动检测用户报告 recall 未命中
  （“完全不对” / “你自己看”）并写一条 `recall_miss` fact，
  供下次调优。
- **T：** Embedding 模型 A/B —— 试 `BAAI/bge-m3`（多语言，8K 上下文）
  替换 e5-large。可能在无 LLM 成本的情况下提升中文查询
  embedding 质量。
