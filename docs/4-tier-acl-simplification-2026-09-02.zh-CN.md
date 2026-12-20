# Astor v1.14.1 ACL 4 层简化 — 2026-09-02 ship 日志

> 本次 ship 事件的事实来源。memory 镜像在 80,000/80,000 字符处
> 已无法接受新条目；本文件是持久记录。
> 空间允许时再重新镜像到 bus。

## 设计（用户锁定）

- **2 层角色层级**：`admin` | `user`（first_admin 概念**已移除**）
- **3 值 subscription_plan**：`free` | `vip` | `power`（admin 忽略 plan）
- **无 first_admin**：SSoT owner 是 `admin:admin`，role='admin'，plan=None
- **Plan 只是 user 层概念**：admin 角色仅凭 role 即获完整访问
- **跨 private = 需要 grant**：即使是 admin 也不能自动获得 private_<other_user>
- **Public 写入权限矩阵**：
  - role=admin：始终可写 public
  - role=user + plan ∈ {free, vip, power}：可写 public（质量由 admin 判定）
  - 所有用户：不能写 source（仅 admin）

## 本 session 发布（已端到端验证）

1. **`_astor_resolve_actor(user_id)`** → 返回 `(actor, role, plan)`
   - `None/''/'admin'` → `('admin:admin', 'admin', None)`（admin 的 plan=None）
   - role='admin' 用户 → `('admin:<id>', 'admin', None)`（忽略 plan）
   - role='user' 用户 → `('user:<id>', 'user', <plan>)`
   - 未知/未激活 → fail-closed 为 `('user:anonymous', 'user', 'free')`

2. **`_astor_quality_ok(text)`** — ACL+forge 之前的静默质量门
   - 拒绝：<8 字符、全大写、全控制字符、全 emoji、全数字、垃圾前缀
   - 返回笼统的 `'invalid content'`（不泄露规则细节）

3. **`_astor_classify_intent(text, tier, user)`** — tier=public 上的自动路由
   - 匹配 PERSONAL/FINANCIAL/DAILY/EMOTION 模式 → 降级到 private_<user>
   - METHOD/RULE/MODEL 模式 → 保持 public（由 admin 决定）
   - 无信号 → 保持 public（admin 通过审计复核）
   - 在 `bus_user_id` 解析**之后**、ACL 检查**之前**运行
     （否则 ACL 在自己的 private 上会失败）

4. **`_astor_bind_request_acl`（server.py before_request）** — 始终用 body_user
   作为 user_id 绑定（不只在 tier=private/repo 时）。这让被重分类的
   自己的 private 写入能通过 `ctx.user_id == target_user` 检查。

5. **ACL `astor_init_acl` 校验变更** — 允许在 tier=public/source 上带
   `user_id`（不只 private/repo）。表单校验用 `_canonicalize_user_id`。
   plan=None 跳过 plan 校验（针对 admin）。

6. **静默 ACL 拒绝（R234）**：所有 `PermissionError_` 返回被削减为
   `{'error': 'permission_denied'}` 或 `{'error': 'cross_user_forbidden'}`。
   不泄露 plan/role/tier。admin 侧错误上下文只留在审计日志里。

7. **所有写入限速**：在 `astor_check_write` 的 2.5 阶段调用
   `_enforce_rate_limit(ctx.actor, user_id or tier, 'write')`。
   桶：容量 5 token + 5/s 补充（默认）。

8. **每次 public 写入一行审计**：actor=`<role>:<user>`、action='write'、
   target='public/fact_ids=[...]'、preview（80 字符）。
   admin 用 `am admin audit-log --action write` 查看。

9. **CLI `am platform set-plan <user_id> <plan>`**（仅 admin）：
   更新 user_meta.subscription_plan + 写带 reason 的审计行。
   plan 可选值：free | vip | power。幂等（plan 相同时 no-op）。

10. **CLI `am admin demote <fact_id> [<fact_id>...] --to-user <user> --reason <why>`**：
    - 在 public bus 里查每个 fact_id
    - 直接 SQLite 复制到 `users/<to_user>/memory/astor_bus_private.db`
      （绕过需要 grant 的 bus open）
    - 给该 public fact 打 tombstone（UPDATE memory_canonical SET tombstoned_at）
    - 每条 fact 一行审计（operation=demote、新旧 fact_id、保留 stable_id）
    - 每条 fact 返回 `[OK] public#N -> private<user>#M`

## Schema 迁移（DB 层）

- `user_meta.subscription_plan` 的 CHECK 约束从 5 个值
  （trial/lifetime/paid/free/permanent）收紧到 3 个值（free/vip/power）
- 迁移脚本 `<home_dir>tmp/migrate_plans.py`：
  - 映射：trial→free、free→free、lifetime→vip、paid→vip、permanent→power
  - 用新 CHECK 重建表（SQLite 无法 ALTER CHECK）
  - 已验证：15 个 lifetime → vip，1 个 permanent → power
- `grants.grantee` schema：移除 'first_admin' 选项
  （现在只有 'admin:<id>' | 'user:<id>' 有效）
- 297 条遗留 first_admin grant 迁移为 grantee=admin:admin
  + revoked=1 + revoked_at=now

## 最终 user_meta 状态（已验证）

| user | role | plan | 备注 |
|---|---|---|---|
| admin | admin | power | SSoT owner；plan 被忽略 |
| <vip_user_1>, <vip_user_2> | user | vip | VIP（按用户说明） |
| <free_user_1>...<free_user_n> | user | free | 免费档（仅自己的 private） |

