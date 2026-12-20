# Muse ↔ Astor 集成指南

**日期**: 2026-09-30
**astor 版本**: v1.16.17+
**范围**: Muse（或任何外部 agent 平台）的 agent 如何把 Astor 加为记忆后端。

---

## TL;DR

```bash
# 1. Register Muse as a known platform
curl -X POST http://<astor-host>:7803/v1/binding/platform \
  -H 'Content-Type: application/json' \
  -d '{"platform_id":"muse","account_token":"<muse_api_token>","base_url":"https://api.muse.example.com","platform_kind":"muse"}'

# 2. Register each Muse user (or pre-existing ones)
curl -X POST http://<astor-host>:7803/v1/binding/user \
  -H 'Content-Type: application/json' \
  -d '{"user_id":"muse_user_001","short_alias":"alice","role":"user","subscription_plan":"vip","default_tier":"public"}'

# 3. Bind Muse's chat_id to the user
curl -X POST http://<astor-host>:7803/v1/binding/bind \
  -H 'Content-Type: application/json' \
  -d '{"platform_id":"muse","chat_id":"<muse_internal_chat_id>","user_id":"muse_user_001","scope":"dm"}'

# 4. Verify
curl 'http://<astor-host>:7803/v1/binding/lookup?platform=muse&chat_id=<muse_internal_chat_id>'
```

就这么多。现在 Muse agent 可以调 Astor 的 `/v1/write` / `/v1/read`，
而 Astor 知道是谁在调。

---

## 架构

### 3 层 Bot Binding（SSoT = `bot-binding.db`）

```
┌──────────────────────────────────────────┐
│  Astor Server (port 7803)               │
│  ┌─────────────────────────────────┐    │
│  │  /v1/write /v1/read /v1/skill  │    │
│  │  ...                           │    │
│  │  identity resolution:          │    │
│  │  1. headers (X-Astor-Platform  │    │
│  │     + X-Astor-Chat-Id)         │    │
│  │  2. body.platform + chat_id    │    │
│  │  3. body.user_id (dev mode)    │    │
│  └────────────┬────────────────────┘    │
│               │                          │
│               ▼                          │
│  ┌─────────────────────────────────┐    │
│  │  bot-binding.db                │    │
│  │  ├─ platforms (muse, slack...) │    │
│  │  ├─ bindings  (chat→user)      │    │
│  │  └─ user_meta (role/plan/tier) │    │
│  └─────────────────────────────────┘    │
└──────────────────────────────────────────┘
```

### Astor 知道每个用户的什么

| 字段 | 用途 | 示例值 |
|---|---|---|
| `role` | tier 访问的 ACL | `admin`、`user` |
| `subscription_plan` | 配额 / 优先级路由 | `power`、`vip`、`free` |
| `default_tier` | fact 默认落到哪 | `admin`、`private`、`public` |
| `trusted_agent` | 跳过某些 ACL 门 | `0` 或 `1` |
| `timezone` | 每用户时区，用于日期运算 | `UTC`、`Asia/Shanghai` |

**ACL 行为**（已锁定）：

| 调用方 | 写 `public` | 写 `private`（自己桶） | 写 `admin` | 读 `source` |
|---|---|---|---|---|
| `role=admin` | ✓ | ✓ | ✓ | ✓ |
| `plan=vip` | ✓ | ✓（自己的 `<user_id>` 桶） | ✗ | ✗ |
| `plan=free` | ✓ | ✗ | ✗ | ✗ |

---

## Muse Agent：逐步说明

### Step 1：拿到 Astor endpoint URL

astor 默认跑在 `http://127.0.0.1:7803`（仅 localhost）。
外部访问请用反向代理（例如 Cloudflare Tunnel、nginx）——
**不要在没有鉴权的情况下把 7803 端口直接暴露到公网**。

生产环境推荐：
- 公网 DNS：`astor.yourdomain.com` → Cloudflare Tunnel → `http://localhost:7803`
- 或前置一个带 API key 鉴权的负载均衡器

### Step 2：把 Muse 注册为平台

这一步把 Muse 的 bot 凭据存进 `platforms` 表，让 astor 能校验
进来的调用。

```bash
curl -X POST $ASTOR_BASE/v1/binding/platform \
  -H 'Content-Type: application/json' \
  -d '{
    "platform_id": "muse",
    "platform_kind": "muse",
    "account_id": "muse_main_bot",
    "account_token": "<MUSE_BOT_TOKEN_FROM_MUSE_DASHBOARD>",
    "base_url": "https://api.muse.example.com"
  }'
```

响应：
```json
{"ok": true, "platform_id": "muse", "platform_kind": "muse"}
```

### Step 3：注册每个 Muse 用户

对每个你想给记忆的 Muse 用户：

```bash
# Example: VIP user "alice" on Muse
curl -X POST $ASTOR_BASE/v1/binding/user \
  -H 'Content-Type: application/json' \
  -d '{
    "user_id": "alice",
    "short_alias": "alice",
    "display_name": "<user_a>",
    "real_name": "<user_a>",
    "role": "user",
    "subscription_plan": "vip",
    "timezone": "America/Edmonton",
    "tz_offset_hours": -6,
    "default_tier": "public",
    "trusted_agent": false
  }'
```

给 admin（你 = 平台 owner）：
```bash
curl -X POST $ASTOR_BASE/v1/binding/user \
  -H 'Content-Type: application/json' \
  -d '{
    "user_id": "you",
    "short_alias": "you",
    "display_name": "Your Name",
    "role": "admin",
    "subscription_plan": "power",
    "default_tier": "admin",
    "trusted_agent": true
  }'
```

