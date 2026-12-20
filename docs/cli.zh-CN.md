# CLI 参考 (中文)

> `am` 命令行工具参考。这是 [`cli.md`](./cli.md) 的中文版：覆盖全部 `am` 子命令，用法代码块保持英文原文（命令名、参数名、路径不翻译）。

每个 `am` 子命令由 CLI 自己的 argument parser 生成，`python tools/gen_cli_doc.py` 可重新生成英文版 — 存在的命令一定有文档，删掉的命令自动消失。

---

## 命令索引

| 命令 | 用途 |
| --- | --- |
| `am dashboard` | Dashboard 访问控制 |
| `am version` | 显示版本 |
| `am export` | 把记忆导出为 Markdown 文件（MEMORY.md + 每条 memory 一条 bullet） |
| `am bundle` | 把记忆状态打包成一个文件，并可还原 |
| `am init` | 初始化 astor-memory |
| `am seed` | 填充演示数据（首次运行 / 截图 / HN） |
| `am write` | 写入一条 fact |
| `am procedure` | 写入 Procedure Memory fact（trigger/diagnose/act/verify） |
| `am skill-distill` | 把一条 procedure memory 渲染成 agent skill 文档 |
| `am skill-stale-check` | 报告源 fact 已变化或已失效的 skill 文档 |
| `am noise-scan` | 报告池中的机器噪音行（只读） |
| `am recall` | 召回 facts |
| `am doctor` | 健康检查 |
| `am scrub-public` | 替换共享层 facts 里的机器本地标识符 |
| `am mine-public` | 把可复用的 private 层 facts 晋升到共享层 |
| `am config` | 查看 / 修改配置 |
| `am preflight` | 检查本机能否运行 astor（装完先跑这个） |
| `am install` | 把 Astor-Memory 安装进另一个 agent |
| `am reembed` | 为所有 canonical facts 计算 + 持久化 embedding |
| `am learn` | 写入 fact + 自动识别成功模式 + 复现成功自动晋升 |
| `am fail` | 写入 fact + 自动识别失败模式（kind=failure_pattern, tier=public） |
| `am postmortem` | 写入 LESSON fact（kind=postmortem/lesson, tier=public, importance=0.99） |
| `am mental-model` | Hindsight 式固定问题答卷（kind=mental_model） |
| `am knowledge-page` | Hindsight 式知识页（kind=knowledge_page） |
| `am cascade` | 重放级联写入队列（embed 失败的） |
| `am mcp` | MCP 服务器（Model Context Protocol） |
| `am reflection` | 情景反思（合并 + tombstone） |
| `am auto-link` | Zettelkasten 自动链接（audit-safe） |
| `am decay-sweep` | [v1.14.73] 按过期策略自动软删除 facts |
| `am consolidate` | 休眠期记忆维护（ADR-0007）：dedup / upgrade / classify / promote |
| `am bot` | 多用户 bot 管理（仅 admin） |
| `am admin` | admin 系统操作 |
| `am lock-rule` | 管理驱动 `/v1/classify` 的 LOCK 规则 |
| `am recall-history` | 列出最近的召回查询（来自 `recall_log.jsonl`） |
| `am recall-trail` | 追踪是哪些召回查询把某条 fact 带回来的 |
| `am consult` | 主动咨询：按 query 命中 success_pattern / failure_pattern / lesson |
| `am recall-auto` | 把错误 / 工具输出字符串自动分类到正确的召回区 |
| `am relay` | 中继服务（postman，不是 reader） |
| `am pending` | 列出已写入但从未晋升的候选 |
| `am retired` | 列出因"不管用"而被退役的 facts |
| `am reactivate` | 把一条退役 fact 恢复为当前事实 |
| `am confirm` | 晋升一条 pending 候选 |
| `am agent` | 各接入 agent 想用哪个 LLM provider |
| `am reject` | 丢弃一条 pending 候选 |
| `am peer` | 节点身份 + 关系（Phase 1：仅 status） |
| `am platform` | 管理 bot-binding.db（platforms + bindings + users） |

下面先给按主题组织的速查，再给逐条命令的完整 usage。

---

## 初始化与数据

### `am init` / `am seed`

```bash
am init          # 初始化数据目录与 9-db 布局
am seed          # 填充演示数据（首次运行 / 截图 / HN）
```

### `am export`

导出为 Markdown（MEMORY.md + 每个 memory 一条 bullet），可选 `--git` 在输出目录建 git 仓库并提交，`--dry-run` 只报告不写入。

```
usage: am export [-h] [--out OUT] [--tiers TIERS] [--astor-dir ASTOR_DIR]
                 [--git] [--dry-run]

options:
  -h, --help            show this help message and exit
  --out OUT             Output directory (default: ~/astor-export)
  --tiers TIERS         Comma-separated tiers to include (default: all)
  --astor-dir ASTOR_DIR
                        Astor runtime dir (default: $ASTOR_DIR)
  --git                 Init or reuse a git repo in the output and commit
  --dry-run             Report what would be written without writing it
```

### `am bundle`

三个子命令：`export`（打包成 tar.gz）、`import`（恢复 bundle）、`inspect`（查看 manifest）。备份 / 迁移首选；日常导出用 `am export`。

---

## 写入

### `am write`

```
usage: am write [-h] [--user USER] [--mode MODE] [--tier TIER] [--allow-pii]
                text

positional arguments:
  text         Fact text

options:
  -h, --help   show this help message and exit
  --user USER  User ID
  --mode MODE  Extract mode: auto|none|regex|llm
  --tier TIER  Tier: public|source|private_<user>
  --allow-pii  Write to the public tier even if it contains PII
```

`--tier` 控制三层隔离目标；即使文本疑似含 PII，也要显式 `--allow-pii` 才会写进 public 层。

### `am learn` / `am fail` / `am postmortem`

三个语义化写入入口：

- `am learn` — 成功经验。相似 success facts 达到阈值（默认 3）自动晋升到 public；`--no-promote` 只写不晋升。
- `am fail` — 失败方法，写为 `failure_pattern`（默认 tier=public）。
- `am postmortem` — LESSON fact，必须包含 error + root cause + fix（v1.16+ 默认 tier=public）。

### `am procedure` / `am mental-model` / `am knowledge-page`

- `am procedure` — 四段式过程记忆（`--trigger/--analysis/--action/--verify`，或 `--text` / `--from-file` 自由文本自动拆分）。
- `am mental-model {list,rebuild}` — Hindsight 式固定问题答卷。
- `am knowledge-page {upsert,list,get}` — Hindsight 式知识页。

---

## 读取

### `am recall`

```
usage: am recall [-h] [--user USER] [--top-k TOP_K] [--kinds KINDS]
                 [--zone {all-zones,failure,lesson,none,success}]
                 [--jev-relevance {off,on}]
                 query

positional arguments:
  query                 Query text

options:
  -h, --help            show this help message and exit
  --user USER           User ID
  --top-k TOP_K         Number of results
  --kinds KINDS         Comma-separated kind filter (e.g.
                        user_preference,failure_pattern)
  --zone {all-zones,failure,lesson,none,success}
                        Named outcome zone (default: success). failure |
                        success | lesson | all-zones | none (raw)
  --jev-relevance {off,on}
                        Rerank top hits via jev (off | on; default off)
```

