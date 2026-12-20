# Astor Peer Network — 架构与现状

**现状 (v1.15.23, 2026-09-28)**：Phase 1-5 + PPS（peer public search）+
dashboard 面板 + 每 peer 速率限制 + 信任自动更新均已发布。
本文档是 peer 子系统的权威参考。

---

## 开篇论点

> **一个人的记忆是有限的。所有 astor peer 的集体记忆则无界增长。**

每个 peer 发布：(a) 身份 —— `peer_id` + `ed25519` 密钥对；(b) 个人
信任决策 —— 信任谁、拉黑谁；(c) 信任加权信号 —— rekey 通知、
fact 溯源、搜索结果、同步频率。合在一起，peer 构成一个任何单一
节点都无法独自容纳的分布式长期记忆。Astor 不是备份系统。
**Astor 是一个记忆系统，其上限随每一个加入的头脑而增长。**

本文档涵盖今天已发布的全部内容（v1.15.23），以及威胁模型和
运维配方。未来的 phase 会扩展本文件。

---

## 已发布内容 (v1.15.23)

| Phase | 内容 | 状态 |
|---|---|---|
| **Phase 1** | peer_id + ed25519 密钥对 + status CLI | v1.14.67 已发布 |
| **Phase 2** | peer_relationships 表（friend/blacklist/whitelist/pending）、`am peer friend add/list/remove`、social_graph 导出/导入 | v1.14.68 已发布 |
| **Phase 3** | 签名 rekey 通知（peer_id 变更时自动触发）、gossip 协议 | v1.14.72 已发布 |
| **Phase 4** | 每 peer 的 topic_index、`/v1/read` 中的 topic 感知路由 | v1.14.70 已发布 |
| **Phase 5** | topic 感知混合 recall + topic_boost | v1.14.71 已发布 |
| **PPS wire format** | `GET /v1/peer/public_search` — 签名的 ed25519 请求 | v1.15.18 已发布 |
| **PPS REST CRUD** | `/v1/peer/{list, add, <pid>/{trust, allow-search, blacklist, unblacklist}}, DELETE <pid>` | v1.15.19 已发布 |
| **PPS dashboard** | "Peer Friends" 面板：行内 trust + allow 开关 + block + delete | v1.15.19 已发布 |
| **PPS bugfix** | `PeerSearchResult` 上的 `to_dict()`（v1.15.19 → v1.15.20） | v1.15.20 已发布 |
| **PPS auto-recall** | `/v1/peer/recall`（本地为空时向好友扇出） | v1.15.21 已发布 |
| **PPS rate limit** | 每 peer 1000 req/24h（环境变量 `ASTOR_PEER_RATE_LIMIT_PER_24H`） | v1.15.22 已发布 |
| **Trust auto-update** | 每次成功 adopt +1；30 天衰减扫描 -5 | v1.15.23 已发布 |

五个独立的面（Phase 1-5）加六层 PPS。新代码是**门控的**、
**opt-in 的**、**限速的** —— 见下文威胁模型一节。

---

## 身份模型

```
peer_id  = astor:<sha256(DB_path + first_run_ts)[:32]>
keypair  = ed25519 (signing only, not identity anchor)
```

### 为什么是 DB 绑定而非 key 绑定

| 方案 | 优点 | 缺点 |
|---|---|---|
| sha256(public_key) | 不可伪造 | 重装 = 新 ID = 丢掉所有好友关系 |
| sha256(DB_path + ts) | 用同一个 DB 重装可保留 ID | 任何拿到 DB 的人都能伪造 peer_id |
| **我们的选择：sha256(DB_path + ts)** | DB 是核心资产。丢 key 不丢身份。 | 需要单独的签名机制来保证真实性 |

DB 才是真正的记忆。key 只是签名工具。只要你的 DB 还在，
你的 peer_id 就在。如果丢了 key，你可以重新生成一个并向好友
广播一条 **rekey 通知**（Phase 3）。

### 磁盘上的文件

```
$ASTOR_DIR/identity/
├── peer_id           # "astor:<32-hex>" (38 bytes)
├── first_run_ts      # ISO 8601 (20 bytes)
├── keypair.json      # {private_key, public_key, generated_at} (177 bytes)
└── relationships.db  # SQLite: peer_relationships, topic_index, rekey_log
```

