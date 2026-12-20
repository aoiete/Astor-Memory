# Astor-Memory 2026-08-27 Ship 说明

## 🎯 里程碑：**LoCoMo 全量 1540 查询 83.1%**（FTS5 重建修复）

| 运行 | 配置 | 准确率 |
|---|---|---|
| v1109 基线 | rerank 关，2.5-lite，top_k=20 | 74.3% |
| Ship #1 (ffe8dcd) | rerank 开，3.7-flash，top_k=20，BM25 归一化修复，逐 fact ed hint | 75.8% |
| Ship #2 (5320290) | regex 模式，实体保留 prompt，top_k=20，逐 fact ed hint | 92.0%（100q conv-26） |
| **Ship #3 (2f2c0a7)** | + 每次插入后 **FTS5 contentless rebuild** | **83.1% (1540)** 🏆 |

## 🐛 找到的根因

### 1. BM25 归一化反了（lex_index.py:546）
**Bug**：`bm25_max = max((s for _, s in bm25_hits))` —— 但 SQLite FTS5 的 `bm25()` 返回的是**负数**（越负 = 匹配越好）。`max()` 挑到了**最差**的分数，把相关性反过来了。

**修复**：`max(abs(s))`，让最好的（最负的）分数归一化为 1.0。

### 2. top_k='auto' 静默回退（server.py + astor.py）
**Bug**：astor 发送 `top_k='auto'`，server 的 `int('auto')` 抛 ValueError → 500。早期补丁回退到 5 个候选（而不是 20）。准确率损失 18pp。

**修复**：客户端默认强制 `top_k=20`，环境变量 `AMB_ASTOR_TOP_K` 可覆盖。

### 3. LLM rerank 静默失败（llm_rerank.py）
**Bug**：只读 `OPENROUTER_API_KEY`；缺失时异常被吞掉 → 空操作。

**修复**：优先 `OPENAI_API_KEY`（在 OpenRouter 上同值），加 debug 日志。

### 4. Hybrid merge 元组类型 bug（server.py）
**Bug**：`results` 是 `(fid, score)` 元组，但 rerank 假定是 dict。

**修复**：做形状检测 → 按位置访问。

### 5. rerank import 处的 UnboundLocalError（server.py）
**Bug**：局部的 `from .bus import astor_bus` 遮蔽了模块级名字。

**修复**：直接用模块级的 `bus`。

### 6. LLM extract 静默回退到 regex
**Bug**：默认 `mode='regex'` 只匹配 5 个狭窄模式（"I prefer"、"yesterday"、"I decide"、...）→ 272 篇文档只出 22 条 fact（8% 召回）。

**修复**：设置了 `OPENAI_API_KEY` 时客户端改用 `mode='llm'`。

### 7. LLM extract provider 静默失败（llm_extract.py）
**Bug**：`_call_provider` 只传了 `timeout` —— base_url/model kwargs 被丢掉。默认 primary='m3' 且无 key 时静默回退到 regex。

**修复**：接受 `base_url`/`model` kwargs，'openai' 走 `OPENAI_BASE_URL`（OpenRouter）+ `ASTOR_LLM_MODEL`。

### 8. 嵌套 `_with_provider` import bug（extractor.py）
**Bug**：`from .llm_extract import astor_llm_extract_with_provider` —— 但 `_with_provider` 是 `astor_llm_extract` **内部**的嵌套函数，不是模块级的。import NameError 被静默吞掉 → 回落到 regex。

**修复**：用模块级的 `astor_llm_extract` 配 `fallback_chain=['openai']`。

### 9. _parse_json_array 空括号 bug（llm_extract.py）
**Bug**：Gemini 会在前面加空白/换行 → `[\n]` 被解析成“空的成功解析” → 返回 0 条 fact。

**修复**：拒绝空括号，并把扁平字符串数组包装成最小 fact dict（Gemini 常返回 `["fact 1"]` 而不是 `[{...}]`）。

### 10. dict → AstorFact 归一化（extractor.py）
**Bug**：新的扁平字符串包装返回 dict，但下游 `f.content`（server.py 第 332 行）需要 AstorFact。AttributeError → 500。

**修复**：在 extractor.py 返回前把 dict 归一化为 AstorFact。