### `am consult` / `am recall-auto`

- `am consult` — 卡住时按 kind（success_pattern / failure_pattern / lesson）各取 top-k 命中。
- `am recall-auto` — 把错误信息或工具输出（`-` 读 stdin）自动分类到正确的召回区，无需人工选 zone。

### `am recall-history` / `am recall-trail`

- `am recall-history` — 列出最近的召回查询（读 `recall_log.jsonl`），支持 `--hours/--contains/--tier` 过滤。
- `am recall-trail <fact_id>` — 反向追踪：哪些召回查询把这条 fact 带回来的。

---

## 健康检查与修复

### `am doctor`

进程内健康检查：schema、canonical 计数、embedding 覆盖率、bot-binding.db、Visual C++ runtime（过旧的 VC++ runtime 会让 onnxruntime 无法导入、服务器静默死亡，此项有自己的退出码 2）。

```
usage: am doctor [-h] [--memory] [--schema] [--migrate-user-meta] [--apply]

options:
  -h, --help           show this help message and exit
  --memory             Memory stats
  --schema             Schema check
  --migrate-user-meta  Report user_meta rows with unroutable default_tier /
                       subscription_plan
  --apply              With --migrate-user-meta, apply the repair
```

### `astor-doctor check` — 分层留存检查（v1.17.77）

`scripts/astor_doctor.py check` 是独立只读扫描（不 import astor_memory，无服务器也能跑）。v1.17.77 起它输出**每层留存（retention）**：

```
   retention: 5430 alive facts, 181 without an embedding
   ⚠ 181 facts are unreachable by the semantic channel (run `am reembed`)
```

含义：一条活着的 fact 若没有 embedding，就是"已捕获、未留存" — 语义通道够不到它，只能靠精确关键词命中。把 capture 和 retention 分开测量，能直接暴露这类静默缺口。

两个配套修复：扫描目录现在包含 `users/<name>/memory/` 下的 per-user DB（此前漏掉了 private 层 — fact 最多、缺 embedding 也最多的那层）；任何一层有缺口即以非零码退出，方便 cron 监控。其余子命令：`repair-conn`（回填 NULL 必填列）、`repair-orphan`（删除无 event 的候选）、`stats`（每 DB 一行计数）。

### `am reembed` — 修复缺失的 embedding（v1.17.76）

为还没有 embedding 的 canonical facts 重新计算并写入向量。遍历每个 (tier, user) 组合：public、source，以及 `list_user_ids()` 里的每一个 private 用户。

关键行为：

1. **以 owner 身份打开 private 层。** 写入 private scope 需要 owner 身份（与写入路径自 v1.17.36 起的同一不变量）。CLI 用 `own_private_scope(user_id)` 包住写检查；没有它，严格隐私模型会拒绝每一个 private scope，整个层被跳过 — 而恰恰是这一层存放着几乎所有缺 embedding 的 facts，命令报告"修复了 0 条"。
2. **跳过必须说明原因。** 权限检查失败时打印：

   ```
   [astor] [private/<user>] skipped: actor='admin:admin' (role=admin) cannot write private_<user>; user write-grant required
   ```

   静默跳过会被读成"无事可做" — 一个修复命令就这样在什么都没修复的情况下报告成功。命令结束时若仍有 scope 打不开，输出里会点名它们。
3. **幂等。** 只补 `embeddings` 表里缺的 fact_id（`INSERT OR REPLACE`，`publishable=0`），模型取自 `astor_get_model_name_for_ram()`；nest 库为空时自动套用 schema。

```
usage: am reembed [-h] [--limit LIMIT] [--batch-size BATCH_SIZE]

options:
  -h, --help            show this help message and exit
  --limit LIMIT         Max facts to re-embed (default: all)
  --batch-size BATCH_SIZE
                        Batch size for model.embed()
```

> 相关：`am cascade replay` 重放 embed 失败的级联写入队列（`stats` 看队列计数，`purge` 清理旧行）。写入路径修复（v1.17.36）之前丢失的 embedding，重跑 `am reembed` 即可恢复。

### `/v1/health` 的三个存储探针（v1.17.78）

三个存储、三个探针：bus（facts 本体）、nest（向量）、lex（BM25 倒排索引）。`am doctor` 是进程内检查，`/v1/health` 是 REST 健康检查，两者都值得看：

```json
{
  "status": "ok",
  "dbs": {"bus": "ok", "nest": "ok", "lex": "missing"},
  "degraded": ["lex"]
}
```

`dbs.lex` 取值 `ok` / `missing` / `error`。lex 文件丢失或不可读时，sqlite 会新建一个空库顶替 → BM25 返回空 → 混合召回静默退化成纯向量，但服务器还在跑，所以 `status` 保持 `ok`，由 `degraded` 列出是哪个库不行。重启修不回索引，因此不该让 status 变红 — 那只会招来重启风暴。探针以只读方式打开索引，检查不会顺手把它创建出来。

### `am preflight` / `am install`

- `am preflight` — 装完立刻跑：检查本机依赖（含 VC++ runtime；`--fix` 可自动安装过旧的红istributable，需管理员权限）。
- `am install --ide {claude-code,cline,opencode,hermes,openclaw,cursor,continue,windsurf,aider}` — 安装进目标 agent，默认 dry-run，`--apply` 才写文件。

---

## Fact 生命周期

| 命令 | 用途 |
| --- | --- |
| `am pending` | 列出写入但从未晋升的候选（`--tier all\|public\|private`） |
| `am confirm <id> --force` | 晋升候选为 commons（`--llm` 让 LLM 抽象出方法再发布，规则仍会把关） |
| `am reject <id>` | 丢弃候选 |
| `am retired` / `am reactivate <id>` | 列出被退役的 fact / 恢复为当前事实（`--reason` 记录原因） |
| `am decay-sweep {run,stats,stagnation}` | 按过期策略自动软删除（默认 dry-run） |
| `am noise-scan` | 只读报告池中的机器噪音行，`--archive` 可软删除（`POST /v1/fact/<id>/restore` 可逆） |
| `am reflection run` | 情景反思（合并 + tombstone） |
| `am auto-link backfill` | 为既有 facts 回填 Zettelkasten 自动链接 |
| `am scrub-public` | 替换共享层 facts 里的机器本地标识符（默认 dry-run） |
| `am mine-public` | 把可复用的 private facts 晋升到共享层（默认 dry-run） |

---

## 多用户与管理

