# astor-memory 的 RRSI 路线图 (2026-09-22)

**现状：** 部分发布（v1.15.6、v1.15.7）。完整自进化 harness
**不推荐** —— 见下文“为什么我们停在 pass c”。

## RRSI 是什么？

[Regularized Recursive Self-Improvement of Agent Harnesses](https://arxiv.org/abs/2609.24972)
（Google Cloud AI Research + UNC + Stanford）。论文提出 7 条约束，
让 LLM 能在不对小 eval 集过拟合的前提下编辑自己的 agent harness：

| # | 约束 | 目标 |
|---|---|---|
| 1 | **每轮编辑预算**（余弦退火） | 早期允许大改，后期收窄归因 |
| 2 | **编辑账本**（每候选一条记录） | 追踪改了什么、为什么改、结果如何 |
| 3 | **停滞打破** | 强制探索未被触碰的组件 |
| 4 | **泄漏审计** | 验证 eval 集未被篡改 |
| 5 | **噪声下限** | 拒绝落在经验方差带内的分数变化 |
| 6 | **成本规则** | token 成本增加必须由分数提升买单 |
| 7 | **剪枝** | 丢掉不再产出价值的组件 |

## 我们发布了什么

### Pass a — 约束 4（泄漏审计）

`tests/eval_runner.py` v1.15.6 — 给每次运行的 summary 追加三个新字段：

- `astor_version`（来自 `__init__.py`）
- `git_commit`（HEAD hash）
- `eval_set_hash`（`tests/eval_set.jsonl` 的 SHA-256 前缀）

趋势工具现在能区分“分数跳升是因为测试集被改了”和
“分数跳升是因为 harness 变好了”。

### Pass b — 约束 5（噪声下限）

`am decay-sweep` v1.15.7 — 在 `run` 和 `stats` 上都加了
`--require-no-recall-days N` 标志。一条在最近 N 天被 recall 过的
fact 受到保护、不会衰减，即使它重要度低、访问计数低 ——
因为它显然不是噪声。

默认 `N=30`，与 daily_brief 的节奏一致。`0` = 旧行为（关闭）。

### Pass c — 约束 1（编辑预算别名）

`am decay-sweep run --max-sweep-size N` 是 `--limit N` 的别名。
同样的 SQL、同样的审计，只是换了个 RRSI 名字。
让未来的 cron 脚本能对上论文的词汇。

### 仅规范 — 约束 2（编辑账本）部分具备

astor 已经为每次 decay-sweep 记录审计日志条目
（`actor=cli:decay-sweep`、`action=decay_sweep`）。这就是逐动作账本。
缺的是：

- 每候选的“这条想验证什么假设” —— 目前审计只说
  “swept fact X”，没有理由。
- 跨运行聚合工具 —— `tests/eval_trend.py` 是给 eval 趋势的，
  但没有对应的 decay-sweep 趋势工具。

两者都推迟。见下文“为什么我们停了”。

## 我们没发布的

| 约束 | 为什么推迟 |
|---|---|
| 2（账本理由） | 需要改 CLI UX：每个 sweep 调用方都得提供一个真正有信息量的 `--reason`，而不是 `decay_sweep_v1.14.73` 这种。风险：调用方都填一个通用字符串，账本就废了。 |
| 3（停滞打破） | 停滞检测需要一个 N 次 sweep 的窗口，在其中“未被触碰的组件”才有意义。我们还没有足够的 sweep 历史去判断“未触碰”长什么样。 |
| 6（成本规则） | “token 成本增加必须由分数提升买单”需要成对的 eval + token 计数器。eval 记录的是 latency_ms，不是 token。加 token 追踪是另一个 ship。 |
| 7（剪枝） | “丢掉不再产出价值的组件” —— astor 在 harness 层面没有“组件”这个概念。decay sweep 是最接近的类比。 |

## 为什么我们停在 pass c

论文的完整循环是 **LLM 修改自己的 harness**。astor 有两个不同的面，
在它们上面“harness”的含义不一样：

1. **Operator harness** —— eval 脚本、decay cron、daily_brief。
   operator 运行这些；LLM 编辑它们。
2. **Agent harness** —— 运行期 agent 在对话中调用的
   astor_recall / astor_write 工具。改这个要动 `hermes_adapter.py`
   和 agent 的 system prompt，越过了 R218（no-gateway-changes 规则）。

Pass a + b + c 为面 1 提供了可观测性 + decay 卫生。
剩下的约束（3、6、7）需要我们还没有的 operator 侧工具
（停滞窗口、成对的 eval+token 计数器、组件分类法）。

按 R12481（entity_lex pass 因缺真实数据而推迟）+ R11887
（n<20 笔交易在统计上不可靠）做 ship 决策：完整的 RRSI 循环
需要现有 pass a + b + c 发布后约一周的数据，
我们才能声称论文结论可迁移到 astor。

## 待办

- **v1.16.0**（提议）：cron `astor-rrsi-eval-weekly`，跑
  `tests/eval_runner.py` + `tests/eval_trend.py` 并把趋势报告
  写到 `logs/rrsi_eval_history.jsonl`。这是 pass 2/3/6/7 的
  数据采集器。
- **v1.17.0**（提议）：账本理由的 CLI UX。要求 operator
  每次 sweep 都提交一个 `--reason`。
- **v1.18.0**（提议）：用于成本规则的 token 预算追踪。

如果我们把这三个发出来再重新评估，就是在 R218 之内让 RRSI
获得完整覆盖的最小序列。

## 参考

- RRSI 论文：https://arxiv.org/abs/2609.24972
- 微信文章（中文）：https://mp.weixin.qq.com/s/xwe31Ff7I5VsTSgiuQ60uA
- astor decay-sweep 文档：`docs/architecture.md`（Decay 一节）
- astor eval harness：`tests/eval_runner.py`