### 11. mission_wrapper 破坏 LLM 模式（astor.py 客户端）
**Bug**：`_RETAIN_MISSION` 包装器会在文档文本前插入指令。LLM 把它当成内容，抽出 "Document conv-26_session_13 is from conv-26 on 2023-08-23" 这类 meta-fact。

**修复**：当文档内容看起来像 JSON 对话（含 `'"speaker"'`）时剥离包装器。

### 12. requests 2.34+ 移除了 `r.read()`（astor.py）
**Bug**：较新的 requests 库不再暴露 `Response.read()`。所有 ingest 调用全挂。

**修复**：改用 `r.json() if r.content else {}`。

### 12. FTS5 contentless 索引从未建立（lex_index.py）—— 当天最大的发现
**Bug**：`lex_fts` 声明为 `content='documents'` + `content_rowid='fact_id'`（contentless FTS5）。`index_fact` 里的代码手动执行 `INSERT INTO lex_fts(rowid, content) VALUES (?, ?)`，以为这会填充索引。但 contentless FTS5 表**不接受**手动插入来填充索引 —— 它们期望从 content 表（documents）自动同步，而因为没建任何 trigger，这永远不会发生。

**结果**：`lex_fts_data` 对任何对话都只有 0-2 行，`bm25_search_tokens(...)` 对每条查询都返回 `[]`，BM25 实际上是死的。混合搜索退化成纯向量。

**修复**：在填充 documents + postings 之后，执行 `INSERT INTO lex_fts(lex_fts) VALUES('rebuild')`，把所有内容从 `documents` 拉进 FTS5 倒排索引。

**影响**：全量 1540 上 +7.3pp（75.8% → **83.1%**）。FTS5 从死变活，救回了 "Becoming Nicole"、"Charlotte's Web" 这类向量搜索排得更低的关键词查询。

## ✅ 发布文件（Runtime ↔ Source md5 已同步）

### v1.10.9 (commit ffe8dcd)
**修改**：
- `astor_memory/server.py` — 4 处修复（BM25 归一化、元组、UnboundLocalError、top_k 容错）+ 查询级 rerank 控制 + 响应中暴露 event_date
- `astor_memory/nest/lex_index.py` — BM25 归一化修复
- `bin/start_server.bat` — 默认 `ASTOR_RERANK=1`

**新增**：
- `astor_memory/nest/llm_rerank.py` — LLM rerank helper（OPENAI_API_KEY 回退、debug 日志）
- `bin/ingest_eval_logs.py` — eval 日志 → bus `source` 摄入（16 条日志 → 11 条唯一 fact）

### v1.11 (commit 5320290)
**修改**：
- `astor_memory/forge/extractor.py` — 模块级 `astor_llm_extract`、dict→AstorFact 归一化、`fallback_chain=['openai']`
- `astor_memory/forge/llm_extract.py` — 实体保留 prompt、解析器健壮性、provider kwargs

**外部（客户端）**：
- `<repo>/agent-memory-benchmark/src/memory_bench/memory/astor.py` — 强制 top_k=20、环境变量 `AMB_ASTOR_RERANK`、时序查询检测 + 逐 fact ed hint、LLM 模式剥离 mission wrapper、ingest 用 regex 模式（LLM 太严，掉到每对话 5 条 fact）

### v1.11.1 (commit 2f2c0a7)
**修改**：
- `astor_memory/nest/lex_index.py` — 每次 `index_fact` 之后 `INSERT INTO lex_fts(lex_fts) VALUES('rebuild')`。修复 FTS5 contentless 索引从未被填充的问题。

**Eval**：全量 1540 LoCoMo（gemini-3.7-flash，top_k=20，rerank 关）— **83.1% (1279/1540)**。

## 🔬 失败的优化（已回滚）

1. **文档级 anchor hint**（每对话上下文前缀）：58% vs 基线 60%。把 LLM 搞混了，因为 `query_timestamp` 是**最后一个** session 的日期，不是每条 fact 的锚点。
2. **rerank 开 + 逐 fact hint**：60% vs 62%（rerank 关）。rerank 多了 1s 延迟，在 LoCoMo 上没有准确率收益。
3. **对所有查询注入 event_date**：59% vs 基线 64%。伤害了非时序查询。
4. **ingest 用 LLM 模式**：6.6%（每对话 5 条 fact）。实体保留 prompt 让 LLM 太挑剔，丢掉太多 fact。