- `am bot` — 多用户模式开关、`add-user`（创建空的 9-db 布局）、`promote`/`demote`、`bind-platform`（platform chat_id → user_id）、`status`。
- `am admin {audit-log,demote,whoami}` — 审计日志读取、把 public fact 移入 `private_<user>`（仅 admin）、当前 admin 锁。
- `am platform` — 管理 `bot-binding.db`：`list/list-users/list-bindings`、`resolve`（chat_id → user_id）、`token-get/token-set`、`bind/unbind`、`set-plan`、`verify`（校验全部 6 个不变量）。
- `am agent` — 查看各接入 agent 想用哪个 LLM provider（`--list` 看表）。
- `am lock-rule {add,list,delete,test}` — 管理驱动 `/v1/classify` 的 LOCK 规则。
- `am skill-distill` / `am skill-stale-check` — 把 procedure memory 渲染成 agent skill 文档 / 报告源 fact 已变化的 skill 文档。

## 网络与服务

- `am mcp serve` — 以 stdio 运行 MCP 服务器（Model Context Protocol）。
- `am relay` — 中继服务（postman，不是 reader）：`serve/register/add/ban/list/poll/lookup`。
- `am peer` — 节点身份 + 关系：`status/init`（身份）、`connect/read/search`（读写对端 public 层，签名验证）、`trust/quarantine/blacklist`（信任管理）、`rekey-*`（密钥轮换）、`endpoint/endpoints`（Phase 3 HTTP 传输）、`fanout/rl`（本地 miss 时自动对端搜索 / 限流管理）。

---

## 逐条命令参考

以下每一节对应英文版 `cli.md` 中的一条命令，用法代码块保持英文原文，选项说明译为中文。

### `am dashboard`

Dashboard 访问控制：查看或设置 dashboard passcode。

```
usage: am dashboard [-h] {passcode} ...

positional arguments:
  {passcode}
    passcode  Show or set the dashboard passcode

options:
  -h, --help  show this help message and exit
```

- `passcode` — 查看或设置 dashboard 口令。
- `-h, --help` — 显示帮助信息并退出。

### `am version`

显示版本。

```
usage: am version [-h]

options:
  -h, --help  show this help message and exit
```

- `-h, --help` — 显示帮助信息并退出。

### `am export`

把记忆导出为 Markdown 文件（`MEMORY.md` + 每条 memory 一条 bullet）。

```
usage: am export [-h] [--out OUT] [--tiers TIERS] [--astor-dir ASTOR_DIR]
                 [--git] [--dry-run]

options:
  -h, --help            show this help message and exit
  --out OUT             Output directory (default: ~/astor-export)
  --tiers TIERS         Comma-separated tiers to include (default: all)
  --astor-dir ASTOR_DIR
                        Astor runtime dir (default: $ASTOR_DIR)
  --git                 Init or reuse a git repo in the output and commit
  --dry-run             Report what would be written without writing it
```

- `--out OUT` — 输出目录（默认 `~/astor-export`）。
- `--tiers TIERS` — 要包含的 tier，逗号分隔（默认全部）。
- `--astor-dir ASTOR_DIR` — Astor 运行时目录（默认 `$ASTOR_DIR`）。
- `--git` — 在输出目录初始化或复用 git 仓库并提交。
- `--dry-run` — 只报告将要写什么，不实际写入。

### `am bundle`

把记忆状态打包成一个文件，并可还原。三个子命令：

```
usage: am bundle [-h] {export,import,inspect} ...

positional arguments:
  {export,import,inspect}
    export              Pack the memory state into a tar.gz
    import              Restore a bundle
    inspect             Show a bundle manifest

options:
  -h, --help            show this help message and exit
```

- `export` — 把记忆状态打包成 tar.gz。
- `import` — 还原一个 bundle。
- `inspect` — 查看 bundle 的 manifest。

### `am init`

初始化 astor-memory。

```
usage: am init [-h]

options:
  -h, --help  show this help message and exit
```

### `am seed`

填充演示数据（首次运行 / 截图 / HN）。

```
usage: am seed [-h] [--user-id USER_ID] [--count COUNT] [--quiet]

options:
  -h, --help         show this help message and exit
  --user-id USER_ID  Owner user_id (default: admin)
  --count COUNT      Max demo facts (default: all bundles)
  --quiet            Suppress per-fact output
```

- `--user-id USER_ID` — 归属的 user_id（默认 `admin`）。
- `--count COUNT` — 最多写入多少条演示 fact（默认全部 bundle）。
- `--quiet` — 不逐条打印输出。

### `am write`

写入一条 fact。

```
usage: am write [-h] [--user USER] [--mode MODE] [--tier TIER] [--allow-pii]
                text

positional arguments:
  text         Fact text

options:
  -h, --help   show this help message and exit
  --user USER  User ID
  --mode MODE  Extract mode: auto|none|regex|llm
  --tier TIER  Tier: public|source|private_<user>
  --allow-pii  Write to the public tier even if it contains PII
```

- `text` — fact 文本。
- `--user USER` — 用户 ID。
- `--mode MODE` — 抽取模式：`auto|none|regex|llm`。
- `--tier TIER` — tier：`public|source|private_<user>`。
- `--allow-pii` — 即使内容含 PII 也写入 public 层。

### `am procedure`

写入一条 Procedure Memory fact（trigger / diagnose / act / verify）。

```
usage: am procedure [-h] [--trigger TRIGGER] [--analysis ANALYSIS]
                    [--action ACTION] [--verify VERIFY] [--text TEXT]
                    [--from-file FROM_FILE] [--tier {public,source,private}]
                    [--user USER] [--user-id USER_ID]
                    [--importance IMPORTANCE]

options:
  -h, --help            show this help message and exit
  --trigger TRIGGER     When this happens (the question shape)
  --analysis ANALYSIS   How to diagnose it
  --action ACTION       What to do
  --verify VERIFY       How to confirm it worked
  --text TEXT           Free-form write-up to split into the four parts
  --from-file FROM_FILE
                        Read the write-up from a file
  --tier {public,source,private}
                        Tier to write (default private)
  --user USER           Namespace / owner (default admin)
  --user-id USER_ID     Private-tier owner id (defaults to --user)
  --importance IMPORTANCE
```

- `--trigger TRIGGER` — 触发条件（问题长什么样）。
- `--analysis ANALYSIS` — 怎么诊断。
- `--action ACTION` — 该做什么。
- `--verify VERIFY` — 怎么确认生效了。
- `--text TEXT` — 自由文本，由命令拆成四段。
- `--from-file FROM_FILE` — 从文件读取这段自由文本。
- `--tier {public,source,private}` — 写入的 tier（默认 `private`）。
- `--user USER` — 命名空间 / owner（默认 `admin`）。
- `--user-id USER_ID` — private 层的 owner id（默认取 `--user`）。
- `--importance IMPORTANCE` — 重要度。

### `am skill-distill`

把一条 procedure memory 渲染成 agent skill 文档。

```
usage: am skill-distill [-h] --fact FACT --out-dir OUT_DIR [--name NAME]
                        [--category CATEGORY] [--description DESCRIPTION]
                        [--tier {public,source,private}] [--user-id USER_ID]
                        [--extra-frontmatter EXTRA_FRONTMATTER] [--sanitize]

options:
  -h, --help            show this help message and exit
  --fact FACT           Procedure fact id to render
  --out-dir OUT_DIR     Directory to write the document into
  --name NAME           Document name (default: derived from the fact id)
  --category CATEGORY   Optional subdirectory under --out-dir
  --description DESCRIPTION
                        One-line description
  --tier {public,source,private}
  --user-id USER_ID     Private-tier owner id
  --extra-frontmatter EXTRA_FRONTMATTER
                        JSON object merged into the frontmatter metadata
  --sanitize            Strip PII and replace names/dates/places
```