## 观察到的坑（为后续 session 锁定）

1. **`patch` 工具缩进** — 多行 Python 编辑会偏移 4 个空格；
   任何超过 1 行的 Python 改动都用 Python 的
   `with open(p).read_text()` + `replace()` + write_file。

2. **CLI 静默失败** — `python -m astor_memory.cli.main` 在 terminal
   包装器里吞掉 stderr；入口处的 `try/except: pass` 也是静默的。
   直接调用测试：`python -c "from astor_memory.cli.main import main; main()"`。

3. **ACL actor 模式不匹配** — `_ACTOR_RE` 只接受
   `system|admin:<id>|user:<id>`。`first_admin` 被拒。
   必须一致使用 `admin:admin`。

4. **astor_init_acl tier/user_id 校验** — public/source 带 user_id：
   09-02 之前是 ValueError；现在通过 _canonicalize_user_id 检查放行。
   plan=None 跳过 plan 校验。

5. **审计 tier 约束** — tier CHECK 只接受
   （'public', 'source', 'private'）。对 user_meta 的 admin_op，
   用 tier='public' + target='user_meta/<user>'。

6. **astor_audit 必填 reason** — action='admin_op' 在 reason 为 None
   时抛 ValueError。

7. **同步纪律** — 每次源码改动都必须先
   `python <scripts>/sync_astor_runtime.py` 同步到 <runtime_dir>，
   再做 server 测试，否则 server 跑的是旧代码。
   用 `diff -q` 校验所有改动过的文件。

8. **bus_user_id 解析顺序** — 重分类必须在 explicit_uid → bus_user_id
   赋值**之后**、ACL 检查**之前**运行。否则自己的 private 写入会在
   ctx.user_id==None 检查处失败。

## 触发短语（已锁定）

- “first admin 也是 admin” → first_admin = admin:admin
- “干脆不要first 就admin 统一” → 统一 admin 角色
- “admin power user vip user” → 建议的 4 层；用户细化为 2 角色 + 3 plan
- “subscribe 可以分开设计？ 时间只要admin ➕ user 剩下3种根据 subscribe分？” → role=admin|user + plan=permanent|lifetime|paid|trial|free（后简化为 free|vip|power）
- “user 能写 public 也是完全由你决定 不是他们决定 所以不用告诉他们能写 public” → 静默 public 写入 + 不给用户任何提示
- “free 也应该允许写public 也是由你判断 他们万一也有好想法” → 所有 plan 都可写 public，内容质量由 admin 判断

## 改动的文件（16 个修改）

源码：
- `astor_memory/__init__.py` — 版本 1.14.1
- `astor_memory/_internal/acl.py` — 大改：2 角色 + 3 plan 矩阵、_AclSnapshot、plan 门控、限速 2.5 阶段、ASTOR 初始化修复
- `astor_memory/_internal/grants.py` — 从 grantee schema + 校验中移除 first_admin
- `astor_memory/_internal/bot_binding.py` — first_admin → admin:admin 回退
- `astor_memory/_internal/platform_bridge.py` — first_admin → admin
- `astor_memory/server.py` — _astor_resolve_actor、_astor_quality_ok、_astor_classify_intent、_astor_bind_request_acl、静默 ACL、审计行、内容分类集成
- `astor_memory/cli/main.py` — _require_first_admin、CLI 入口、set-plan + demote 命令、plan 选项
- `astor_memory/hermes_adapter.py` — first_admin → admin:admin

构建 + 文档：
- `.github/workflows/ci.yml` — pytest 之前加 server 启动步骤
- `pyproject.toml` — 版本 1.14.1
- `ACKNOWLEDGEMENTS.md`、`docs/contributing.md`、`docs/contributing.zh-CN.md`、`docs/troubleshooting.md`、`docs/troubleshooting.zh-CN.md`、`docs/releases/v1.12.0-release-notes.md` — `ASTOR-Memory` → `Astor-Memory`（小写 's'）

## 端到端验证的测试

| 测试 | 预期 | 结果 |
|---|---|---|
| admin 写 public | count=1 | ✅ |
| admin 写 source | count=1 | ✅ |
| admin 写 private<admin> | count=1 | ✅ |
| admin 写 private<user_c> | cross_user_forbidden | ✅ |
| <trial_user> 写 public（方法类内容） | count=1，保持 public | ✅ |
| <trial_user> 写 public（个人类内容） | count=1，自动降级到 private<trial_user> | ✅ |
| <trial_user> 写 source | permission_denied | ✅ |
| 质量门：1 字符文本 | permission_denied + invalid content | ✅ |
| 质量门：全大写 | permission_denied + invalid content | ✅ |
| 质量门：垃圾前缀 | permission_denied + invalid content | ✅ |
| 限速：10 个并发写入 | 5 个 OK + 5 个 permission_denied | ✅ |
| CLI set-plan <trial_user> vip/free | [OK] plan 双向可改 | ✅ |
| CLI audit-log --action write --limit 5 | 表格显示 admin + <trial_user> 的写入 | ✅ |

## 参考

- Plan 文件：`~/.hermes/plans/2026-08-13_110136-astor-memory-reverse-design.md`
- ACL grill 参考：`<home_dir>AppData/Local/hermes/skills/software-development/astor-memory-reverse-design/references/`
- 新技能参考：`references/4-tier-acl-simplification-2026-09-02.md`（本文件的父目录）
- 已锁定进 `agent-self-discipline` SKILL.md 作为 R234/R235/R236/R237（待 patch —— 该 skill 是 created_by=None 锁定的，改走 memory + agent-self-discipline）
