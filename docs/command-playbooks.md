
# 固定执行流程（command_playbooks）人读说明

配套代码与配置：`scripts/command_playbook.py` + `config/command_playbooks.json`
（固定执行流程，含调研失败降级与新问题兜底）。本文是人读口径；与
`AGENTS.md`、`config/model_routing_policy.json` 冲突时，以后两者为准。

## 硬约束（口径统一）

- `config/quota_provider_registry.json` 的 `auto_routing.enabled=false`：
  **无静默自动切流**，不按余量自动切换出口。
- 千问 Token Plan 用完改走 DeepSeek：**必须人工确认**
  （`scripts/model_routing.py` 的 `human_confirm_deepseek`）；不自动付费。
- `config/search_policy.json` 默认 `none`：未命中规则不搜索；交互式
  `--enable-search` 不是稳定抓取通路。
- 路由 / 门禁**只读账本**（`quota_ledger_v1`）；observer 数值仅展示，不参与
  gate 判定（见 `docs/quota-ledger.md`）。
- Gemini / ChatGPT 属禁用出口（`disabled_exits`），**仅宪睿点名审阅例外**；
  LiteLLM 为候选、未验证、默认禁用。

## classify 用法

- 入口：`python3.11 scripts/command_playbook.py classify "<命令原文>"`
  （具体参数以脚本 `--help` 为准）。
- 执行前先 classify，得到命中的 playbook 与固定步骤；按 playbook 的失败处理表
  逐步执行，每步结果用 `scripts/ops_journal.py append` 记录。
- 未登记的命令类型：不猜流程，走「新问题兜底」，路由 gate 返回 `ask_human`。

## playbook 步骤与失败处理（通用表）

| 阶段 | 内容 | 允许的失败处理 |
| --- | --- | --- |
| 前置检查 | 输入、权限、额度快照新鲜度 | 快照过期/缺测 → gate `stop`（保守、不自动付费），再按步骤 fallback 执行 |
| 本地执行 | 本地确定性脚本优先 | 失败至多重试一次，然后降级或停 |
| 模型调用（如需） | 经 `scripts/model_routing.py` gate 后走允许出口 | gate `stop` → 按步骤 fallback 降级/标未知或 `ask_human`，不绕过门禁直接调用 |
| 验收 | 机器验证与人工验收分离 | 未确认 → 标待验收，不声明完成 |
| 记录 | `ops_journal.py append`（result/failures/usage） | 用量未知 → 记 `null` |

## 调研失败降级阶梯

1. 本地缓存 / 本地脚本可复算的结果（0 外部用量）。
2. 公开资料 + 千问 Token Plan（搜索默认 `none`）。
3. 两者都失败 → 报「缺测 / 未知」：research 的 `qwen_summarize` 步骤先按 `degrade_ladder`
   降级（本地脚本能完成的部分先完成，模型部分标「未知」），再 `ask_human` 问宪睿是否手动
   刷新额度快照或改走其他出口；不切未授权出口，不开交互式搜索。

结论口径只有三态：

- **已核到**：有可复现的证据来源与核实时间。
- **未核到**：查过但无法复现或证据不足。
- **未知**：没查或查不了（含缺测）。未知不得降格写成「已核到」。

## 新问题兜底（四步）

1. **记录**：`ops_journal.py append`，`new_problem=true`，保留命令原文与上下文。
2. **隔离**：classify 未命中即视为未登记，不执行未确认流程，gate 走 `ask_human`。
3. **临时处置**：给最小可行建议并明示「临时、非规则」；一次性偏好用完即弃。
4. **沉淀（四级漏斗）**：① 能固化为脚本/测试门禁的先固化；② 一次性临时偏好直接
   丢弃；③ 单项目专属沉淀进对应仓库 `AGENTS.md`；④ 跨项目复现两次以上才提炼进
   `skills/`（常驻核心技能不超过 10 个）。

## 路由 gate 决策

`scripts/model_routing.py` 的 gate 只给三种决策：

- **proceed**：出口已登记且未被禁用、额度快照新鲜且未熔断。
- **stop**：出口在 `disabled_exits`、已熔断（已用 ≥100% 或余额为 0），或额度
  缺测/快照过期（unknown）——保守停止，不自动付费、不用 0 冒充；playbook 层按步骤
  `on_failure/fallback` 处理（如 research 的 `qwen_summarize` 步骤先按
  `degrade_ladder` 降级、本地脚本部分先完成、模型部分标「未知」，再 `ask_human`）。
- **ask_human**：任务类型未登记，或 DeepSeek 未经人工确认。

本地脚本出口（`local_script`）不消耗模型额度，豁免额度门禁；缺测只影响模型出口
（如 `ops_readonly` 不传账本也 proceed，`research` 缺测则 stop）。

gate 之后的实际出口记入 `ops_journal` 的 `route` 字段；未走出口保持 `null`。
Token Plan 用完改走 DeepSeek 的，必须先拿到人工确认再记录 `route=deepseek`。

## 与全程记录的衔接

每次命令的 `intent`、`playbook`、`route`、`search_strategy`、`result`、
`failures`、`usage_estimate`（未知为 null）、`corrections`、`new_problem`
都通过 `scripts/ops_journal.py` 落盘；周汇总与脱敏规则见
[`docs/ops-journal.md`](ops-journal.md)。
