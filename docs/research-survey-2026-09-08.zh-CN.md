# 记忆系统调研 (2026-09-08)

Astor-Memory 架构决策的参考文档，作为将来 ship 工作的钩子保留。
不是承重结构 —— 过期了可以直接删。

## 范围

2026-09-08 应项目 operator 要求调研了
**akitaonrails/ai-memory**（5.9k★，MIT，Rust）。
其他相邻项目（basic-memory、agentmemory、cognee、mem0、PowerMem）
已在 [`ACKNOWLEDGEMENTS.md`](../ACKNOWLEDGEMENTS.md) 和
[`ARCHITECTURE.md`](./architecture.md) 中覆盖。

## ai-memory 一览

- 单个 Rust 二进制 + FTS5 + SQLite。提供 Docker 镜像 + Arch AUR 包。
- **磁盘上的 Markdown wiki** 是真相来源；SQLite 索引是*派生的*，
  随时可以从文件重建（`grep`、`rsync`、Obsidian）。
- **20+ agent harness**，通过 MCP / 生命周期 hook 接入（Claude Code、
  Codex、Cursor、Gemini CLI、OpenCode、Grok、Devin、Kimi、Kiro、
  Hermes Agent 标为 "Community" 等）。
- **Handoff 协议** —— 类型化、有归属、只被认领一次。README 明确划线：
  “Handoffs are a protocol here, not a convention.”
- 每次变更都有**审计日志**。实测写入上限约 700/s。
- **Zero-LLM 模式** —— capture / search / handoff 全都不需要任何
  API key（仅 FTS5）。
- 他们引用的影响来源：Karpathy LLM Wiki、agentmemory、basic-memory、
  cognee、Hermes Agent、A-MEM。

## 架构对比

| | **ai-memory** | **Astor-Memory** |
|---|---|---|
| 形态 | 一个 Rust 二进制 + Docker | 可 pip 安装的 Python 包（`am` CLI + FastAPI server） |
| 真相来源 | Git 支撑的 markdown wiki | SQLite（9-db 布局：3 store × 3 tier + 每用户 private） |
| 搜索 | FTS5 + 可选向量 rerank | FTS5 BM25 + multilingual-e5-large embedding + 混合合并 |
| LLM 依赖 | 可选（zero-LLM 模式 = 单人工作的默认） | 可选（auto_relax + grounding audit 用 LLM；recall 不用也能跑） |
| 跨 agent | 20+ harness，经 MCP | 仅 Hermes（为一个 bot operator 栈设计） |
| 多用户 | auth + 按人归属 + 审计日志 | store 级 ACL 矩阵 + bot-binding + 每用户 private |
| 跨机器 | 一台 server、多个 client（homelab 模式） | 一台 server、多个 client（中心 server 模式，`ASTOR_DIR` 隔离） |
| Handoff | 一等公民，类型化，认领一次 | 隐式（同一 agent 续跑；跨 agent 靠共享 bus） |
| 生命周期 | hook 捕获 + session 结束整合 | 捕获 hook + forge extractor + nest promotion + decay/merge |
| 审计 | 每次变更一条日志，实测写入上限 | grounding audit + R 类强制 + 每请求 bus 追踪 |

## 我们想借鉴的

1. **“朴素 markdown 作为对等 SSoT”的定位。**
   ai-memory 卖力宣传“你的记忆就是普通 markdown；grep 它、
   用 Obsidian 打开它、手工编辑它”。Astor 可以长出一条类似的
   从 bus 导出的路径，让 operator 把 fact dump 成 wiki 页面，
   并信任它是 1:1 镜像。*未实现 —— 作为钩子保留。*

2. **把 Zero-LLM 模式当头条特性。**
   他们的 quickstart 不需要任何 API key 就能跑。我们的 `astor_recall`
   混合检索在没有 embedding 模型时已经能优雅降级
   （BM25 + 纯 lex 路径），但我们没有宣传它。**已在 README 中记录**
   （v1.14.4+）。

3. **类型化的跨 fact 边。**
   ai-memory 用 `typed-edges.md` 编码 `fixes`、`contradicts` 之类关系。
   我们每条 fact 上已经有 `tags` JSON —— 未来的 helper 可以写
   `["edge:fixes", "edge:causes"]` 来编码同样的语义，而不需要
   schema 迁移。*未实现 —— 作为钩子保留。*

## 我们明确不抄的

- **单二进制 Docker 部署。** operator 在 Windows 上跑 Python 栈；
  Docker 是我们不需要的开销。
- **20+ harness 跨兼容。** Astor 有意限定在单个 operator 的栈
  （Hermes + Discord/Telegram/WeChat）。去同时服务
  Claude Code / Codex / Cursor 会稀释项目。
- **“编译而非检索”（Karpathy 式 LLM Wiki）。** 我们用混合检索
  （BM25 + embedding rerank）。纯编译会丢掉我们每条 recall 结果
  都附带的引用优先属性。
- **把 markdown 文件作为主要 SSoT。** 对 9-db 布局而言 bus SQLite
  在运维上更快；markdown 会迫使 private tier 做每用户目录拼接。

## 状态 (2026-09-08)

- README 已更新，加入调研条目 + zero-LLM 特性行。
- 本文件是持久参考。如果 ai-memory 发布破坏性 API 变更或
  影响我们定位的新版本，请更新本文件，而不是把笔记散落各处。
- 重新调研的分诊标准：ai-memory 的 **typed-edges v1** 正式 GA，
  或 agent-memory topic 下出现一个跨过 1k★ 且在多用户 /
  跨机器维度上有实质差异的新项目。