### Step 4：把 Muse 的 chat id 绑定到用户

Muse 内部有自己的 chat_id（例如 user-session-id、conversation-id）。逐个绑定：

```bash
curl -X POST $ASTOR_BASE/v1/binding/bind \
  -H 'Content-Type: application/json' \
  -d '{
    "platform_id": "muse",
    "chat_id": "<muse_internal_chat_id_for_alice>",
    "user_id": "alice",
    "scope": "dm"
  }'
```

每个用户重复一次。`(platform_id, chat_id)` 对是主键 ——
重新绑定会更新 user_id。

### Step 5：Muse Agent 调用 Astor

每次 Muse agent 交互时，Muse 代码做：

```python
import requests

ASTOR = "http://astor.yourdomain.com"
MUSE_PLATFORM = "muse"
MUSE_CHAT_ID = "<current_muse_chat_id>"

# Identity resolution: Muse knows which chat_id → which user
r = requests.get(f"{ASTOR}/v1/binding/lookup",
                 params={"platform": MUSE_PLATFORM, "chat_id": MUSE_CHAT_ID})
who = r.json()
# who = {"user_id": "alice", "role": "user", "plan": "vip", "default_tier": "public", ...}

# Write fact about Alice
requests.post(f"{ASTOR}/v1/write", json={
    "text": "Alice prefers dark mode in her dashboards",
    "tier": who["default_tier"],   # "public" for VIP
    "user_id": who["user_id"],     # "alice"
    "kind": "fact",
    "pii_scan": True,
})

# Recall Alice's preferences
r = requests.post(f"{ASTOR}/v1/read", json={
    "query": "Alice dark mode preference",
    "tier": who["default_tier"],
    "user_id": who["user_id"],
    "top_k": 5,
})
results = r.json()["results"]
```

### Step 6（可选）：线路上的鉴权

astor 的 endpoint 默认不要求鉴权（依赖网络隔离）。生产环境：

1. **带 API key 的反向代理**（推荐）：
   ```nginx
   location /v1/ {
     if ($http_x_api_key != "<your_shared_key>") { return 403; }
     proxy_pass http://localhost:7803;
   }
   ```

2. **或者把平台的 account_token 当共享密钥**：
   Muse → astor：带上 `Authorization: Bearer <MUSE_BOT_TOKEN>` header。
   astor 未来的 v1.17.x 会在 `/v1/binding/*` endpoint 上校验它。

---

## Muse 能得到什么

绑定之后，Muse agent 代表任意用户可以：

| 能力 | Astor API | 作用 |
|---|---|---|
| **长期记忆** | `POST /v1/write` | 存储关于用户的事实 |
| **Recall** | `POST /v1/read` | 找出相关的历史 fact |
| **跨 session 连续性** | `tier=private + user_id=<their_id>` | 跨 Muse session 召回 |
| **自进化技能** | `POST /v1/skill/<name>/invoke` | 使用 MemSkill 式技能库 |
| **技能链** | `POST /v1/skill/chain` | 组合 coref + path_score + episode_link |
| **纠正捕获** | `POST /v1/correction` | 当用户说“不是，那错了” |
| **Episode（原始文本）** | `POST /v1/episode` | 存完整对话块作为证据 |
| **双时态** | `POST /v1/bitemporal/invalidate` | 信息变化时把旧 fact 标记失效 |
| **审计 / 卫生** | `GET /v1/audit/orphans` | 找出低质量 fact |
| **技能库发现** | `GET /v1/skill` | 列出可用技能 |

---

## Muse → Astor 上线检查清单

对真实用户上线之前：

- [ ] 注册 Muse 平台（Step 2）
- [ ] 注册所有 Muse 用户（Step 3）
- [ ] 绑定所有 Muse chat_id（Step 4）
- [ ] 配好带 API key 鉴权的反向代理
- [ ] 决定 tier 映射（多数 Muse 用户 = `free`，重度用户 = `vip`，owner = `admin`）
- [ ] 用一个真实用户端到端测 write+read 流程
- [ ] 验证身份解析可用（`/v1/binding/lookup` 返回预期用户）
- [ ] （可选）配置周期性的 `/v1/audit/orphans` 清理 cron

---

## 示例：Admin vs VIP vs Free

```python
# Admin (Muse platform owner = you)
who = {"user_id": "you", "role": "admin", "default_tier": "admin", "plan": "power"}
# Writes to admin tier (full access)

# VIP user
who = {"user_id": "alice", "role": "user", "default_tier": "public", "plan": "vip"}
# Writes to public tier + own private bucket
# Recall across sessions

# Free user
who = {"user_id": "bob", "role": "user", "default_tier": "public", "plan": "free"}
# Public tier only
# No private bucket (recall won't cross sessions unless they upgrade)
```

---

## 未来工作

- **首条消息自动发现**：Muse agent 可以通过 `/v1/binding/lookup` 问 astor
  “你认识这个用户吗？”。如果 404 → Muse 可以调 `/v1/binding/user`
  + `/v1/binding/bind` 自注册（需 admin 批准 token）。
- **每用户配额追踪**：扩展 `user_meta` 加 `monthly_writes`、`monthly_recalls`
  用于计费。
- **MCP server**：v1.16.7 已在 8766 端口通过 MCP 暴露 astor ——
  如果 Muse 会说 MCP，可以走那条路而不是裸 HTTP。

---

**参考**：作为 v1.16.17 发布（`POST /v1/binding/{platform,user,bind}`
+ `GET /v1/binding/{lookup,list}`）。
