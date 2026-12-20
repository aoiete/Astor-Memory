# 集成指南 — 把 astor-memory 当作你 AI 的记忆后端

## 为什么选 astor-memory？

**astor-memory 是一个可自托管的记忆服务，设计目标就是成为你所有
AI agent 的共享后端 —— 无论它们用哪个模型或哪个 runtime。**

核心原则（借自 [Memmy 设计哲学](https://mp.weixin.qq.com/s/2AC0yy6HdUMC9EU4DccgFA)
里的 WPS/Office 类比）：

> **Agent 可以换。模型可以换。但积累下来的上下文不能丢。**

astor-memory 就是为此而建。它以本地 REST 服务运行，把 fact 存在
SQLite 里，并暴露 25+ 个 endpoint，任何 HTTP 客户端都能调用。

## 30 秒上手

```bash
# 1. Start the server
pip install astor-memory
astor-memory serve --port 7803

# 2. From any Python agent:
python -c "
from astor_memory.client import AstorClient
c = AstorClient(base_url='http://127.0.0.1:7803', user_id='my-agent')
c.write('User prefers Chinese replies', kind='user_preference', importance=0.8)
facts = c.read('user preferences', top_k=5)
for f in facts: print(f.id, f.content)
"
```

就这么多。同一个 `astor-memory` 服务可以被以下对象调用：
- Hermes Agent（内置 adapter）
- Claude Code（通过本 client SDK）
- Codex CLI（通过本 client SDK）
- 你自己的脚本（通过 REST 或本 SDK）
- 明天换成的一个完全不同的模型

## 跨 agent 保持不变的东西

| 属性 | 是否持久？ | 为什么 |
|---|---|---|
| 用户偏好 | ✅ | 存在 canonical tier |
| R 类规则 | ✅ | importance 0.95，锁定 |
| 失败模式 | ✅ | 打标签以便未来 recall |
| 会话上下文 | ❌（每 session） | 设计如此 —— 上下文属于 session |
| Embedding 模型版本 | ✅ | 在 metadata 里做版本化 |
| ACL 授权 | ✅ | 按 user、按 tier 存储 |

## 你需要迁移什么

如果你要从别的记忆工具切换过来，通常需要保留这些东西：

| 来源 | 路径 |
|---|---|
| Memmy 本地浏览器存储 | 导出 JSON → 脚本 `migrate_memmy.py`（TODO） |
| Chroma | `chroma export` → 批量写入 astor `/v1/write` |
| 手写笔记 | `astor_initial_report.py --user <name>` 生成摘要 |

## 如何与你的 agent 集成

### Python agent（推荐）

使用官方 client SDK：

```python
from astor_memory.client import AstorClient

# At session start — recall user context
client = AstorClient(base_url=ASTOR_URL, user_id="my-agent")
context = client.read(query="user preferences", top_k=10)
system_prompt_block = "\n".join(f"- {f.content}" for f in context)

# During session — capture important findings
if "important insight":
    client.write(content="...", kind="lesson", importance=0.8)

# At session end — store follow-up items
client.write(content="TODO: review trading positions", kind="decision", importance=0.7)
```

### 非 Python agent（任意 HTTP 客户端）

```bash
# Read
curl -X POST http://127.0.0.1:7803/v1/read \
  -H "Content-Type: application/json" \
  -d '{"query":"user preferences","top_k":5,"user_id":"my-agent"}'

# Write
curl -X POST http://127.0.0.1:7803/v1/write \
  -H "Content-Type: application/json" \
  -d '{"content":"User likes Python","kind":"fact","importance":0.6,"user_id":"my-agent"}'
```

### Hermes Agent（零配置）

已经接好了。正常聊天即可 —— gateway hook 会捕获信号，
`astor_recall` tool 会在 session 开始时呈现相关 fact。

## Tier 模型

astor-memory 使用 3 个隔离 tier：

| Tier | ACL | 用例 |
|---|---|---|
| `public` | 任何人可读可写 | 文档、通用知识 |
| `source` | 仅 agent | 内部架构笔记 |
| `private` | 按 user | 用户偏好、个人上下文 |

`client.write()` 的默认 tier 是 `private`。用 `tier="source"` 覆盖。

## Endpoints 参考

| Endpoint | Method | 用途 |
|---|---|---|
| `/v1/health` | GET | server 存活检查 |
| `/v1/read` | POST | 混合向量 + BM25 搜索 |
| `/v1/write` | POST | 新增 fact（自动路由） |
| `/v1/forget` | POST | tombstone（软删除） |
| `/v1/fact/<id>/provenance` | GET | 审计轨迹 |
| `/v1/fact/<id>/lineage` | GET | 父子图谱 |
| `/v1/fact/<id>/restore` | POST | 取消 tombstone |
| `/v1/grant` | POST | 授予 ACL 访问权 |
| `/v1/grant/list` | POST | 列出当前授权 |
| `/v1/merge/find` | POST | 查找重复候选 |
| `/v1/merge/apply` | POST | 合并重复项 |
| `/v1/reflection/run` | POST | 触发自我反思 |
| `/v1/audit/health` | GET | 审计子系统健康度 |
| `/v1/lex/stats` | GET | 词法索引统计 |
| ... 另有 11 个 | | 见 `python -m astor_memory.server --help` |

## 设计哲学

摘自 Memmy 的文章（2026 年 9 月）：

> “Agent 可以换。模型可以换。**不能丢的是此前积累的上下文。**”
>
> “这让我想起 WPS 对 Office 的那段往事 —— **支持对方的文件格式
> 毫无疑问是正确的做法**。对 agent 也是一样。”

astor-memory 把这个哲学应用到记忆层：
- **格式无关** — 任何 HTTP 客户端都能调，任何 agent 都能用
- **向后兼容** — fact schema 有版本；旧 fact 依然可读
- **向前兼容** — 新增 kind/字段不会破坏已有客户端
- **本地优先** — 跑在你自己的笔记本上，而不是别人的云里
- **开源** — MIT 许可，自己改

## 为什么不直接用 Memmy？

| | Memmy | astor-memory |
|---|---|---|
| 跨 agent 记忆 | ✅ | ✅ |
| 本地优先 | ✅ | ✅ |
| 源代码 | 开源 | 开源（MIT） |
| ACL 隔离 | 基础 | 3 tier + 按 user 授权 |
| Embedding 版本控制 | 隐式 | 显式（`embedding_version` 字段） |
| 自审计 / grounding | 手动 | 自动化（`astor_grounding_audit.py`） |
| 技能抽取 | 有 | 有（`astor_skill_extractor.py`） |
| License | — | MIT |

两个可以一起用 —— 它们并不互斥。astor-memory 可以充当持久后端、
Memmy 提供 UI 层，反过来也行。

## Roadmap (v1.15+)

- 针对模糊内容的 LLM 辅助分类
- 基于 embedding 的技能聚类检测
- 用于实时更新的 WebSocket 流
- 多服务器复制（当单机不够时）

## 获取帮助

- GitHub: https://github.com/aoiete/Astor-Memory/issues
- Docs: https://github.com/aoiete/Astor-Memory/tree/main/docs
- Examples: 仓库里的 `examples/` 目录