权限：
- Unix：对 `keypair.json` 执行 `chmod 600`（签名私钥敏感）
- Windows：用 `icacls` 关闭继承，只授予当前用户

### Rekey 流程（已发布）

当 `peer_id` 变更时（DB 搬家、全新安装、ts 漂移）：

```
[admin's astor detects peer_id change]
    ↓
[signed REKEY message: old_peer_id, new_peer_id, signature]
    ↓
[friend peer receives REKEY via POST /v1/peer/recv]
    ↓
[verify signature with admin's old public key]
    ↓
[decision by trust level]
  trust >= 70 → auto-accept: replace peer_id, KEEP trust score
  trust 30-70 → pending: notify admin for manual confirm
  trust < 30  → reject: ignore, no change
```

这避免了“新装 = 透明换人”的问题。rekey 让好友能验证
“这是同一个 admin，只是新装的”，从而保留信任关系。

---

## PPS — Peer Public Search（Phase 4+）

PPS 是需求驱动的搜索协议。peer 不推送 fact；它们签名请求去
查询其他 peer 的 **PUBLIC** tier。所有操作都是 **opt-in**
（默认关闭）且**限速**的。

### Wire format (PPS)

```http
GET /v1/peer/public_search?req=<urlsafe-b64 json> HTTP/1.1
```

其中 `req` 解码为：
```json
{
  "requestor_peer_id": "astor:<32-hex>",
  "requestor_pubkey":  "<base64 ed25519 verify key, 32 bytes>",
  "query":            "<1..1024 bytes>",
  "topic":            "<optional, 1..128 bytes>",
  "limit":            1..20,
  "timestamp":        "2026-09-28T19:00:00Z",
  "signature":        "<base64 ed25519 sig over canonical_payload, 64 bytes>"
}
```

签名覆盖 `requestor_peer_id \n query \n topic \n limit \n
timestamp`（用 `\n` 连接）。构造期校验会在任何网络往返之前
拒绝格式错误的请求。

响应：
```json
{
  "requestor_peer_id": "astor:<32-hex>",
  "results": [
    {
      "source_peer_id": "astor:<32-hex>",   // who said it
      "source_trust":   0..100,             // the requestor's recorded trust
      "fact_id":         <int>,              // friend's local fact_id
      "content":         "<=2048 bytes>",
      "kind":            "rule|fact|...",
      "tags":            ["..."],
      "created_at":      "ISO 8601",
      "relevance":       0.0..1.0
    },
    ...
  ],
  "truncated":  false,  // true if `limit` capped the response
  "error":     null
}
```

### PPS 服务端门控（按顺序）

1. **签名校验** — 用 `requestor_pubkey` 对 canonical payload 做
   ed25519 校验。失败：403 `bad_signature`，并写入审计日志。
2. **自搜索防护** — peer 不能搜自己；400 `self_search_not_allowed`。
3. **每 peer 速率限制**（Ship E）— 1000 req/24h 滑动窗口，
   在某些实现里**在**签名校验**之前**执行（省 CPU），也可以放在
   之后（对请求方更准确）。失败：429，带 `Retry-After` header
   以及 JSON 的 `count_in_window` + `retry_after_seconds`。
4. **接收链**：
   - `unknown_peer` (403) — 对方没把我们加成好友
   - `peer_blacklisted` (403) — 我们在对方黑名单里
   - `trust_below_threshold` (403) — 对方对我们的信任 < 50
   - `search_not_allowed` (403) — 对方没有 opt-in

### PPS 攻击模型（全部是预防式，而非事后检测式）

| 攻击 | 缓解 |
|---|---|
| 垃圾推送 | 根本不存在 push 路径。peer 不能往我们这里写。 |
| 投毒（eclipse） | 我们只查询自己 `trust>=50` 的好友；结果带来源标记，我们知道谁说了什么。 |
| 重放（旧请求） | 时间戳窗口：`now-7d < ts < now+60s`。过去或未来的请求在构造期就被拒。 |
| DoS（慢 peer） | 每 peer `urllib` 超时 3s，总预算 10s。慢 peer 自动跳过。 |
| 敌意陌生 peer | 目标列表在构造期就过滤掉。HTTP 层永远看不到未知 peer_id。 |
| 自搜索混淆 | endpoint 拒绝 peer_id 等于自己的请求。 |
| 滥用 opt-in | opt-in 默认关闭。反方向：好友随时可以 `am peer allow-search` 我们。 |

