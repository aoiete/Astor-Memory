# astor-memory — 设计哲学

## 原则

> **Agent 可以换。模型可以换。但积累下来的上下文不能丢。**

这条由 Memmy 项目在 2026 年 9 月提出的原则，是 astor-memory 的
**核心设计不变量**。每一个 API 设计决策、schema 字段、迁移路径
都要用这个问题来衡量：

> “如果用户明天换了一个 agent，他的上下文还在吗？”

如果答案是否，这个设计就是错的。

## 我们明确优化什么

### 1. **格式无关**

任何 HTTP 客户端都能和 astor-memory 通信。我们暴露的是 REST 上的
朴素 JSON —— 不是自定义协议，不是二进制格式，不是 hermes 专有的 IPC。

- Python SDK：`astor_memory.client.AstorClient`
- curl：`curl -X POST http://...:7803/v1/read`
- JavaScript：标准 `fetch()`
- Rust、Go、Java：照 OpenAPI 规范实现（TODO）

### 2. **向后兼容**

当我们给 fact schema 加新字段时，一律作为**可选**字段加。
旧 fact 照样能加载。旧客户端照样能用。

当我们废弃 endpoint 时，会保留 2 个 minor 版本并附带警告 header。

### 3. **本地优先**

服务默认跑在 `127.0.0.1:7803`。没有遥测、没有云、
不需要对外部服务做鉴权。**你的记忆就在你的机器上，存在 SQLite 里，
你可以用 `sqlite3` 直接读**。

### 4. **自审计**

服务每天审计自己：
- `astor_grounding_audit.py` — 找出无依据的 fact
- `astor_coverage_monitor.py` — 跟踪覆盖率趋势
- `astor_daily_sweep.py` — 合并重复项

审计通过 cron 运行，结果落在 `logs/audit/`。写下某条 fact 的 agent，
正是回头审查这条 fact 是否有依据的那个 agent。这就是问责闭环。

### 5. **Tier 隔离**

三个 tier 强制访问边界：

| Tier | 读 | 写 | 用例 |
|---|---|---|---|
| `public` | 任何人 | 任何人 | 通用知识 |
| `source` | agent | agent | 架构笔记 |
| `private` | owner + 授权 | owner | 个人上下文 |

你不能往别人的 `private` tier 写。没有显式授权你也读不了它。
这在 ACL 层强制执行。

## 我们明确不优化什么

### 不是聊天机器人

astor-memory **不是** AI agent。它不和用户聊天。它不做任何决定。
它是一个记忆服务 —— 一个带智能 recall 的数据库。
任何 agent（或非 agent 的脚本）都能用它。

如果你想要一个用 astor-memory 的聊天机器人，在它上面搭一个。

### 不是向量库

是的，我们用 embedding 做 recall。是的，我们有向量索引。但
**fact 的权威表示是它在 `memory_canonical` 里的那一行** ——
不是向量。向量是索引，不是数据。

这一点很重要，因为：
- 你可以 `sqlite3 astor_bus.db` 读到一切
- 你可以 `grep` 关键词
- 你可以写 SQL 查询做审计

纯向量库做不到这些。

### 不是知识图谱

我们有 lineage（`parent_fact_ids`）和溯源追踪。但
**主要结构是扁平的 fact**，不是图。我们不把实体硬塞进固定 schema；
我们让 fact 从用户输入里自然涌现。

如果你需要知识图谱，用 `/v1/fact/<id>/lineage` 和
`/v1/fact/<id>/provenance` 在 astor-memory 之上搭一个。

## WPS / Office 的类比

2000 年代初，Microsoft Office 和 WPS Office 为文档格式的主导权
大打出手。赢的不是功能最好的那个 —— 是能读对方文件的那个。

当你能在 WPS 里打开 `.doc` 时，切换成本就降了。用户按功能选，
而不是按锁定选。

**对 AI agent 也一样。** 如果 agent A 能读 agent B 的记忆，
切换成本就降了。用户按能力选，而不是按锁定选。

astor-memory 的工作就是当**那个格式层** —— 一种任何 agent 都能
读写的共享记忆文件格式。

## 开源承诺

- **MIT 许可** — 随便用、随便改、随便发
- **公开 GitHub** — issue、PR、release 全部可见
- **版本化发布** — 每个 commit 都打 `vX.Y.Z` 标签
- **迁移脚本** — schema 变更时迁移是自动化的
- **CI 里的测试** — 每个 PR 都跑 `pytest`；`eval/recall.json` 是
  回归套件

## 这对用户意味着什么

你可以：
1. 今天就在本地跑 astor-memory
2. 明天换 agent 而不丢上下文
3. 换模型而不重写记忆
4. 复制 SQLite 文件就换电脑
5. 导出 fact 到 JSON 就换托管方

你**不能**：
1. 被锁进某个专有格式
2. 因为升级而丢上下文
3. 让你的记忆被卖掉或泄漏

## 另见

- `docs/integration.md` — 如何与你的 agent 集成
- `README.md` — 快速上手与架构概览
- `docs/releases/` — 逐版本变更日志