- `--fact FACT` —（必填）要渲染的 procedure fact id。
- `--out-dir OUT_DIR` —（必填）文档写入目录。
- `--name NAME` — 文档名（默认从 fact id 推导）。
- `--category CATEGORY` — `--out-dir` 下的可选子目录。
- `--description DESCRIPTION` — 一行描述。
- `--tier {public,source,private}` — tier。
- `--user-id USER_ID` — private 层的 owner id。
- `--extra-frontmatter EXTRA_FRONTMATTER` — 合并进 frontmatter metadata 的 JSON 对象。
- `--sanitize` — 去掉 PII，并替换姓名 / 日期 / 地点。

### `am skill-stale-check`

报告源 fact 已变化或已失效的 skill 文档。

```
usage: am skill-stale-check [-h] --skills-dir SKILLS_DIR
                            [--tier {public,source,private}]
                            [--user-id USER_ID]

options:
  -h, --help            show this help message and exit
  --skills-dir SKILLS_DIR
                        Directory to scan (recursively)
  --tier {public,source,private}
  --user-id USER_ID     Private-tier owner id
```

- `--skills-dir SKILLS_DIR` —（必填）要递归扫描的目录。
- `--tier {public,source,private}` — tier。
- `--user-id USER_ID` — private 层的 owner id。

### `am noise-scan`

报告池中的机器噪音行（只读）。

```
usage: am noise-scan [-h] [--tier {public,source,private,repo}]
                     [--user-id USER_ID] [--limit LIMIT] [--show] [--archive]

options:
  -h, --help            show this help message and exit
  --tier {public,source,private,repo}
  --user-id USER_ID     Private-tier owner id
  --limit LIMIT         Rows to list; 0 = all (default 50)
  --show                Print the row content
  --archive             Soft-tombstone the matched rows (reversible via POST
                        /v1/fact/<id>/restore)
```

- `--tier {public,source,private,repo}` — 要扫描的 tier。
- `--user-id USER_ID` — private 层的 owner id。
- `--limit LIMIT` — 列出多少行；`0` 表示全部（默认 50）。
- `--show` — 打印行内容。
- `--archive` — 把命中的行软删除（可通过 `POST /v1/fact/<id>/restore` 还原）。

### `am recall`

召回 facts。

```
usage: am recall [-h] [--user USER] [--top-k TOP_K] [--kinds KINDS]
                 [--zone {all-zones,failure,lesson,none,success}]
                 [--jev-relevance {off,on}]
                 query

positional arguments:
  query                 Query text

options:
  -h, --help            show this help message and exit
  --user USER           User ID
  --top-k TOP_K         Number of results
  --kinds KINDS         Comma-separated kind filter (e.g.
                        user_preference,failure_pattern)
  --zone {all-zones,failure,lesson,none,success}
                        Named outcome zone (default: success). failure |
                        success | lesson | all-zones | none (raw)
  --jev-relevance {off,on}
                        Rerank top hits via jev (off | on; default off)
```

- `query` — 查询文本。
- `--user USER` — 用户 ID。
- `--top-k TOP_K` — 返回结果数。
- `--kinds KINDS` — kind 过滤，逗号分隔（例如 `user_preference,failure_pattern`）。
- `--zone {all-zones,failure,lesson,none,success}` — 命名的结果区（默认 `success`）：`failure | success | lesson | all-zones | none`（原始）。
- `--jev-relevance {off,on}` — 用 jev 重排前几条命中（`off | on`，默认 `off`）。

### `am doctor`

健康检查。

```
usage: am doctor [-h] [--memory] [--schema] [--migrate-user-meta] [--apply]

options:
  -h, --help           show this help message and exit
  --memory             Memory stats
  --schema             Schema check
  --migrate-user-meta  Report user_meta rows with unroutable default_tier /
                       subscription_plan
  --apply              With --migrate-user-meta, apply the repair
```

- `--memory` — 记忆统计。
- `--schema` — schema 检查。
- `--migrate-user-meta` — 报告 `default_tier` / `subscription_plan` 无法路由的 user_meta 行。
- `--apply` — 配合 `--migrate-user-meta`，实际执行修复。

### `am scrub-public`

替换共享层 facts 里的机器本地标识符。

```
usage: am scrub-public [-h] [--apply]

options:
  -h, --help  show this help message and exit
  --apply     Actually rewrite (default: dry-run)
```

- `--apply` — 真正改写（默认 dry-run）。

### `am mine-public`

把可复用的 private 层 facts 晋升到共享层。

```
usage: am mine-public [-h] [--apply] [--limit LIMIT] [--min-length MIN_LENGTH]

options:
  -h, --help            show this help message and exit
  --apply               Actually promote (default: dry-run)
  --limit LIMIT         Stop after N promotions (0: no limit)
  --min-length MIN_LENGTH
                        Shortest fact worth sharing (default: 40)
```

- `--apply` — 真正晋升（默认 dry-run）。
- `--limit LIMIT` — 晋升 N 条后停止（`0` 表示不限）。
- `--min-length MIN_LENGTH` — 值得共享的最短 fact 长度（默认 40）。

### `am config`

查看 / 修改配置。

```
usage: am config [-h] [action] [key] [value]

positional arguments:
  action      show | get | set
  key         Config key (e.g. rate_limits.recall_per_hour)
  value       Value to set

options:
  -h, --help  show this help message and exit
```

- `action` — `show | get | set`。
- `key` — 配置键（例如 `rate_limits.recall_per_hour`）。
- `value` — 要设置的值。

### `am preflight`

检查本机能否运行 astor（装完先跑这个）。

```
usage: am preflight [-h] [--simulate-vcruntime X.Y] [--fix]

options:
  -h, --help            show this help message and exit
  --simulate-vcruntime X.Y
                        Pretend vcruntime140_1.dll reports this version.
                        Exercises the blocked path so the failure output can
                        be verified without downgrading anything. Windows
                        only.
  --fix                 Attempt to repair what can be repaired automatically.
                        Currently: download and install the Visual C++
                        redistributable when it is too old for onnxruntime.
                        Requires administrator rights; will prompt via UAC.
```

- `--simulate-vcruntime X.Y` — 假装 `vcruntime140_1.dll` 报告这个版本，用来走一遍被拦截的路径，以便在不降级任何东西的前提下验证失败输出。仅 Windows。
- `--fix` — 尝试自动修复能自动修复的部分。目前：onnxruntime 要求 Visual C++ redistributable 时若版本过旧则下载并安装。需要管理员权限，会通过 UAC 弹窗提示。

### `am install`

把 Astor-Memory 安装进另一个 agent。