### PPS 操作面

| 操作 | REST | CLI |
|---|---|---|
| 列出好友（带 trust + allow_search 标志） | `GET /v1/peer/list?kind=&min_trust=` | `am peer friend list` |
| 添加好友（trust、endpoint、pubkey、alias） | `POST /v1/peer/add` | `am peer friend add` |
| 更新 trust | `POST /v1/peer/<pid>/trust` | `am peer friend update-trust` |
| Opt in：允许我的好友搜索我的 public tier | `POST /v1/peer/<pid>/allow-search` | `am peer allow-search` |
| 撤销 opt-in | `POST /v1/peer/<pid>/allow-search {allow:false}` | `am peer unallow-search` |
| 拉黑 | `POST /v1/peer/<pid>/blacklist` | `am peer blacklist` |
| 从黑名单恢复 | `POST /v1/peer/<pid>/unblacklist` | `am peer friend add`（重新添加） |
| 彻底删除好友 | `DELETE /v1/peer/<pid>` | `am peer friend remove` |
| 搜索我好友的 public tier | `GET /v1/peer/search?q=&topic=&limit=` | `am peer search` |
| **Auto-recall**：本地为空 → 扇出 | `GET /v1/peer/recall?q=&tier=&user=` | （读路径） |
| Adopt：把某 peer 的 fact 复制进本地 DB | `POST /v1/peer/adopt {source_peer_id, facts:[{content,...}]}` | （写路径） |
| 每 peer 速率限制状态 | `GET /v1/peer/rate-limit?peer_id=...&all=true` | `am peer rl status` |
| 重置某 peer 的限速桶 | `POST /v1/peer/rate-limit/reset {peer_id}` | `am peer rl reset` |
| 从审计日志重建桶 | `POST /v1/peer/rate-limit/rebuild` | `am peer rl rebuild` |

### 每 peer 速率限制（Ship E）— 设计

```text
Default cap: 1000 requests per 24 hours per peer
Override:    ASTOR_PEER_RATE_LIMIT_PER_24H env var (int)
Storage:     in-memory dict keyed by peer_id, sliding window
             of [timestamp, ...] (lazy-evicted on insert).
Persistence: server-start hook calls `rebuild_from_audit()` which
             reads last-24h of audit rows (action='peer_search',
             actor starting 'peer:') and rebuilds the in-memory
             buckets. After restart, the cap resumes smoothly.
```

为什么按 peer 而不是按 actor？R12593：PPS 是服务器对服务器的同步。
单 agent 客户端（Claude Code、Codex、自定义脚本）和 peer 扇出是
非常不同的流量模式。对扇出施加按 actor 的限速，正好会掐死这个
系统被设计出来要支持的那个用例。PPS 路径有自己的预算，与
`/v1/read` 分开（后者针对单 agent 场景有自己的按 actor 限速）。

### 手动 adopt（PPS 路径）

`POST /v1/peer/adopt` 让 operator **显式地**把某个 peer 响应里的
fact 复制进本地 DB。每条被 adopt 的 fact 带以下 metadata：

```json
{
  "adopted_via": "peer:search",
  "adopted_at": "2026-09-28T19:30:00Z",
  "source_peer_id": "astor:<32-hex>",
  "original_fact_id": 42,
  "source_kind": "fact"
}
```

每次成功 adopt 都会让来源 peer 的信任 +1（operator 信号：
“这个 peer 给了我有用的东西”）。这个加成**仅限显式 operator 操作**
—— 没有任何自动路径会触发它。这是为了防御敌意好友返回大量
无关 fact 来骗取系统抬高其信任度。

### Auto-recall (`/v1/peer/recall`)

