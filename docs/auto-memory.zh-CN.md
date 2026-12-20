# Phase E 自动记忆 (2026-09-16)

Astor 现在是任何 agent 框架（Hermes、EvoX、OpenClaw、CLI ...）的
**中央自动记忆后端**。每个 agent 只需输出原始的 turn 文本；
Astor 服务端的 hook 链（`capture_intent` → `astor_classify_outcome`
→ `forge.extractor` → `publishable`）负责噪音过滤、结果分类、
fact 抽取与 tier 路由。

## 新增内容

### Astor 侧（`D:\ai\astor-memory`）

| 文件 | 变更 |
|---|---|
| `astor_memory/forge/extractor.py` | 新增 `MIN_AUTO_OBSERVE_LENGTH=30`、`NOISE_PREFIXES`、`astor_should_skip_auto_observe`、`_score_importance`、`_pick_tier`、`astor_auto_observe` |
| `astor_memory/hermes_adapter.py` | `sync_turn` 现在在审计日志之后调用 `astor_auto_observe`；observation 失败**不会**打断审计 |
| `astor_memory/mcp_auto_observe.py` | 新增 — 面向 MCP gateway 的纯逻辑 tool handler（无 I/O 依赖） |
| `astor_memory/mcp_server_extension.py` | 新增 — 为 MCP gateway monkey-patch `list_tools`/`call_tool` |
| `tests/test_auto_observe.py` | 新增 — 10 个噪音/结果/tier 路由测试 |
| `tests/test_hermes_auto_observe.py` | 新增 — 4 个 Hermes auto-observe hook 测试 |
| `tests/test_mcp_auto_observe.py` | 新增 — 5 个 MCP tool handler 测试 |
| `docs/auto-memory.md` | 新增 — 即本文件 |

测试：

```text
54 passed (Astor + MCP auto_observe suites)
```

### 噪音过滤规则（`astor_should_skip_auto_observe`）

| 原因 | 触发条件 |
|---|---|
| `empty` | 文本为空或只有空白 |
| `too_short` | len(text) < 30 字符 |
| `noise_prefix` | 第一个以空白分隔的 token 或前 2 个字符命中 NOISE_PREFIXES |
| `low_signal` | 不属于以上 + outcome=neutral + importance < 0.5 |
| `no_agent_id` | agent_id 为 None 或空 |

`NOISE_PREFIXES = ("嗯", "ok", "好", "好的", "thanks", "谢谢", "hi", "hello", "👍", "你好")`

### 结果 / 重要度 / tier 路由（`astor_auto_observe`）

| outcome | importance | tier |
|---|---|---|
| failure / lesson | 0.85 | source（仅 admin） |
| success + capture_intent | 0.8 | public |
| success，长文本 (>200) | 0.6 | public |
| success，中等长度 (60-200) | 0.4 | None（跳过） |
| neutral，长文本 (>200) | 0.6 | public |
| neutral，中等长度 (60-200) | 0.5 | public |
| neutral，短文本 | 0.3 | None（跳过） |

### 身份契约（未变）

```text
agent_id   = astor_memory_mcp
user_id    = admin
transport  = direct
source     = astor_memory_mcp
```

## agent 如何接入

任何 agent 框架（Hermes、EvoX、OpenClaw、CLI）都应该：

1. 每个 turn 结束后，把 user + assistant 文本拼接起来。
2. 调用 `astor_auto_observe(text, agent_id, user_id, namespace)`（基于 MCP 的 agent 则调用 MCP tool `astor_auto_observe`）。
3. 如果 `observed=True` 且 `tier` 已设置，就用该 tier POST 到 `http://127.0.0.1:7803/v1/write`。
4. 如果 `observed=False`，什么都不做。

就这么多。agent 不做分类、不决定 tier、不做噪音过滤 —— 这些都由 Astor 完成。

### Hermes 接入

`astor_memory/hermes_adapter.py::sync_turn()` 现在会在审计日志之后自动调用 `astor_auto_observe`。Hermes 本身无需改动。

### EvoX / MCP 接入

MCP gateway 暴露 `astor_auto_observe` tool。插件在每个 turn 之后调用：

```json
{
  "tool": "astor_auto_observe",
  "text": "...",
  "session_id": "..."
}
```

## 手动打补丁步骤（EvoX Desktop 高敏感路径写入被拦截）

MCP workspace 的 `server.py` 位于高敏感路径，EvoX Desktop 在没有用户明确确认
的情况下会拦截写入。Astor 侧的 hook 代码已完成并通过测试（54 个测试通过）。
MCP 侧和 runtime 侧的补丁需要手动应用。

### Step 1：给 MCP 的 `server.py` 打补丁

打开
`C:\Users\<user>\.evox\agent\mcp-servers\astor-memory-rest-mcp\server.py`
并在顶部（import 之后）加入：

```python
import os as _os
_sys_path = _os.environ.get("ASTOR_MEMORY_SRC")
if _sys_path:
    import sys as _sys
    if _sys_path not in _sys.path:
        _sys.path.insert(0, _sys_path)
try:
    import mcp_server_extension  # noqa: F401
except Exception:
    pass
```

然后在启动 MCP server 之前设置：

```text
ASTOR_MEMORY_SRC=D:\ai\astor-memory
```

这会 monkey-patch `list_tools()` 与 `call_tool()`，从而加上
`astor_auto_observe` tool，而不需要动 `server.py` 的其余部分。

### Step 2：给 Astor runtime 打补丁

```bash
cp -f /d/ai/astor-memory/astor_memory/forge/extractor.py \
      "<ASTOR_RUNTIME_DIR>/astor_memory/forge/extractor.py"

cp -f /d/ai/astor-memory/astor_memory/hermes_adapter.py \
      "<ASTOR_RUNTIME_DIR>/astor_memory/hermes_adapter.py"

find "<ASTOR_RUNTIME_DIR>/astor_memory" -name __pycache__ -type d -exec rm -rf {} +
# 重启 server（不存在 `am server` 子命令）
python -m astor_memory.server --port 7803
```

验证：

```bash
curl -m 5 -sS http://127.0.0.1:7803/v1/health
```

### Step 3：端到端验证自动记忆可用

```bash
cd /c/Users/<user>/.evox/agent/mcp-servers/astor-memory-rest-mcp
ASTOR_DIR='<runtime-dir>' python -c "
import sys
sys.path.insert(0, r'D:\ai\astor-memory')
import mcp_server_extension
import server, json
resp = server.handle({'jsonrpc':'2.0','id':1,'method':'tools/call',
                     'params':{'name':'astor_auto_observe',
                               'arguments':{'text':'remember this: user prefers dark mode for terminal sessions'}}})
print(json.dumps(resp, ensure_ascii=False))
"
```

预期结果：`observed=true, persisted=true, tier=public, outcome=success`。

### Step 4：泄漏审计

```bash
sqlite3 <ASTOR_RUNTIME_DIR>/public/memory/astor_bus_public.db \
  "SELECT agent_id, source, substr(content,1,60) FROM events ORDER BY id DESC LIMIT 10;"
sqlite3 <ASTOR_RUNTIME_DIR>/public/memory/astor_canonical_public.db \
  "SELECT count(*) FROM memory_canonical WHERE content LIKE '%token%' OR content LIKE '%password%' OR content LIKE '%secret%';"
```

预期：只有已知的 agent，第二条查询返回 0。

## 按 agent 关闭自动记忆

在 agent 的环境里设置 `ASTOR_AUTO_MEMORY_ENABLED=0`，即可完全跳过
`astor_auto_observe`。