```
usage: am install [-h] --ide
                  {claude-code,cline,opencode,hermes,openclaw,cursor,continue,windsurf,aider}
                  [--mode {auto,priority,coexist,replace,verify}]
                  [--agent-dir AGENT_DIR] [--apply]

options:
  -h, --help            show this help message and exit
  --ide {claude-code,cline,opencode,hermes,openclaw,cursor,continue,windsurf,aider}
                        Target agent
  --mode {auto,priority,coexist,replace,verify}
                        Install mode
  --agent-dir AGENT_DIR
                        Agent config dir (default: ~)
  --apply               Actually write files (default: dry-run)
```

- `--ide {...}` —（必填）目标 agent。
- `--mode {auto,priority,coexist,replace,verify}` — 安装模式。
- `--agent-dir AGENT_DIR` — agent 配置目录（默认 `~`）。
- `--apply` — 真正写文件（默认 dry-run）。

### `am reembed`

为所有 canonical facts 计算 + 持久化 embedding。

为还没有 embedding 的 canonical facts 重新计算向量。它会遍历每一个 (tier, user) 组合，包括 private 的那些 —— 写入 private scope 需要 owner 身份，写不进去的 scope 会在输出里被点名，而不是被静默跳过。

存储里没有 embedding 的 fact 属于"已捕获、未留存"：语义通道够不到它，只能靠精确关键词命中。`scripts/astor_doctor.py check` 会报告每层有多少这样的 fact。

```
usage: am reembed [-h] [--limit LIMIT] [--batch-size BATCH_SIZE]

options:
  -h, --help            show this help message and exit
  --limit LIMIT         Max facts to re-embed (default: all)
  --batch-size BATCH_SIZE
                        Batch size for model.embed()
```

- `--limit LIMIT` — 最多重算多少条 fact（默认全部）。
- `--batch-size BATCH_SIZE` — `model.embed()` 的批大小。

### `am learn`

写入 fact + 自动识别成功模式 + 复现成功自动晋升。

```
usage: am learn [-h] [--user USER] [--tier TIER] [--threshold THRESHOLD]
                [--no-promote] [--allow-pii]
                text

positional arguments:
  text                  Fact text (often a "this works / 搞定了" statement)

options:
  -h, --help            show this help message and exit
  --user USER           User ID
  --tier TIER           Tier: public|source|private_<user> (default private)
  --threshold THRESHOLD
                        Auto-promote to public if similar success facts >=
                        threshold (default 3)
  --no-promote          Skip auto-promotion; just write with outcome=success
  --allow-pii           Write to the public tier even if it contains PII
```

- `text` — fact 文本（通常是一句"这招管用 / 搞定了"）。
- `--user USER` — 用户 ID。
- `--tier TIER` — tier：`public|source|private_<user>`（默认 `private`）。
- `--threshold THRESHOLD` — 相似 success facts 数量达到该阈值时自动晋升到 public（默认 3）。
- `--no-promote` — 跳过自动晋升，只以 `outcome=success` 写入。
- `--allow-pii` — 即使内容含 PII 也写入 public 层。

### `am fail`

写入 fact + 自动识别失败模式（`kind=failure_pattern`，`tier=public`）。

```
usage: am fail [-h] [--user USER] [--tier TIER] [--allow-pii] text

positional arguments:
  text         Fact text describing a failed approach

options:
  -h, --help   show this help message and exit
  --user USER  User ID
  --tier TIER  Tier: public|source|private_<user> (default public)
  --allow-pii  Write to the public tier even if it contains PII
```

- `text` — 描述失败做法的 fact 文本。
- `--user USER` — 用户 ID。
- `--tier TIER` — tier：`public|source|private_<user>`（默认 `public`）。
- `--allow-pii` — 即使内容含 PII 也写入 public 层。

### `am postmortem`

写入一条 LESSON fact（`kind=postmortem/lesson`，`tier=public`，`importance=0.99`）。

```
usage: am postmortem [-h] [--user USER] [--tier TIER] [--tier-hint TIER_HINT]
                     [--behavior-class BEHAVIOR_CLASS]
                     text

positional arguments:
  text                  LESSON fact text (must include error + root cause +
                        fix)

options:
  -h, --help            show this help message and exit
  --user USER           User ID
  --tier TIER           Tier: public|source|private_<user> (default public,
                        v1.16+)
  --tier-hint TIER_HINT
                        tier_hint metadata field (default: lesson)
  --behavior-class BEHAVIOR_CLASS
                        behavior_class when tier_hint=behavior (default:
                        lesson)
```

- `text` — LESSON fact 文本（必须包含 error + root cause + fix）。
- `--user USER` — 用户 ID。
- `--tier TIER` — tier：`public|source|private_<user>`（默认 `public`，v1.16+）。
- `--tier-hint TIER_HINT` — `tier_hint` 元数据字段（默认 `lesson`）。
- `--behavior-class BEHAVIOR_CLASS` — 当 `tier_hint=behavior` 时的 `behavior_class`（默认 `lesson`）。

### `am mental-model`

Hindsight 式固定问题答卷（`kind=mental_model`）。

```
usage: am mental-model [-h] {list,rebuild} ...

positional arguments:
  {list,rebuild}
    list          List all mental_models for tier
    rebuild       Re-synthesize a mental_model from canonical facts

options:
  -h, --help      show this help message and exit
```

- `list` — 列出该 tier 下所有 mental_model。
- `rebuild` — 从 canonical facts 重新合成一个 mental_model。

### `am knowledge-page`

Hindsight 式知识页（`kind=knowledge_page`）。

```
usage: am knowledge-page [-h] {upsert,list,get} ...

positional arguments:
  {upsert,list,get}
    upsert           Insert or refresh a knowledge_page
    list             List knowledge_pages
    get              Get knowledge_page by slug + linked facts

options:
  -h, --help         show this help message and exit
```

- `upsert` — 插入或刷新一个 knowledge_page。
- `list` — 列出 knowledge_pages。
- `get` — 按 slug 取 knowledge_page 及其关联 facts。

### `am cascade`

重放级联写入队列（embed 失败的）。

```
usage: am cascade [-h] {replay,stats,purge} ...

positional arguments:
  {replay,stats,purge}
    replay              Replay pending cascade rows
    stats               Show cascade queue counts
    purge               Delete old succeeded/failed rows

options:
  -h, --help            show this help message and exit
```

- `replay` — 重放待处理的级联行。
- `stats` — 显示级联队列计数。
- `purge` — 删除已成功 / 已失败的旧行。

### `am mcp`

MCP 服务器（Model Context Protocol）。

```
usage: am mcp [-h] {serve} ...

positional arguments:
  {serve}
    serve     Run MCP stdio server

options:
  -h, --help  show this help message and exit
```

- `serve` — 运行 MCP stdio 服务器。

### `am reflection`

情景反思（合并 + tombstone）。

```
usage: am reflection [-h] {run} ...

positional arguments:
  {run}
    run       Run reflection on a tier

options:
  -h, --help  show this help message and exit
```

