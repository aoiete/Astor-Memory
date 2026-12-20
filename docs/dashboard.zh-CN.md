# Astor Dashboard — 通用模板

## 这是什么

v1.14.13–v1.14.18 发布的 dashboard 是一个**适用于任何 Astor-Memory
安装的通用 Web UI**。它不是托管服务 —— 代码里没有烘焙任何
特定 operator 的数据。

dashboard 读取：

- `?astor_dir=<path>`（可选）— 默认为宿主机上
  `get_default_astor_dir()` 返回的值
- `?user=<user_id>`（可选）— 默认为 `admin`

每个 endpoint（`/v1/dashboard`、`/v1/health/diagnose`、`/v1/health`）都是
针对用户指定 ASTOR_DIR 的只读聚合器。这些 endpoint 之上没有任何
鉴权 —— 只把它们暴露给可信调用方是 operator 自己的责任
（私有网络、Cloudflare Access、反向代理鉴权等）。

## 如何在你自己的安装上使用

```bash
# 1. Install astor-memory (any 1.14.13+)
git clone https://github.com/aoiete/Astor-Memory
cd Astor-Memory
pip install -e .

# 2. Start your server (any port; 7803 is just the default)
python -m astor_memory.server --host 127.0.0.1 --port 7803

# 3. Open the dashboard
open http://127.0.0.1:7803/dashboard/

# 4. Or pass an explicit astor_dir + user via query:
open "http://127.0.0.1:7803/dashboard/?astor_dir=/path/to/your/runtime&user=yourname"
```

## dashboard 展示什么

六个维度，全部只读：

- **Hero** — 用户总数 / 活跃 fact 数 / 已 tombstone 数 / 高重要度数 /
  最近事件增量 / 趋势状态
- **Eval 趋势** — 来自 `eval_history.jsonl` 的最近 30 天
  `hit_rate / mrr / p95 latency`，以及每个 variant 的最新值
- **Per-user** — 按活跃 fact 数排名的前 16 个用户
- **Growth 30d** — 每日 promoted 数量
- **Keywords + Recent facts** — 前 20 个关键词（来自
  `canonical.keywords`）+ 最近 5 条 promoted fact（显示内容 —— 见下文
  “隐私”）
- **Importance histogram + Health** — 4 桶重要度分布 +
  embedding 失败数 / 审计告警数（可点击 → 弹出详情 modal）

另外还有一个实时 **Recall debugger** —— POST `/v1/read`，带
`{query, tier, user, top_k}`，就能在页面内看到 top-5 fact。

## 隐私

本模板自身不收集也不传输任何数据。当你自己托管它时：

- dashboard **运行在你浏览器里**，通信对象是**你自己的** server。
- 不会向任何第三方发送数据（Chart.js 从 jsdelivr CDN 加载 ——
  如果需要离线，把 `<script src=...>` 改成 vendored 副本）。
- 默认响应体包含**汇总计数**和**最近 fact 的内容**。如果你不希望
  fact 内容被暴露，修改
  `astor_memory/dashboard_data.py:_top_keywords_and_recent()` 让它返回
  `recent_facts = []`（或用反向代理限制）。
- `?astor_dir=` 覆盖参数意味着任何知道 URL 的人都能把 dashboard
  指向你的 server 可读的任意 ASTOR_DIR。**在没有 Cloudflare Access、
  HTTP Basic Auth 或等价手段之前，不要把它暴露到公网。**

## 定制

dashboard 位于 `astor_memory/dashboard/`：

- `index.html` — 5 段布局（hero + 4 行卡片）
- `style.css` — 通过 CSS 变量实现的暖橙主题（`--bg`、`--accent`、
  `--border` 等）。在你自己的 CSS 里加一条 `:root` 规则即可覆盖。
- `app.js` — 原生 fetch + Chart.js。每 60s 轮询一次 `/v1/dashboard`。

要改主题，替换 `style.css` 顶部的 `:root` 块：

```css
:root {
  --bg: #your-bg;
  --accent: #your-accent;
  --border: #your-border;
  ...
}
```

要改布局，编辑 `index.html` —— 每张卡片就是一个 `<div class="card">`。

## 访问控制

如果你在 dashboard 前面挂一条 tunnel，它就能从公网访问。它自带
passcode 门禁，这样“如果你把它暴露出去”永远不会变成“任何人都能读
你的 private tier”。

### 门禁保护了什么

| 面 | 本地 | 无 passcode 的公网访问 |
|---|---|---|
| 页面本身（`/dashboard/`） | 正常返回 | 正常返回 —— 它就是那个输入框 |
| `/v1/dashboard`（聚合数据） | 正常返回 | **401** |
| `/v1/peer/list`、`/v1/peer/audit`、`/v1/peer/quarantine/list` | 正常返回 | **401** |
| `/v1/write`、`/v1/forget`、`/v1/peer/add` | 正常返回 | **401** |
| `/v1/peer/identity`、`/v1/peer/public_search`、`/v1/peer/health`、`/v1/peer/open-search` | 正常返回 | 正常返回 —— 协议面，仅 public tier |
| `/v1/health` 与静态资源 | 正常返回 | 正常返回 —— 非数据 |

页面故意对所有人开放：页面*就是* passcode 输入框。给它加门禁只会让
你把自己锁在自己的 dashboard 外面，而且没法输入密码。

### 本地请求受信

运行在本机上的任何东西 —— CLI、Hermes adapter、cron 任务、
本地 dashboard JS —— 访问 `127.0.0.1` 时不会被要求 passcode。
这些进程本来就已经有 `ASTOR_DIR` 的文件系统访问权，而 passcode 文件
就存在那里，所以给它们加门禁只会增加摩擦、不增加安全性。

检查时会同时看 **Host header** 和远端地址。这一点在这里很关键：
Cloudflare tunnel 跑在同一台机器上并转发到 `127.0.0.1`，所以来自
公网的请求看起来像是本地的。只按地址判断的话，公网 dashboard
会和门禁出现之前一样完全敞开。

### 使用方式

```bash
# show the current passcode
am dashboard passcode

# set a new one (revokes every existing session)
am dashboard passcode --set 'a-long-passcode'

# a one-shot authenticated call
curl -H 'X-Astor-Passcode: <passcode>' https://<your-host>/v1/dashboard
```

在浏览器里，打开 dashboard 并输入 passcode。浏览器会把得到的
session token 存在 `sessionStorage`，所以刷新不会再次询问，
但关掉标签页会。session 12 小时后过期。

passcode 在首次使用时自动生成，存放在
`$ASTOR_DIR/identity/dashboard_passcode`。它从不被写进仓库，
也从不出现在响应体里。

如果你不把 astor 暴露到互联网，你永远不需要 passcode ——
这个门禁根本不会触发。


## License

与 Astor-Memory 相同（见 `LICENSE`）。

## 起源

2026-09-10 在一个 ship 周期内完成。完整 ship 历史见
`docs/releases/v1.14.13-dashboard.md`。