该 endpoint 先跑本地 recall；如果为空，就向所有合格好友
（trust>=50、endpoint 已设置、allow_search=True）扇出，
并返回带溯源的合并结果。按 R12593-b：agent 默认的 `/v1/read`
**不会**自动触发 peer。auto-recall 路径是**显式的**：
调用方通过打 `/v1/peer/recall` 而非 `/v1/read` 来 opt in。

响应结构：
```json
{
  "mode": "local_only" | "peer_fanout",
  "local_count": 0..20,
  "peer_count": 0..20,
  "results": [<result>],   // primary list, local first if any
  "peer_results": [...],   // alias for clarity in peer_fanout mode
  "per_peer": [{peer_id, alias, error, count, truncated}, ...],
  "local_error": null      // honest fallback if local recall hit an exception
}
```

### 本地未命中时自动 peer 搜索 (v1.17.2)

`/v1/read` 过去只有在调用方传 `peer_fanout: true` 时才会触达
peer 网络。这个开关把它变成了节点级决策。

**存在哪：** 磁盘上的 `identity/peer_fanout.json`，所以重启不会
悄悄改变它。`GET /v1/peer/fanout` 读它，
`POST /v1/peer/fanout {"enabled": true|false}` 写它。dashboard
把它暴露为 **Auto peer search**，就在 open-search 开关旁边。

**默认：** 开。配了 peer 的节点就该用起来。

**代价 —— 数字来自代码，不是估算：**

| 情况 | 代价 |
|---|---|
| 本地 recall 找到了东西 | **0** —— 不联系任何 peer，没有额外延迟 |
| 本地 recall 什么都没找到 | 最多 **10s** 总预算（`TOTAL_TIMEOUT_SECONDS`），每 peer **3s**（`PEER_TIMEOUT_SECONDS`） |

所以“开”不等于“每次读都慢”。它意味着“一次什么都没找到的读，
可能多花最多 10 秒才返回空”。没有合格 peer 的节点
（没有 trust>=50 且带 endpoint 的行）无论如何都不付代价 ——
扇出在目标列表为空时直接短路。

**覆盖顺序**（优先级从高到低）：

1. `ASTOR_PEER_FANOUT_DEFAULT` 环境变量（`1`/`0`）— operator 覆盖，
   优先于已存储的决策
2. `POST /v1/peer/fanout` — dashboard 开关
3. 默认 —— 开

单次请求仍可用 `{"peer_fanout": false}` 退出，
或用 `{"peer_fanout": true}` 强制开启，无视节点设置。

**扇出依然只在本地未命中时才触发。** 本地命中永远不会联系 peer，
所以这个开关无法拖慢常见路径。

---

## 信任模型

| 信任区间 | 对 PPS 路径的影响 | 对入站 fact 的影响 |
|---|---|---|
| 0 | 黑名单（无 PPS，不接受 fact） | — |
| 1-29 | 入站 fact 被隔离（不自动接受） | — |
| 30-49 | 可以（经许可）被查询 PPS，但其结果带 `source_trust < 50` | 入站 fact 被隔离 |
| 50-69 | 该好友“足够可信”，可参与 PPS auto-recall | 入站 fact 被接受 |
| 70-100 | 该好友“完全可信” — rekey 自动接受 | 入站 fact 被接受 |
| 新 peer | trust=30 默认 | 先隔离，直到被证明 |

`/v1/peer/public_search` 服务端门控要求**我们对他的信任 >= 50**。
这是“可信到足以被搜索”的显式下限。更低一级的
`allow_search=True` 标志是接收方侧的 opt-in，与此分开。

### 信任自动更新（Ship F）

| 触发 | 效果 |
|---|---|
| `/v1/peer/adopt` 且 `count >= 1` | 来源 peer 信任 `+1`（clamp 0..100） |
| 同一 peer 连续 5+ 次 4xx/5xx | 信任 `-3`（由调用方驱动，手动） |
| 30+ 天无联系 | 下次衰减扫描时信任 `-5`，下限 clamp 到默认 30 |

衰减**只能由 admin 发起**（无自动 cron），以保持信任面的可审计性：
```bash
am peer trust decay                    # 扫描超过 DECAY_DAYS 未更新的 peer，信任 -5
am peer trust show <peer_id>           # 信任值 + 错误计数 + 距上次更新天数 + 是否可衰减
am peer trust bump <peer_id> <delta>   # 带符号增量，clamp 0..100
am peer trust set <peer_id> <score>    # 直接设置信任值
```