- `run` — 对某个 tier 运行反思。

### `am auto-link`

Zettelkasten 自动链接（audit-safe）。

```
usage: am auto-link [-h] {backfill} ...

positional arguments:
  {backfill}
    backfill  Backfill auto-links for existing facts

options:
  -h, --help  show this help message and exit
```

- `backfill` — 为既有 facts 回填自动链接。

### `am decay-sweep`

[v1.14.73] 按过期策略自动软删除 facts。

```
usage: am decay-sweep [-h] {run,stats,stagnation} ...

positional arguments:
  {run,stats,stagnation}
    run                 Run decay sweep (dry-run by default)
    stats               Show decay-eligible counts only (no sweep)
    stagnation          Detect stagnation in recent decay sweeps (read-only)

options:
  -h, --help            show this help message and exit
```

- `run` — 运行过期清扫（默认 dry-run）。
- `stats` — 只显示符合过期条件的计数（不清扫）。
- `stagnation` — 检测近期过期清扫是否停滞（只读）。

### `am consolidate`

休眠期记忆维护（ADR-0007）：dedup / upgrade / classify / promote。

```
usage: am consolidate [-h] [--actions ACTIONS] [--age-days AGE_DAYS]
                      [--user USER] [--tier {all,public,source,private}]
                      [--cap CAP] [--execute] [--report REPORT]

options:
  -h, --help            show this help message and exit
  --actions ACTIONS     comma-separated subset of
                        dedup,upgrade,classify,promote
  --age-days AGE_DAYS   only consider facts older than this (default 0 = every
                        age)
  --user USER           whose private tier to look in ('admin' = admin's own
                        DB)
  --tier {all,public,source,private}
                        which tier to look in (default all)
  --cap CAP             max facts to consider per run (default 6000)
  --execute             actually apply the changes; default is a dry-run
                        report
  --report REPORT       write the JSON report to this file
```

- `--actions ACTIONS` — 要执行的动作，逗号分隔，取自 `dedup,upgrade,classify,promote` 的子集。
- `--age-days AGE_DAYS` — 只考虑早于该天数的 facts（默认 0 = 不限年龄）。
- `--user USER` — 查谁的 private 层（`'admin'` 表示 admin 自己的 DB）。
- `--tier {all,public,source,private}` — 查哪一层（默认 `all`）。
- `--cap CAP` — 每次运行最多考虑多少条 fact（默认 6000）。
- `--execute` — 真正应用改动；默认只出一份 dry-run 报告。
- `--report REPORT` — 把 JSON 报告写到该文件。

### `am bot`

多用户 bot 管理（仅 admin）。

```
usage: am bot [-h]
              {on,off,add-user,list-users,promote,demote,bind-platform,unbind,status,apikey}
              ...

positional arguments:
  {on,off,add-user,list-users,promote,demote,bind-platform,unbind,status,apikey}
    on                  Enable multi-user mode
    off                 Disable multi-user mode
    add-user            Create empty 9-db layout for a new user
    list-users          List users on disk + their roles
    promote             Promote user to admin
    demote              Demote admin to user
    bind-platform       Map platform chat_id to user_id
    unbind              Remove a platform binding
    status              Show bot on/off + platform bindings
    apikey              Issue / list / revoke per-user API keys

options:
  -h, --help            show this help message and exit
```

- `on` — 开启多用户模式。
- `off` — 关闭多用户模式。
- `add-user` — 为新用户创建空的 9-db 布局。
- `list-users` — 列出磁盘上的用户及其角色。
- `promote` — 把用户提升为 admin。
- `demote` — 把 admin 降为普通用户。
- `bind-platform` — 把 platform chat_id 映射到 user_id。
- `unbind` — 移除一条 platform 绑定。
- `status` — 显示 bot 开关状态 + platform 绑定。
- `apikey` — 签发 / 列出 / 吊销按用户的 API key。

### `am admin`

admin 系统操作。

```
usage: am admin [-h] {audit-log,demote,whoami} ...

positional arguments:
  {audit-log,demote,whoami}
    audit-log           Read audit rows
    demote              Move a public fact to private_<user> (admin only)
    whoami              Show current admin lock

options:
  -h, --help            show this help message and exit
```

- `audit-log` — 读取审计行。
- `demote` — 把一条 public fact 移入 `private_<user>`（仅 admin）。
- `whoami` — 显示当前的 admin 锁。

### `am lock-rule`

管理驱动 `/v1/classify` 的 LOCK 规则。

```
usage: am lock-rule [-h] {add,list,delete,test} ...

positional arguments:
  {add,list,delete,test}
    add                 Seed a new LOCK rule
    list                List LOCK rules
    delete              Soft-delete a LOCK rule by rule_id
    test                Evaluate text against current LOCK rules

options:
  -h, --help            show this help message and exit
```

- `add` — 新增一条 LOCK 规则。
- `list` — 列出 LOCK 规则。
- `delete` — 按 `rule_id` 软删除一条 LOCK 规则。
- `test` — 用当前 LOCK 规则评估一段文本。

### `am recall-history`

列出最近的召回查询（来自 `recall_log.jsonl`）。

```
usage: am recall-history [-h] [--limit LIMIT] [--tier TIER] [--user USER]
                         [--hours HOURS] [--contains CONTAINS] [--reverse]

options:
  -h, --help           show this help message and exit
  --limit LIMIT        Max entries to show (default 20)
  --tier TIER          Filter by tier (public/source/private)
  --user USER          Filter by user_id
  --hours HOURS        Only show entries from the last N hours
  --contains CONTAINS  Substring filter on query text
  --reverse            Show oldest first (default newest first)
```

- `--limit LIMIT` — 最多显示多少条（默认 20）。
- `--tier TIER` — 按 tier 过滤（`public/source/private`）。
- `--user USER` — 按 `user_id` 过滤。
- `--hours HOURS` — 只显示最近 N 小时内的记录。
- `--contains CONTAINS` — 对查询文本做子串过滤。
- `--reverse` — 最旧的排在前面（默认最新的在前）。

### `am recall-trail`

追踪是哪些召回查询把某条 fact 带回来的。

```
usage: am recall-trail [-h] [--hours HOURS] [--limit LIMIT] fact_id

positional arguments:
  fact_id        fact id to trace

options:
  -h, --help     show this help message and exit
  --hours HOURS  only the last N hours (0 = all time)
  --limit LIMIT  cap rows shown (default 20)
```

- `fact_id` — 要追踪的 fact id。
- `--hours HOURS` — 只看最近 N 小时（`0` = 全部时间）。
- `--limit LIMIT` — 最多显示多少行（默认 20）。

### `am consult`

主动咨询：按 query 命中 success_pattern / failure_pattern / lesson。

```
usage: am consult [-h] [--user USER] [--tier TIER] [--top-k TOP_K] query

positional arguments:
  query          What you're stuck on / want to consult about

options:
  -h, --help     show this help message and exit
  --user USER    User ID
  --tier TIER    Tier to consult (public|source|private_<user>, default
                 public)
  --top-k TOP_K  Top K hits per kind (default 2)
```

