# 反对 / 纠正捕获协议 (v1.15.57)

> **为什么有这个。** 当用户对 AI agent 说“你搞错了”或“别再做 X 了”，
> 这条教训是金子 —— 但前提是它能活过当前 session。
> OpenClaw 的 `self-improving` 模式（见 `mp.weixin.qq.com/s/_qnX11asfGdS9V_tXw2zMQ`）
> 把它叫作“错题本”。astor-memory 用同一思路实现：把
> `memory_experience` 表（v1.6.0 发布）通过 HTTP 暴露出来，
> 并从 `/v1/write` 自动 fork 出 `kind=correction` 的写入。

## 三个 endpoint

| Endpoint | 用途 | 何时调用 |
|---|---|---|
| `POST /v1/experience` | 捕获一次反对（错误或纠正） | Agent 检测到用户反对（文本 + 触发词），或用 `client.correct()` SDK helper |
| `POST /v1/experience/match` | 召回匹配某查询的历史反对 | 在执行一个可能重蹈已知纠正的动作之前 |
| `POST /v1/consult`（扩展） | 响应式 consult 现在包含 `experience` 字段，内含自动匹配到的反对 | 任何你本该调 `/v1/consult` 的场合 |

### 另外还有 `POST /v1/write` 里的自动 fork

当你写入 `kind ∈ {correction, pushback, user_correction, failure_pattern, lesson}`
的 fact 时，astor 会**自动**在 canonical fact 旁边插一行 `experience`。
同样的 dedup + 3 次出现 HOT 提升逻辑照常生效。**客户端无需 opt-in。**

### 另外还有 `after_request` 中间件

`/v1/read`、`/v1/write`、`/v1/consult` 在存在匹配 experience 时，
响应会自动带上 `X-Astor-Experience-Warning` header。
外部 agent 不需要记得去查 —— 警告自己会冒出来。

## 字段参考 (`POST /v1/experience`)

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `text` / `action_summary` | str | 是 | agent 做错了什么（或尝试了什么）。4+ 字符。 |
| `outcome` | str | 否 | `success` / `partial` / `failure` / `neutral`。`failure` + `partial` 自动标记为反对。 |
| `reflection` | str | 否 | 为什么出错。 |
| `next_step_hint` | str | 否 | 下次该怎么做。 |
| `trigger_keywords` | list[str] | 否 | 用于 dedup + recall 匹配。前 5 个参与 dedup hash。 |
| `trigger_fact_ids` | list[int] | 否 | 相关 fact_id（例如来自 `/v1/write`）。 |
| `user` / `actor` | str | 否 | 默认 `admin`。 |
| `tier` | str | 否 | admin 默认 `source`，其他默认 `private`。 |
| `source_session_id` | str | 否 | 用于溯源。 |
| `importance` | float | 否 | 反对默认 0.85，中性 experience 默认 0.7。 |

### 响应

```json
{
  "experience_id": 1234,
  "occurrence_count": 3,
  "deduped": true,
  "dedup_hash": "eb6604daf622622b",
  "promoted_to_hot": true,
  "kind": "pushback_correction",
  "importance": 0.95
}
```

`promoted_to_hot=true` 表示已达 3 次出现的阈值；`importance` 已被提到 0.95。

## 反对自动检测

以这些触发短语开头的文本会自动标记为反对
（无需显式设置 `outcome=failure`）：

```
不对 / 错了 / 应该是 / 搞错了 / 你错了 / 你搞错 /
no, / wrong / that's wrong / should be / actually /
别再 / stop / don't / 不应该
```

## Dedup 行为

两条 experience 互为重复，当且仅当
`(actor, text.strip(), sorted(trigger_keywords[:5]))` 产生相同的 SHA-256 前缀。
同一主题的重复反对会**递增 `invocation_count`**，并在达到 3 次时
自动把 `importance` 提升到 0.95。

dedup hash 以 `[dedup:XXXXXXXXXXXXXXXX]` 前缀的形式存放在 `reflection` 列里。
查找用 `instr(reflection, '[dedup:HASH]') > 0`（精确子串 —— 避开
前缀中 `[ ]` 字符带来的 LIKE 通配符陷阱）。

## SDK 用法（Python）

```python
from astor_memory.client import AstorClient
client = AstorClient(base_url="http://127.0.0.1:7803", user_id="my-agent")

# Capture a pushback (one call, server handles dedup + count + HOT promote)
result = client.correct(
    text="agent shouldn't kill gateway without user approval",
    reflection="auto-killed hermes PID 27364 on 2026-07-23",
    next_step_hint="ask user before restarting any service",
    trigger_keywords=["restart", "gateway", "kill"],
    outcome="failure",
)
print(result)
# {'experience_id': 14, 'occurrence_count': 1, 'deduped': False, ...}

# Before a risky action, recall past pushbacks
hits = client.match_experiences("restart hermes", top_k=3)
for h in hits:
    if h['occurrence_count'] >= 3:
        print(f"HOT rule ({h['occurrence_count']}x): {h['next_step_hint']}")
```

## 响应上发布的 header

| 响应 header | Endpoint | 含义 |
|---|---|---|
| `X-Astor-Experience-Warning` | `/v1/read`, `/v1/write`, `/v1/consult` | 最匹配的 experience：`id | occ:N | HOT/warm | summary` |
| `X-Astor-Experience-Id` | `/v1/write` | 自动 fork 出的 experience id（仅在 `kind ∈ correction 类` 时） |
| `X-Astor-Experience-Occurrence` | `/v1/write` | 自动 fork 之后的新出现次数 |
| `X-Astor-Experience-Matches` | `/v1/read` | 前 3 条匹配 experience 的 ID，逗号分隔 |

HTTP header 必须是 latin-1（RFC 7230），所以非 ASCII 的摘要文本会被
尽力替换（latin-1 范围外的字符变成 `?`）。响应体字段则是完整 UTF-8。

## 生命周期

```
POST /v1/experience  ──┐
                       ├─→  memory_experience row + dedup check + count
POST /v1/write         ┘                  ↓
   kind=correction ────────────────────→   invocation_count += 1
                                            ↓ (≥ 3)
                                       importance = 0.95 (HOT)
                                            ↓
match_experiences()  /v1/experience/match  /v1/consult  /v1/read middleware
                                            ↓
                                       X-Astor-Experience-Warning header
                                       + recall body field
```

## 版本

在 **astor-memory v1.15.57**（2026-09-30）发布。
底层是 `memory_experience` 表（最初在 v1.6.0 发布 —— 这次是协议暴露，
不是 schema 变更）。24 个单元测试通过。

## 另见

- `astor_memory/bus/schema.py` 中的 `memory_experience` schema（CREATE TABLE 块）
- `astor_memory/bus/store.py` 中的 `AstorBus.insert_experience` / `match_experiences`
- 客户端 SDK：`astor_memory.client.AstorClient.correct` / `match_experiences`
- 背景阅读："Self-learning三层进化机制"（红尘炼AI 微信公众号，2026-09-30）