> **v1.17.116 破坏性变更。** `am peer trust <peer_id> <score>` 已移除，位置参数形式改为
> `am peer trust set <peer_id> <score>`。`bump` / `decay` / `show` 的处理函数从 v1.15.23
> 起就存在，但从未注册到 argparse parser，所以衰减扫描从未真正跑过——v1.17.116 起它们是
> 真实可用的子命令。

---

## Dashboard 面板（Ship C）

面向 operator 的 dashboard（`/`，由
`/astor_memory/dashboard/index.html` 提供）包含一张
**Peer Friends** 卡片，含：
- 按 kind 分组的好友列表（friends / blacklisted / other）
- 行内 trust 编辑（输入框，失焦即保存，成功闪烁提示）
- 一键 `allow_search` 开关（ON / off 带颜色）
- Block / Unblock / Delete 操作按钮
- 顶部添加行（peer_id、alias、trust 输入）

与 dashboard 其余部分一起每 60s 自动轮询。该面板完全由 REST
endpoint 驱动 —— 没有独立的 dashboard API。

### 面板能做什么 (v1.17.1)

四个控件，全部由本已存在的 endpoint 支撑：

| 控件 | Endpoint | 作用 |
|---|---|---|
| 开放给公网搜索 | `GET`/`POST /v1/peer/open-search` | 切换是否允许任何签名校验通过的 peer 查询本节点的 public tier。`{"allow": false}` 对所有人关闭。 |
| 通过 URL 添加 | `GET /v1/peer/lookup?url=...` | 从 URL 读取某节点的公开身份文档并添加它，这样好友码不必手抄。lookup 跑在 operator 的机器上 —— 浏览器从不联系远端源站，所以没有凭据离开本机。 |
| 搜索 peer | `GET /v1/peer/search?q=...` | 把查询广播给每个合格 peer，展示返回内容，带相关度以及每条结果来自哪个 peer。 |
| 复制 peer id / 好友码 | `GET /v1/peer/identity` | 节点自身的身份，可复制，发布了好友码时一并给出。 |

### 两条 peer 路径，两套权限模型

这部分最让人意外，值得直说：

- **`/v1/peer/search`** 走**好友**路径广播。对端必须把请求方
  列为好友且设置了 `allow_search`，同时请求方本地需要有
  trust >= 50 和 endpoint 记录。好友路径故意是双向的：
  被某人列入名单，比一个签名是更强的信号。
- **`am peer read`** 走 **open-search** 路径查询单个 peer，
  对端只需打开 open search 开关。任何签名校验通过的 peer 都欢迎。

两者都签名，两者都只读 public tier，两者都不往对端写。
区别在于谁必须 opt in：好友路径要求对端按名字认识你，
open-search 路径只要求一个开关。

不响应的 peer 会在面板里被报告出来，而不是被静默丢弃 ——
一个在名单上但连不上的 peer，和一个无话可说的 peer，
是两种不同的问题。

### 面板在 passcode 后面

dashboard 可以从公网访问，所以它自带 passcode 门禁。
页面及其静态资源对任何人加载（页面*就是*那个输入框）；
但每个数据 endpoint 和每次写入都需要 passcode。
完整矩阵见 `docs/dashboard.md`。

---

## 运维配方

### 配方 1：引导一个 2-peer 好友关系

```bash
# Peer A (admin) - host1:7803
am peer status  # get peer_id_A + public_key_A

# Peer B (alice) - host2:7803
am peer status  # get peer_id_B + public_key_B

# On A:
am peer friend add <peer_id_B> \
  --trust 80 \
  --endpoint https://host2:7803 \
  --pubkey <public_key_B>

# On B:
am peer friend add <peer_id_A> \
  --trust 80 \
  --endpoint https://host1:7803 \
  --pubkey <public_key_A>

# B opts in to A's searches (one-way):
am peer allow-search <peer_id_A>

# A searches B's public tier (CLI):
am peer search "R132 forbids fabrication"

# A searches via dashboard: open /, scroll to Peer Friends card.
```