- `query` — 你卡在哪 / 想咨询什么。
- `--user USER` — 用户 ID。
- `--tier TIER` — 要咨询的 tier（`public|source|private_<user>`，默认 `public`）。
- `--top-k TOP_K` — 每个 kind 取前 K 条命中（默认 2）。

### `am recall-auto`

把错误 / 工具输出字符串自动分类到正确的召回区。

```
usage: am recall-auto [-h] text

positional arguments:
  text        Error message or tool output (use "-" for stdin)

options:
  -h, --help  show this help message and exit
```

- `text` — 错误信息或工具输出（用 `"-"` 读 stdin）。

### `am relay`

中继服务（postman，不是 reader）。

```
usage: am relay [-h] {serve,register,add,ban,list,poll,lookup} ...

positional arguments:
  {serve,register,add,ban,list,poll,lookup}
    serve               Run the relay service
    register            Register this node with a relay
    add                 Add another relay this node can use
    ban                 Ban a node from the relay, or list and lift bans
    list                Show the relays this node uses, in order
    poll                Take what the relay has for us and answer it
    lookup              Check whether a peer is on the relay

options:
  -h, --help            show this help message and exit
```

- `serve` — 运行中继服务。
- `register` — 把本节点注册到某个中继上。
- `add` — 添加本节点可用的另一个中继。
- `ban` — 把某个节点从中继封禁，或列出 / 解除封禁。
- `list` — 按顺序列出本节点使用的中继。
- `poll` — 取回中继上给我们的内容并应答。
- `lookup` — 检查某个 peer 是否在该中继上。

### `am pending`

列出已写入但从未晋升的候选。

```
usage: am pending [-h] [--limit LIMIT] [--tier TIER] [--user USER]

options:
  -h, --help     show this help message and exit
  --limit LIMIT  How many to list (default 20)
  --tier TIER    Which tier to look in: all | public | private
  --user USER    Whose private tier to look in (default admin)
```

- `--limit LIMIT` — 列出多少条（默认 20）。
- `--tier TIER` — 查哪一层：`all | public | private`。
- `--user USER` — 查谁的 private 层（默认 `admin`）。

### `am retired`

列出因"不管用"而被退役的 facts。

```
usage: am retired [-h] [--limit LIMIT] [--tier TIER] [--user USER]

options:
  -h, --help     show this help message and exit
  --limit LIMIT  How many to list (default 20)
  --tier TIER    Which tier to look in: all | public | private
  --user USER    Whose private tier to look in (default admin)
```

- `--limit LIMIT` — 列出多少条（默认 20）。
- `--tier TIER` — 查哪一层：`all | public | private`。
- `--user USER` — 查谁的 private 层（默认 `admin`）。

### `am reactivate`

把一条退役 fact 恢复为当前事实。

```
usage: am reactivate [-h] [--reason REASON] fact_id

positional arguments:
  fact_id          Fact id

options:
  -h, --help       show this help message and exit
  --reason REASON  Why it is being restored
```

- `fact_id` — fact id。
- `--reason REASON` — 为什么要恢复。

### `am confirm`

晋升一条 pending 候选。

```
usage: am confirm [-h] [--force] [--kind KIND] [--tier TIER] [--user USER]
                  [--llm]
                  candidate_id

positional arguments:
  candidate_id  Candidate id

options:
  -h, --help    show this help message and exit
  --force       Required: publishes the fact as commons
  --kind KIND   Kind to publish as (public only holds
                lessons/methods/workflows/models/patterns)
  --tier TIER   Which tier to look in: all | public | private
  --user USER   Whose private tier to look in (default admin)
  --llm         When the content reads as private, ask the LLM to abstract the
                method out of it and publish the abstraction instead. The
                rules judge the proposal; a proposal that still reads as
                private is refused.
```

- `candidate_id` — 候选 id。
- `--force` —（必填）把该 fact 作为 commons 发布。
- `--kind KIND` — 发布成什么 kind（public 层只接受 lessons / methods / workflows / models / patterns）。
- `--tier TIER` — 查哪一层：`all | public | private`。
- `--user USER` — 查谁的 private 层（默认 `admin`）。
- `--llm` — 当内容读起来像 private 时，让 LLM 把其中的方法抽象出来，改为发布这个抽象。规则会对提案把关；仍然读起来像 private 的提案会被拒绝。

### `am agent`

各接入 agent 想用哪个 LLM provider。

```
usage: am agent [-h] [--provider PROVIDER] [--model MODEL] [--list]
                [--remove REMOVE]
                [name]

positional arguments:
  name                 Agent name, e.g. hermes

options:
  -h, --help           show this help message and exit
  --provider PROVIDER  minimax | openai | openrouter | custom
  --model MODEL        Model name, e.g. MiniMax-M3.1-Flash-Preview
  --list               Show the table
  --remove REMOVE      Remove an agent from the table
```

- `name` — agent 名称，例如 `hermes`。
- `--provider PROVIDER` — `minimax | openai | openrouter | custom`。
- `--model MODEL` — 模型名，例如 `MiniMax-M3.1-Flash-Preview`。
- `--list` — 显示整张表。
- `--remove REMOVE` — 从表里移除某个 agent。

### `am reject`

丢弃一条 pending 候选。

```
usage: am reject [-h] [--reason REASON] [--tier TIER] [--user USER]
                 candidate_id

positional arguments:
  candidate_id     Candidate id

options:
  -h, --help       show this help message and exit
  --reason REASON  Why it is dropped
  --tier TIER      Which tier to look in: all | public | private
  --user USER      Whose private tier to look in (default admin)
```

- `candidate_id` — 候选 id。
- `--reason REASON` — 为什么丢弃。
- `--tier TIER` — 查哪一层：`all | public | private`。
- `--user USER` — 查谁的 private 层（默认 `admin`）。

### `am peer`

节点身份 + 关系（Phase 1：仅 status）。

