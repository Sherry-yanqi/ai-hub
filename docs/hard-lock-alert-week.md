# 机器硬锁持续下沉：只读告警周实施说明

状态：进行中（只读告警，阻断未启用）。本文不是完成声明。一周观察记录不齐，或误报尚未说明处理方式之前，不得把 `HARD_LOCK_ENFORCE` 打开，也不得把 `docs/system-upgrade-plan.md` 第 4 项标成「已完成」。

## 1. 做了什么

在已有 PR 校验、`ops/scripts/validate-repository.sh` 以及 P0 必需状态检查 `validate` 之上，把仍主要写在 `AGENTS.md` 里的两类检查落成可执行脚本：

1. 敏感数据防外发：复用已有 `scripts/guards/outbound_guard.py`（PR #31/#34）的 `scan_outbound_payload`，对仓库文本文件做扫描。不重写规则引擎。
2. 跨助手权限边界：新增 `scripts/guards/assistant_boundary_guard.py`，校验助手动作是否越权，并扫描工作流/脚本中的 `write-all`、直接推送 `main`、免审合并、把 SSH 私钥或云管理员凭据写进仓库等迹象。

统一入口是 `scripts/guards/hard_lock_gate.py`，已接入 `ops/scripts/validate-repository.sh`。离线门禁通过后，生产权限仍按 `AGENTS.md` 另行授权；历史批准不能重放。

## 2. 告警模式如何运行

- 默认 `--mode alert`（或环境变量 `HARD_LOCK_MODE` 缺省为 `alert`）：只打印告警，退出码 0，**不拦住合并**。日志含 `ALERT-ONLY` /「只读告警」和「不拦住合并」。
- 阻断开关默认关闭。只有显式传入 `--mode enforce`，或设置 `HARD_LOCK_ENFORCE=1` / `HARD_LOCK_MODE=enforce` 时才在有发现项时退出 1。
- 失败输出定位到文件、规则和修复方向。报告与 JSON（`--report`）不打印密钥、账单或证件原文。
- 官方文档公开 API 地址（如 `generativelanguage.googleapis.com`）按 `AGENTS.md` 已有误报豁免处理；RFC 5737 / RFC 3849 文档 IP 不作为基础设施违规。

## 3. 分支保护核对（Ruleset，不是 Classic API）

核验时间：2026-12-04（Asia/Shanghai，UTC+8）。查询接口为 GitHub Repository Ruleset API `repos/Sherry-yanqi/ai-hub/rulesets/28545018`，不以已过时的 Classic 分支保护摘要接口为准。

- 保护机制：Repository Ruleset `Protect main`（ID **28545018**）
- enforcement：`active`
- 必需状态检查：`validate`（`strict_required_status_checks_policy=true`）
- 绕过权限：`bypass_actors: []`
- 其它：必须经 PR；禁止删除；禁止强推

因此本门禁以只读告警模式挂到已有的 `validate` 工作流（其中调用 `bash ops/scripts/validate-repository.sh`）即可被 P0 硬锁执行。本周不启用阻断，不会改变 Ruleset 或 `validate.yml` 的命令结构。

## 4. 一周观察如何记

- 只读告警开始日期：2026-12-04（Asia/Shanghai，UTC+8）
- 计划观察到：2026-12-11（满 7 天）
- 记录方法：每次 `validate` 或本地运行 `python3 scripts/guards/hard_lock_gate.py --mode alert` 后，把输出末尾的 `hard-lock summary` 行，连同 product 范围新发现和误报判断，追加到下表。CI 不会自动回写本仓库，需人工或后续 PR 补记。
- 切换为强制阻断的标准（须同时满足）：满 7 天记录；product 范围误报已分类并说明处理；无未解释的高危 credential / 未脱敏财务身份误报。未满足则继续停在只读告警。

| 日期（UTC+8） | mode | findings | outbound | boundary | scan_errors | product | tests | 误报说明与处理 | 记录人 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 2026-12-04 | alert | 77 | 76 | 0 | 1 | 2 | 75 | 首日只启用告警，未开阻断。tests 75 条主要为合成夹具/规则示例（含 1 条对既有测试文件 `tests/test_dashboard_v2_html.py` 的 scan_error：`urlsplit` 遇到非法 IPv6 URL 被门禁兜住，未崩溃）。product 2 条均在 `scripts/cockpit_v2.py`，规则 `employer_picc_internal`：经人工复核为架构说明里的雇主外发红线自述（政策口号，不是内部资料原文），属误报，本周记录在案，暂不改规则、也不启用阻断。 | T-83 |

## 5. 尚未覆盖、因此尚未约束的入口

本门禁只覆盖：进入本仓库、并由 `validate` / 本地脚本扫描到的文本，以及 `check_assistant_action` 显式调用。下列入口尚未约束，不能当成已经硬锁：

- ECS 交互式 SSH / 生产壳层（不经本仓库 validate CI）
- Muse 浏览器会话（不经 `pack_muse_handoff` / `outbound_guard` 运行时封装）
- 微信端 Grok Bot 运行时进程
- ECS 上的 LiteLLM / 模型代理出站
- 人类操作员在宿主机上的直接操作
- 未走 validate CI 的本地 IDE / 代理会话

此外，未写入 `assistant_boundary_guard` 策略表的助手一律视为未覆盖（`covered=False`），不得假定已授权。

## 6. 为什么本项仍是「进行中」而不是「已完成」

升级计划验收要求「有一周只读告警的运行记录，写明误报处理和是否改为阻断。没有这份记录时，阻断保持未启用。」本文只登记了开始日期和记录方法，尚未写满 7 天观察，也尚未作出切换决定。因此第 4 项状态保持「进行中」，阻断开关保持关闭。