### 配方 2：把 PPS 集成进自定义 agent

```python
import urllib.request, json, base64
from astor_memory import astor_identity, sign

# 1. Build a signed request
req = build_search_request(
    query="R132 fabrication",
    requestor_peer_id=astor_identity.peer_id,
    requestor_pubkey=astor_identity.public_key,
    requestor_private_key=astor_identity.private_key,
    limit=5,
)
req_b64 = base64.urlsafe_b64encode(json.dumps({
    "requestor_peer_id": req.requestor_peer_id,
    "requestor_pubkey":  req.requestor_pubkey,
    "query":             req.query,
    "topic":             "",
    "limit":             req.limit,
    "timestamp":         req.timestamp,
    "signature":         req.signature,
}, separators=(",", ":")).encode())

# 2. GET /v1/peer/public_search
url = f"https://host2:7803/v1/peer/public_search?req={urllib.parse.quote(req_b64)}"
with urllib.request.urlopen(url, timeout=10) as r:
    response = json.loads(r.read())

# 3. Adopt what you want
for r in response.get("results", []):
    if "fabrication" in r["content"]:
        urllib.request.urlopen(urllib.request.Request(
            "https://host1:7803/v1/peer/adopt",
            data=json.dumps({
                "source_peer_id": req.requestor_peer_id,  # NOTE: source = the responding peer
                "tier": "source",
                "facts": [{"content": r["content"], "kind": r["kind"]}]
            }).encode(),
            headers={"Content-Type": "application/json"},
        ), timeout=10)
```

### 配方 3：监控 PPS 速率限制

```bash
am peer rl status  # all peers with non-empty buckets
am peer rl status astor:<32-hex>  # one peer
am peer rl reset astor:<32-hex>  # admin escape: clear their bucket
am peer rl rebuild  # re-derive from last-24h audit (post-restart recovery)
```

REST 等价：
```bash
curl 'http://127.0.0.1:7803/v1/peer/rate-limit?all=true'
curl -X POST 'http://127.0.0.1:7803/v1/peer/rate-limit/reset' \
  -H 'Content-Type: application/json' \
  -d '{"peer_id": "astor:..."}'
```

### 配方 4：信任衰减扫描（cron / 定时）

```bash
# Add to weekly cron: 0 4 * * 0 <SCRIPTS_DIR>/peer_decay.sh
# peer_decay.sh:
#   #!/bin/bash
#   export ASTOR_DIR=<ASTOR_RUNTIME_DIR>
#   <python> -m astor_memory.cli.main peer trust decay
# Result: prints 'decayed N peer(s)'. Stale friends (>30d, trust>30) get -5.
```

---

## 共享 tier 允许承载什么 (v1.17.5)

一条 `public` tier 的 fact 可以被联邦里的每个 peer 读到。这正是
这个 tier 的意义 —— 一个节点搞清楚了怎么抓某个页面，
下一个节点直接继承这个方法，而不是又花掉一天。

这也是这个 tier 需要边界的原因。方法会传播。机器不会。
读 public tier 的 peer 应当学到这件事是怎么做成的，
而不是学到那个学成这件事的机器的工作目录、用户资料、
主机名和局域网地址。

public 写入在入口处被 scrub，`am scrub-public` 会重写已经存在的
fact。这些规则是结构性的，所以它们能泛化到下一个 operator，
而不是把这一位的路径硬编码进去：

```
C:\Users\someone\AppData   ->  <home>\AppData
D:\work\project\file.py     ->  <root>\project\file.py
/home/someone/x               ->  <home>/x
\\HOST\share                ->  \\<host>\share
<private-ip>                  ->  <private-host>
丙子/丙申/壬辰/乙巳          ->  <birth-pillars>
birthday 1996-08-23          ->  <birth-date>
```

回环地址保留 —— 127.0.0.1 是约定，不是位置。

路径会点名它的主人，所以名字也要去掉。名字是在改写路径**之前**
从文本里学出来的，因为改完之后就没什么可学的了：
“someone 跑了那个脚本”和“X:/Users/someone/run.py”指向同一个人，
而一段话里有一条路径就足以把它们连起来。