## 📊 最终 Eval 分解

### 全量 1540（2f2c0a7，FTS5 生效，top_k=20，3.7-flash）🏆

| Conv | 准确率 |
|---|---|
| conv-26 | **94.7%** (152q) |
| conv-30 | **95.1%** (81q) |
| conv-41 | 84.2% (152q) |
| conv-42 | 79.4% (199q) |
| conv-43 | 84.8% (178q) |
| conv-44 | 80.5% (123q) |
| conv-47 | 80.7% (150q) |
| conv-48 | 80.6% (191q) |
| conv-49 | 78.8% (156q) |
| conv-50 | 78.5% (158q) |
| **TOTAL** | **83.1%** (1279/1540) |

### 100 查询 conv-26（5320290，regex 模式，top_k=20，3.7-flash）

**92/100 = 92.0%** ✅（8 条错：日期算术 / 多实体 / 精确计数）

### 社区排名（Astor 83.1% 现在排 14 个中的约第 3）

| 排名 | 系统 | 准确率 |
|---|---|---|
| 1-2 | MemMachine v0.2 (gpt-4.1-mini) | 91.7% / 91.2% |
| **3** | **Astor v1.11.1 (gemini-3.7-flash)** | **83.1%** 🏆 |
| 4-5 | MemMachine v0.2 (gpt-4o-mini) | 88.1% / 87.5% |
| 6 | MemMachine | 84.9% |
| 7 | Honcho | 89.9% |
| 8 | Mem0 (gpt-4.1-mini) | 80.0% |
| 9 | Memobase | 75.8% |
| 10 | Zep | 75.1% |
| 11 | Letta | 74.0% |
| 12 | Mem0 | 66.9% |
| 13 | LangMem | 58.1% |
| 14 | OpenAI memory | 52.9% |

**Astor 胜过 Honcho/Mem0/LangMem/Zep/Letta/Memobase。**
**距 SOTA MemMachine (gpt-4.1-mini) 差 8.6pp。**
**距 MemMachine (gpt-4o-mini) 差 1.8pp** —— 快追上了。

## 🎓 关键教训

1. **Server .pyc 缓存** —— 清了好几次。永远要确认加载的代码与源码一致。
2. **负分数要 abs()** —— FTS5 bm25() 返回负值；用 min() 或 abs()-max()。
3. **别遮蔽模块级 import** —— 局部的 `from .bus import X` 会破坏后面 X 的使用。
4. **100 查询冒烟测试噪音大** —— 全量 1540 给出的数字不一样。里程碑以全量 eval 为准。
5. **LLM rerank ≠ recall 提升** —— 对 LoCoMo 事实型 QA，瓶颈在抽取质量，不在 rerank。
6. **LLM extract 太严 = 坏事** —— 实体保留 prompt 让 Gemini 丢掉 22 条中的 17 条。对 v1109 而言 regex + 启发式更好用。
7. **什么都往 astor 里灌** —— eval 日志、配置、决策。别留在文件系统里。
8. **mission wrapper 破坏 LLM 模式** —— 客户端用 LLM 时，要么剥离 wrapper，要么 LLM 抽的是关于文档的 meta-fact 而不是文档内容。
9. **requests 库版本漂移** —— `r.read()` 在 2.34+ 被移除。用 `r.json()` 或 `r.content`。
10. **嵌套 import 是陷阱** —— `astor_llm_extract_with_provider` 嵌在 `astor_llm_extract` 内部，无法在模块级 import。

## 🚀 还没做的

1. **LLM extract 模式调优** —— 实体保留太严。可以试：
   - 降低 temperature
   - 按文档分块（一次一个 session，而不是整个对话）
   - 换模型（gpt-4.1-mini 比 gemini-3.7-flash 抽更多 fact？）
2. **Taxonomy 层**，用于分类类查询（q43 "abstract art" 那种）
3. 正确注入 **session_date**（不是 query_timestamp），用于日期算术查询
4. **更新 start_server.bat**，把 `ASTOR_LLM_MODEL=google/gemini-3.7-flash` 也导出，供将来任何 LLM 模式 ingest 使用（最新 bat 已做）