```
usage: am peer [-h]
               {open-search,connect,read,status,init,sign,verify,friend,trust,audit,health,quarantine,blacklist,export,export-config,import-config,import,rekey,rekey-apply,rekey-log,rekey-accept,rekey-reject,rekey-pending,endpoint,send-rekey,send-topic,allow-search,unallow-search,endpoints,test,connect-mode,relay-key,relay-status,outbound-search,fanout,rl,search,topic}
               ...

positional arguments:
  {open-search,connect,read,status,init,sign,verify,friend,trust,audit,health,quarantine,blacklist,export,export-config,import-config,import,rekey,rekey-apply,rekey-log,rekey-accept,rekey-reject,rekey-pending,endpoint,send-rekey,send-topic,allow-search,unallow-search,endpoints,test,connect-mode,relay-key,relay-status,outbound-search,fanout,rl,search,topic}
    open-search         Open or close public-tier search for signature-
                        verified peers
    connect             Meet a node that cannot reach you: read its identity
                        and record it
    read                Search a peer's public tier (read-only, signed)
    status              Show this peer identity (peer_id + key + DB path)
    init                Initialize peer identity if not yet present
                        (idempotent)
    sign                Sign a payload (for testing)
    verify              Verify a signature against a public key
    friend              Manage friend list (Phase 2)
    trust               Update trust score for a peer
    audit               Show audit log feed for a peer (Ship I)
    health              Show health status for a peer (Ship J)
    quarantine          Quarantine a peer (Ship L) -- exclude from fanout, set
                        trust=0
    blacklist           Blacklist a peer (trust=0)
    export              Export social_graph to YAML for backup
    export-config       Full peer-config export (Ship M) - v1.1 bundle with
                        topics + quarantine + rate limits
    import-config       Full peer-config import (Ship M) - v1.0 or v1.1 bundle
    import              Import social_graph from YAML bundle
    rekey               Build a signed REKEY message (announces peer_id
                        change)
    rekey-apply         Apply a received REKEY message
    rekey-log           Show REKEY message audit log
    rekey-accept        Accept a pending rekey by id (Ship N)
    rekey-reject        Reject a pending rekey by id (Ship N)
    rekey-pending       List pending rekey requests awaiting confirmation
                        (Ship N)
    endpoint            Manage peer HTTP endpoint (Phase 3 transport)
    send-rekey          Build + POST signed REKEY msg to a peer (Phase 3
                        transport)
    send-topic          Build + POST my topic_index to a peer (Phase 3
                        transport)
    allow-search        Mark a friend as allowing my searches (opt-in)
    unallow-search      Revoke search permission for a friend
    endpoints           List or replace the addresses for a peer
    test                Run a real search against a peer and say where it
                        stopped
    connect-mode        Put a peer in direct or relay mode
    relay-key           Record a peer's encryption key
    relay-status        Show the relay state of every peer
    outbound-search     Set whether I may search a peer (default: yes)
    fanout              Auto peer-search on a local miss (on by default)
    rl                  PPS per-peer rate-limit admin: status / reset /
                        rebuild
    search              Demand-driven search across friends (read-only, no DB
                        write)
    topic               Manage topic_index for soft routing (S1)

options:
  -h, --help            show this help message and exit
```

- `open-search` — 对签名验证通过的 peer 开启或关闭 public 层搜索。
- `connect` — 结识一个够不到你的节点：读取它的身份并记录下来。
- `read` — 搜索某个 peer 的 public 层（只读、带签名）。
- `status` — 显示本节点身份（`peer_id` + key + DB 路径）。
- `init` — 若尚无 peer 身份则初始化（幂等）。
- `sign` — 对一个 payload 签名（测试用）。
- `verify` — 用公钥校验一个签名。
- `friend` — 管理好友列表（Phase 2）。
- `trust` — 更新某个 peer 的信任分。
- `audit` — 显示某个 peer 的审计日志流（Ship I）。
- `health` — 显示某个 peer 的健康状态（Ship J）。
- `quarantine` — 隔离某个 peer（Ship L）：排除出 fanout，信任分置 0。
- `blacklist` — 拉黑某个 peer（`trust=0`）。
- `export` — 把 `social_graph` 导出为 YAML 以便备份。
- `export-config` — 完整 peer 配置导出（Ship M）：v1.1 bundle，含 topics + quarantine + 限流。
- `import-config` — 完整 peer 配置导入（Ship M）：接受 v1.0 或 v1.1 bundle。
- `import` — 从 YAML bundle 导入 `social_graph`。
- `rekey` — 构造一条签名的 REKEY 消息（宣告 peer_id 变更）。
- `rekey-apply` — 应用一条收到的 REKEY 消息。
- `rekey-log` — 显示 REKEY 消息审计日志。
- `rekey-accept` — 按 id 接受一条待确认的 rekey（Ship N）。
- `rekey-reject` — 按 id 拒绝一条待确认的 rekey（Ship N）。
- `rekey-pending` — 列出等待确认的 rekey 请求（Ship N）。
- `endpoint` — 管理 peer 的 HTTP endpoint（Phase 3 传输）。
- `send-rekey` — 构造并 POST 一条签名 REKEY 消息给 peer（Phase 3 传输）。
- `send-topic` — 构造并 POST 我的 `topic_index` 给 peer（Phase 3 传输）。
- `allow-search` — 标记某个好友允许我搜索它（opt-in）。
- `unallow-search` — 撤销某个好友的搜索许可。
- `endpoints` — 列出或替换某个 peer 的地址。
- `test` — 对某个 peer 真正跑一次搜索，并报告它在哪一步停下。
- `connect-mode` — 把某个 peer 设为直连或中继模式。
- `relay-key` — 记录某个 peer 的加密密钥。
- `relay-status` — 显示每个 peer 的中继状态。
- `outbound-search` — 设置我是否可以搜索某个 peer（默认可以）。
- `fanout` — 本地未命中时自动向 peer 搜索（默认开启）。
- `rl` — 按 peer 的 PPS 限流管理：status / reset / rebuild。
- `search` — 按需跨好友搜索（只读，不写 DB）。
- `topic` — 管理用于软路由的 `topic_index`（S1）。

### `am platform`

管理 bot-binding.db（platforms + bindings + users）。

```
usage: am platform [-h]
                   {list,list-users,list-bindings,resolve,token-get,token-set,bind,unbind,add-user,set-plan,verify}
                   ...

positional arguments:
  {list,list-users,list-bindings,resolve,token-get,token-set,bind,unbind,add-user,set-plan,verify}
    list                List platforms
    list-users          List user_meta rows
    list-bindings       List bindings (active only)
    resolve             Resolve a chat_id -> user_id
    token-get           Print platform token (audit row written)
    token-set           Update token for an existing platform row
    bind                Create binding (chat_id -> user_id)
    unbind              Revoke a binding by binding_id or chat_id
    add-user            Add user_meta row (and 9-db layout)
    set-plan            Update a user's subscription_plan (admin only)
    verify              Verify all 6 invariants on bot-binding.db

options:
  -h, --help            show this help message and exit
```

- `list` — 列出 platforms。
- `list-users` — 列出 `user_meta` 行。
- `list-bindings` — 列出绑定（仅生效中的）。
- `resolve` — 把 `chat_id` 解析成 `user_id`。
- `token-get` — 打印 platform token（会写一条审计行）。
- `token-set` — 更新已有 platform 行的 token。
- `bind` — 创建绑定（`chat_id` → `user_id`）。
- `unbind` — 按 `binding_id` 或 `chat_id` 撤销绑定。
- `add-user` — 新增 `user_meta` 行（并创建 9-db 布局）。
- `set-plan` — 更新某个用户的 `subscription_plan`（仅 admin）。
- `verify` — 校验 bot-binding.db 上的全部 6 条不变量。

## 相关文档

- [`api.zh-CN.md`](./api.zh-CN.md) — REST API 中文参考（含 `/v1/health` 完整字段说明）
- [`faq.zh-CN.md`](./faq.zh-CN.md) — 常见问题
- `OPERATOR_RUNBOOK.md` — 运维手册（`degraded` 排查等）

英文完整版: [cli.md](./cli.md)