八字不是路径，但同样是隐私：四柱不含数字、不含 @、不含卡号，
所以 PII 扫描器认不出它们。一条方法类 fact 可能引用一个八字当
例子，而要去掉的正是这个例子。这条规则要求至少两个不同的天干，
因为奇门把“六仪”写作甲子、甲辰、甲申、甲午 —— 全是甲 ——
那是古籍里的一串天干，不是某人的生辰。

scrub 位于 `promote_candidate`，每个写路径都要经过的那一个漏斗。
`private` 和 `source` tier 不受影响。本地路径在那两个 tier 里
是有用的，而那两个 tier 都不离开节点。

### 挖掘：private tier 供养共享 tier

scrub 是边界；挖掘是跨越边界的那一步。`am mine-public`
读取 private tier，保留那些是方法而非历史的 fact ——
一条教训、一个成功模式、一个失败模式、一种方法 ——
并丢掉那些关于某个人的：第一人称、情绪、地理位置、
任何被可见性分类器判为私人的东西。活下来的会被 scrub、
蒸馏并写入 public tier，打上 `distilled_by=am.mine-public`
标签，让来源保持可见。

```bash
am mine-public                 # dry run: what would move
am mine-public --apply         # move it
am mine-public --apply --limit 20
```

`scripts/mine_public_weekly.py` 每周跑一次挖掘。它故意是个脚本
而不是一个 prompt：挖掘是确定性的，而一个每周唤醒模型去跑一条
查询的定时任务既花钱又仍可能出错。它解析 runtime 的方式与 astor
在别处完全一致 —— 先 `ASTOR_DIR`，再 `install.json`，再是紧挨
源码的默认位置 —— 并且拒绝在相对路径上运行，因为定时任务的
工作目录不是 operator 会亲手敲的那个。

---

## 反垃圾与滥用（已在实践中验证）

PPS 路径专门为抵抗以下攻击类别而设计（每一条都是**预防式**
控制，而非检测式）：

| 攻击 | 控制 |
|---|---|
| 垃圾推送 | 不存在 push 路由 |
| 投毒（eclipse） | 信任门控；结果带来源标记 |
| 重放 | 7 天时间戳窗口 |
| DoS（慢 peer） | 每 peer urllib 超时（3s） |
| 敌意陌生 peer | 接收方侧 trust+allow 门控 |
| 自搜索混淆 | 400 self_search_not_allowed |
| 信任膨胀 | 自动加成仅限 operator 操作（adopt）；不在 read/search 上触发 |
| 信任贬损（敌意搜索返回） | 自动加成是每次 adopt +1，不是每次查询；敌意查询不会降低信任 |
| adopt 洪水 | trust 0-100 clamp；每 peer 1000 req/24h 上限 |

---

## 兼容性

- 所有 PPS endpoint 都要求请求方与响应方两侧都是
  `astor-memory` v1.15.18 或更高。
- 向后兼容：`/v1/peer/public_search` 是唯一要求签名的 PPS
  endpoint；其余（list、add 等）都用 server 的 admin 身份运行。
- 向前兼容：当新的 PPS 层发布时，wire format 版本在
  `astor_memory/__version__` 中跟踪，并反映在 `CHANGELOG.md`
  的 head 里。

---

## PPS 新增或修改的文件

```
astor_memory/_internal/
├── peer_identity.py       # Phase 1
├── peer_relationships.py  # Phase 2 + Phase 4 (topic_index) + Ship F (trust helpers)
├── peer_search.py         # PPS wire format
└── peer_rate_limit.py     # Ship E: per-peer rate limit
astor_memory/server.py     # PPS endpoints + audit logger
astor_memory/cli/main.py   # `am peer` subcommand
astor_memory/dashboard/    # Phase 4 dashboard panel (Ship C)
tests/                     # 87+ tests across test_peer_*.py
```

---

## 相关

- `docs/api.md` — 完整 REST 面参考
- `docs/architecture.md` — 全系统架构
- `docs/fact-lifecycle.md` — fact 衰减 + tombstone 如何工作
- `CHANGELOG.md` — 版本历史；v1.15.18 到 v1.15.23 都是 PPS ship
- GitHub: github.com/aoiete/Astor-Memory
