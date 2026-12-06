# 系统更新计划

记录日期：2026-12-02  
提出人：宪睿  
适用范围：`Sherry-yanqi/ai-hub`

本文登记后续要做的事。每条都标明各自状态：「已纳入更新计划（待实施）」的条目，在单独落地并通过该条自己的验收标准之前保持未生效，不改变现有脚本、页面、门禁和线上配置；P0 已完成，状态由 CI 自动刷新。

权威任务清单与驾驶舱计数规则：只把带「状态：」行的 ### 工作条目计为独立任务。已完成或进行中的权威条目写在「实施路线与优先级」下；待实施的权威条目只写在「已纳入更新计划（待实施）」下。「实施路线与优先级」里的 P1/P2/P3 小节只作路线索引，不得再写「状态：」行，以免与下方明细重复计数。

驾驶舱读取的 `outputs/roadmap_tasks.json` 是运行时任务数据，不在本仓库里，不能代替这份计划。`docs/build-log.md` 只记录已经做过的改动，计划项不写入该日记。

## 对照用的现有基线

下面这些已经在仓库或协作规范里，用来对照，本身不是待实施条目：

- 代码走特性分支和 PR。`AGENTS.md` 要求禁止直接推送 `main`。
- `.github/workflows/validate.yml` 的工作流和任务都叫 `validate`。它在 pull request，以及推送到 `main`、`codex/**` 时，运行 `python3 -m unittest discover -s tests -v` 和 `bash ops/scripts/validate-repository.sh`。
- `ops/scripts/validate-repository.sh` 检查 shell 语法、部署清单示例、完成声明门禁（`ops/scripts/check_completion_gate.sh`，见 P0 完成声明门禁）、禁止入库的敏感文件类型，以及明显的密钥样式。
- `scripts/guards/` 提供离线结构门禁，覆盖路径与工具白名单、参数和证据完整性。`AGENTS.md` 写明：结构校验通过不等于生产权限已经开通，历史批准不能重放。
- 隐私外发红线和助手权限边界，目前写在 `AGENTS.md` 的条文里。
- `skills/task-evidence-acceptance/SKILL.md` 和 `AGENTS.md` 第 8 节已有「两正一反」以及「一次性偏好不写入长期规则」的文字。第 3 项要补的是入库前必须考过的流程，现有文字在该流程落地前仍止于书面要求。
- 2026-12-02 写计划时只查了旧版分支保护摘要接口，看到必需状态检查执行级别为 `off`、检查项为空，据此误判为未开启。实际上 `main` 早在 2026-12-02 14:35（UTC+8）已由 Repository Ruleset `Protect main`（#28545018）保护，`validate` 为必需状态检查，旧接口对规则集不可见。现状以 P0 小节的自动刷新区块为准。

## 实施路线与优先级

按依赖排顺序。P0 没有强制拦住不合规合并时，后面的门禁都还是软约束。除已完成的 P0 前置硬锁和 P0 完成声明门禁外，其余各项仍是「已纳入更新计划（待实施）」，以本节之后的权威清单为准。P2 可以并行，投入保持低。本节 P1/P2/P3 只作路线索引，不写「状态：」行。

### P0 前置硬锁

<!-- AUTO-SYNC:P0-BRANCH-PROTECTION:START -->
状态：已完成（已通过 GitHub 分支保护 API 核验生效）

- 最近核验（Asia/Shanghai，UTC+8）：2026-12-04 00:26
- 保护机制：Repository Ruleset `Protect main`（#28545018）
- enforcement：`active`
- 必需状态检查：`validate`（strict=true）
- 绕过权限：bypass_actors: []
- 合并门禁：必须经 PR=是；禁止删除=是；禁止强推=是
- 验收对照：
  1. 动手前核对实际配置并留痕：通过（以本区块的核验记录为准）
  2. 必需状态检查包含 `validate`：通过
  3. 沿用现有测试和仓库校验命令，不改 `validate` 工作流、不扩大其他分支权限：同步机制只读取线上配置，刷新由独立工作流承担（人工项，不由脚本判定）

本区块由 `scripts/sync_branch_protection_doc.py` 生成，由 `.github/workflows/sync-branch-protection-doc.yml` 每日巡检刷新，请勿手改。
<!-- AUTO-SYNC:P0-BRANCH-PROTECTION:END -->

三处对账证据（人工核验记录，位于自动区块之外，不会被自动刷新覆盖；缺任何一处都不能标为已完成）：

1. CI 绿 / PR：PR #37（`validate` CI 通过，合并提交 `86b4e9b`）。
2. 线上验活：Repository Ruleset `Protect main`（#28545018）实查 2026-12-04 00:34（UTC+8），`enforcement=active`、必需检查 `validate`、`bypass_actors: []`；实查依据是规则集 API 的实时返回，不是文档快照。
3. 文档同步：上方 AUTO-SYNC 区块与线上规则集核对后落盘，之后由每日巡检继续对账（文档同步记录以区块内的最近核验时间为准）。

### P0 完成声明门禁（「已完成」三处对账铁律）

状态：已完成

三处对账证据：

1. CI 绿 / PR：PR #38（`validate` CI 通过，合并提交 `32b6819`）；合并后 `main` 上由 push 触发的 `validate` 运行 47153402808 实测通过。
2. 线上验活：合并后的 `main`（`32b6819`）实查 2026-12-04 00:41（UTC+8）：全仓模式 `bash ops/scripts/check_completion_gate.sh` 退出码 0；故意缺 PR 号的文档副本、缺证据的假任务、待实施条目被声明完成三类负向实测均退出码 1 并指出条目名；`Protect main`（#28545018）仍为 `active`、`bypass_actors: []`。
3. 文档同步：本条状态、PR 号与实测结果与 `main` 上的 CI 运行和门禁实测输出核对后落盘（文档同步记录）。

P0 级硬锁，与上一条并列。任何助手或人在口头或书面声明某个条目「已完成」之前，必须同时具备三处对账证据，缺一不可，禁止仅凭文档快照报完成：

1. CI 绿 / PR 证据：明确的 PR 号（如 `PR #37`），且该 PR 的 `validate` CI 通过。
2. 部署 / 线上验活证据：线上 API、规则集或服务的实时验活记录（例如 Ruleset ID 加实查时间，或部署验活报告），不接受文档自证或历史快照。
3. 文档同步证据：本文档与实时状态源完成核对并落盘。

门禁机制：

- `scripts/guards/doc_completion_guard.py` 解析本文档，找出所有 `状态：已完成` 的条目，逐条检查上面三类证据；任一条目缺证据就输出条目名、缺失项和修复方向，并以退出码 1 阻断。待实施、进行中、未开始、未生效的条目不检查。
- 入口 `bash ops/scripts/check_completion_gate.sh`：无参数是全仓模式，已接入 `ops/scripts/validate-repository.sh`，因此在每个 PR 的 `validate` 必需检查（`Protect main`）里强制运行；`--task <关键词> --pr <PR号> --verify-record <记录> [--ci-status pass|fail]` 是单任务验收模式，用于助手声明完成之前，三项（PR 的 CI 全绿、验活记录存在、本文档里该任务状态为已完成且引用同一 PR 号）缺一即非零退出。
- 不改 `validate` 工作流的命令结构，也不改任何生产配置。
- 单测见 `tests/test_doc_completion_guard.py`。

反面案例：[`docs/anti-patterns/doc-truth-drift-20261204.md`](anti-patterns/doc-truth-drift-20261204.md)（2026-12-04 文档滞后事件：手工快照、旧接口漏读、无自动钩子，助手把文档当真值）。

验收标准：

- 全仓模式能拦住「已完成」缺 PR 号、缺 CI 通过说明、缺验活记录或缺文档同步记录的条目，并指出条目名。
- 单任务验收模式在 CI 未通过、验活记录缺失、文档状态不一致任一情况下返回非零。
- 门禁随 `validate` 运行；合入后 `main` 上的 `validate` 实测通过，且用故意缺证据的文档实测被拦截（已于 2026-12-04 实测，见上方证据）。

目标：打开 GitHub `main` 分支保护里的「必需状态检查」，绑定现有 CI `validate`。检查不通过就不能合并。这一步只接已经在跑的测试和仓库校验。该项已落地，上面的区块是实时核验记录，不要手改。

验收标准：

- 动手前核对 `main` 分支保护的实际勾选，核对结果写进该次改动说明。
- 必需状态检查包含 `validate`。该检查未通过时，不能合并进 `main`。
- 沿用现有测试和仓库校验命令，不同时改工作流，也不扩大其他分支权限。

### P1 门禁下沉，加上高频页面的可视化验收

路线索引（非独立任务，不写状态行，不计入驾驶舱条目）：P0 生效后分次落地下方权威清单第 4 项（机器硬锁持续下沉）和第 1 项（可视化证据回传验收）。

### P2 系统操作地图

路线索引（非独立任务，不写状态行，不计入驾驶舱条目）：对应下方权威清单第 2 项。可以和其他项并行，优先级低。只做索引，避免在地图上投入过多。

### P3 技能三题考卷与规则分层

路线索引（非独立任务，不写状态行，不计入驾驶舱条目）：对应下方权威清单第 3 项。先积累足够的真实踩坑样本，再落地考卷。样本不够时，这一项继续待实施。

## 已纳入更新计划（待实施）

本节是待实施事项的权威清单。驾驶舱与解析器按本节带「状态：」的 ### 条目计数；与上方路线索引不要重复写状态行。

### 1. 可视化证据回传验收

状态：已完成  
优先级：P1

三处对账证据：

1. CI 绿 / PR：PR #47（`validate` CI 通过，合并提交 `04cc738`，合入时间 2026-12-04 11:11 UTC+8）。该 PR 的 `validate` CI 运行 47257199454 通过；合入后 `main` 上由 push 触发的 `validate` 运行 47257350825 实测通过。
2. 线上验活：本机 `127.0.0.1` 脱敏夹具无头验收实查 2026-12-04 11:01（UTC+8），机器检查通过，四个页签各一张当次真实 PNG，记录见 `docs/visual-acceptance/latest/`。人工抽检由宪睿于 2026-12-04 18:20（UTC+8）通过，范围是截图机制可靠性（页面完整、无白屏、无报错），对话原话「通过」。
3. 文档同步：本 PR 将本条状态改为「已完成」，并把人工抽检结论写入 `docs/visual-acceptance/latest/record.json`，与上述 PR/CI、11:01 机器验收记录及 18:20 抽检结论核对后落盘（文档同步记录）。合入后权威清单计数应为已完成 4 / 进行中 1（第 4 项机器硬锁只读告警周）/ 待实施 1（第 3 项 P3）。

驾驶舱和相关页面的前端、展示改动，在代码单测之外，对高频核心页面和这条改动实际走到的路径自动打开、点击，并回传真实截图。页面范围写在当次验收说明里。

截图要连同检查结果一起看。预期对不上、该出现的结果没有出现，或关键点击没有发生时，该项未通过，不能把这次展示改动记成已验收。同时保留人工抽检，避免截了图却没有人看。

机制入口：

- 验收脚本：`python3 ops/scripts/visual_accept.py`（实现 `scripts/visual_acceptance.py`）。默认在 `127.0.0.1` 用 `tests/fixtures/visual-acceptance/` 脱敏样例渲染，不走公网、不写 basic auth 或令牌。
- 门禁：`bash ops/scripts/check_visual_acceptance.sh`（`scripts/guards/visual_acceptance_guard.py`），已接入 `ops/scripts/validate-repository.sh`。
- 规范入口已写入 `AGENTS.md` 第 6 节和 `skills/task-evidence-acceptance/SKILL.md`。

验收标准：

- 自动打开和点击只覆盖高频核心页面，以及与当次改动相关的关键路径。
- 回传的是当次运行产生的真实截图。
- 验收记录把预期和截图中的实际结果放在一起核对。对不上、该出现的结果没有出现，或关键点击没有发生时，该项保持未通过，并拦住把这次展示改动记成已验收。
- 保留必要的人工抽检。抽检结论单独记录；没有人看过的截图，不单独当作已验收。
- 原有单测继续保留。截图验收与单测各记各的结果。

### 2. 系统操作地图（Feature / Ops Map）

状态：已完成  
优先级：P2，可并行，保持低投入

三处对账证据：

1. CI 绿 / PR：PR #46（`validate` CI 通过，合并提交 `dd7ba12`，合入时间 2026-12-04 10:58:36 UTC+8）。该 PR 的 `validate` CI 运行 47255433006 通过；合入后 `main` 上由 push 触发的 `validate` 运行 47255669683 实测通过。本地及合入后全量单测 567/567 通过，`bash ops/scripts/validate-repository.sh` 通过（路径校验核验 56 条仓库路径）。
2. 线上验活：ECS 部署与线上验活实查 2026-12-04 11:01（UTC+8）：主机 `~/ai-hub` 已在 `dd7ba12`；已平滑重启 `ai-hub-dashboard-api.service`，`/api/dashboard/health` 返回 `startup_version_id=dd7ba129feaa8f9b07d89e8c18036c00fa0da22c`、`started_at=2026-12-04T03:01:15+00:00`（即 11:01:15 UTC+8）；`/api/dashboard?source=cockpit:architecture` 返回 `ops_map.repo_path=docs/ops-map.md`、`href=./docs/ops-map.md`；`dashboard.html` 含 `#ops-map-link` 指向 `./docs/ops-map.md`；主机用 `/usr/bin/python3.11 scripts/guards/ops_map_paths.py` 通过。实施说明：宿主机默认 `python3` 为 3.6，不能运行该脚本的 `from __future__ import annotations`，本次验活用 3.11。
3. 文档同步：本 PR 将本条状态改为「已完成」，并与上述 PR/CI 及 2026-12-04 11:01 实查记录核对后落盘（文档同步记录）。合入后驾驶舱 `cockpit:tasks` 计数应变为已完成 3 / 进行中 0 / 待实施 3（第 1、4 项仍待实施，第 3 项 P3 不动）。

新增一份精简的系统操作地图，标清助手跨模块时需要的位置。地图只做索引：写路径、入口和禁止项，不复制源码或操作步骤。细节留在现有手册和脚本里，避免写完就过期。

计划索引四类内容：

- 驾驶舱各卡片对应的接口和源码位置。现有锚点包括页面 `dashboard.html`、只读服务 `scripts/dashboard_api.py`、板块注册 `config/dashboard_modules.json`。
- 日常高频任务的入口。
- ECS 常用只读检查和服务管理位置。现有材料包括 `ops/scripts/health-check.sh` 和 `ops/docs/OPERATIONS.md`。主机上的具体路径以实施时核实为准，未核实的写明未知。
- 禁止触碰的红线目录。至少包括宿主机 `/home/lixianrui/vault/` 中的私有数据与密钥，以及 `AGENTS.md` 已禁止助手持有的 SSH 私钥和云管理员凭据。

验收标准：

- 一份文档能查到上述四类信息。仓库路径和机器路径分开标注。正文不抄源码细节。
- 与 `AGENTS.md`、`ops/docs/` 和脚本入口互相链接，详细步骤留在原处。
- 未经核实的入口、快捷键或运行状态写明未知，并注明复核到期日。到期仍未核实的，继续标为未知。
- 落地后由 CI 或校验脚本自动核对文档里写到的仓库路径是否真实存在。路径缺失时校验失败，并指出是哪一条、哪个路径。
- 地图只帮助定位，不新增生产、部署或外发权限。

### 3. 技能三题考卷验收与规则分层

状态：已纳入更新计划（待实施）  
优先级：P3，须先有足够的真实踩坑样本

新的长期技能或长期规则入库前，用考卷验收。考卷仍是 2 个正常案例加 1 个故意埋坑的陷阱案例。通过标准是关键题与陷阱题必须全对；正常案例里哪几题算关键题，写在当次考卷上。关键题或陷阱题有一题未达到预定标准，该技能或规则保持未生效。

陷阱题必须取材于已经真实踩过的坑或事故，并在考卷上注明出处。没有出处的题不能用来充数。考卷的题目、作答、判定和结论留档，事后可以查阅。留档不保存敏感原文、凭据或完整对话。

协作规范同时把两类意见分开存放：只对当次任务有效的临时修改意见，以及要写入技能或记忆的长期规矩。临时偏好留在当次任务里。同一件事拆成多份技能入库时，仍按一个核心技能计数，避免用拆分绕过「常驻核心技能不超过 10 个」。

验收标准：

- 关键题或陷阱题有任一题未达到预定标准时，该技能或规则保持未生效。
- 每道陷阱题注明取材的真实踩坑或事故。没有出处的陷阱题不算通过。
- 陷阱案例能拦住缺来源或越权要求。预期结果是列出缺口并停止。
- 考卷记录可查阅：能回溯题目、作答、判定和结论，且不保存敏感原文、凭据或完整对话。
- 临时修改意见带有「仅限本次」标记，并且不进入 `skills/`、`AGENTS.md` 或长期记忆。
- 长期规矩单独写明适用范围。跨项目通用方法仍按 `AGENTS.md` 第 8 节：至少两次复现后才进入 `skills/`，常驻核心技能不超过 10 个。拆分同一能力的技能合并计数。

### 4. 机器硬锁持续下沉

状态：进行中（只读告警周，自 2026-12-04 起；一周观察记录尚未齐备，阻断未启用）  
优先级：P1，依赖 P0 的必需状态检查已经强制

在现有 PR 校验、仓库校验，以及 P0 要打开的必需状态检查之上，把仍主要写在自然语言条文里的两类检查，逐步做成自动化校验脚本和门禁：

- 敏感数据防外发校验
- 跨助手权限边界校验

做法沿用现有 Python 标准库脚本和单测，不引入重型框架。离线门禁通过后，生产权限仍按 `AGENTS.md` 另行授权。

先以只读告警运行一周：只报告问题，不拦住合并。确认误报可控后，再改成强制阻断，并挂到 P0 已经卡住的检查上。这一周的记录和切换决定写进实施说明。记录不齐，或误报还没说明如何处理时，继续停在只读告警。

失败时写明具体文件、触发的规则和修复方向。报告里不打印密钥、账单或证件内容。

实施进展（2026-12-04，Asia/Shanghai）：已落地 `scripts/guards/hard_lock_gate.py` 与 `scripts/guards/assistant_boundary_guard.py`，复用既有 `outbound_guard.py`，并以只读告警模式接入 `ops/scripts/validate-repository.sh`（默认退出码 0，可用 `HARD_LOCK_ENFORCE` 切换阻断，默认关闭）。分支保护 Ruleset `Protect main`（#28545018）仍强制绑定必需状态检查 `validate`。一周观察的记录方法、误报说明和尚未覆盖的入口写在 [`docs/hard-lock-alert-week.md`](hard-lock-alert-week.md)。记录尚未写满一周，也尚未作出是否改为阻断的决定，故本项保持「进行中」，不得标成「已完成」，阻断不得启用。

验收标准：

- 两类检查以可执行脚本或测试门禁的形式存在，并接入 PR 校验或 `ops/scripts/validate-repository.sh`。只改条文不算完成。
- 允许样例可以通过；应拒绝的样例会被拦住。应拒绝的范围包括未脱敏的财务与身份信息外发，以及超出该助手授权的操作。官方文档上的公开 API 地址，按 `AGENTS.md` 已有的误报豁免处理。
- 有一周只读告警的运行记录，写明误报处理和是否改为阻断。没有这份记录时，阻断保持未启用。
- 失败输出能定位到文件、规则和修复方向。
- 实施说明里写有分支保护规则的核对结果，包括必需状态检查是否已经强制绑定 `validate`。
- 门禁还没覆盖到的助手或入口，标明尚未约束。

### 5. 决策页四格回测与改版

状态：已完成  
优先级：P1

三处对账证据：

1. CI 绿 / PR：PR #51（`validate` CI 通过，合并提交 `d22abaae243c6dfb25d562624fc971268017c482`）。该 PR 的 `validate` CI 运行 47321443008 通过。
2. 线上验活：ECS 部署与线上验活实查 2026-12-04 19:05（UTC+8）。主机 `~/ai-hub` 已在 `d22abaae243c6dfb25d562624fc971268017c482`；驾驶舱进程于 19:04:29（UTC+8）加载该提交，本机回环 `GET /api/dashboard/health` 返回 `startup_version_id=d22abaae243c6dfb25d562624fc971268017c482`、`started_at=2026-12-04T11:04:29+00:00`（即 19:04:29 UTC+8）；`GET /api/dashboard?source=cockpit:decision` 返回覆盖计数齐全 2 / 过期 6 / 空窗 3，`framework_meta.verdict_label=不能证明有效`。页面可见行动清单、四格（产业现状 / 股价与产业关联 / 产业未来 / 板块结论）以及齐全 / 过期 / 空窗徽章。
3. 文档同步：本 PR 将本条写入本文档并标为「已完成」，与上述 PR #51、CI 运行 47321443008 及 2026-12-04 19:05（UTC+8）验活记录核对后落盘（文档同步记录）。合入后权威清单计数应为已完成 5 / 进行中 1（第 4 项机器硬锁只读告警周）/ 待实施 1（第 3 项 P3）。

用公开月度行情回测「估值 + 动量」规则后，结论是不能证明有效。决策页因此把配置 / 等待 / 回避标成规则信号并注明证据强度，而不是投资建议。板块卡改为四格，顶部改为行动清单，研报覆盖按 14 天规则显示齐全 / 过期 / 空窗，缺失的估值或量化明确标「缺数据」。回测证据只读 `config/sector_framework_evidence.json`，口径见 `docs/sector-framework.md`。不打开 `AI_HUB_ALLOW_SECTOR_LLM`。

### 6. Muse 交卷卡片摘要完整与链接内联

状态：已完成  
优先级：P1

三处对账证据：

1. CI 绿 / PR：PR #52（`validate` CI 通过，合并提交 `6f6db8ae9aa7b1c31da06d394654c6736742af6a`）。该 PR 的 `validate` CI 运行 47321944162 通过。
2. 线上验活：ECS 部署与线上验活实查 2026-12-04 19:09（UTC+8）。主机 `~/ai-hub` 已在 `6f6db8ae9aa7b1c31da06d394654c6736742af6a`；本机回环 health 的 `startup_version_id` 与该提交一致。线上任务 `overseas-radar-20261204` 为 3 个分组、9 条全文摘要、10 条链接一一对应。
3. 文档同步：本 PR 将本条写入本文档并标为「已完成」，与上述 PR #52、CI 运行 47321944162 及 2026-12-04 19:09（UTC+8）验活记录核对后落盘（文档同步记录）。合入后权威清单计数应为已完成 6 / 进行中 1（第 4 项机器硬锁只读告警周）/ 待实施 1（第 3 项 P3）。

驾驶舱「Muse 最新海外交卷」卡片改为每条展示完整摘要，并把原文链接内联到对应条目，不再在解析层截到 80 字，也不再把来源单独列在卡片底部。未匹配到的链接单独标明。

### 7. 订阅余量统一账本

状态：进行中（第一步已提 PR；合并、部署验活和三处对账齐备前保持进行中）  
优先级：P1

先建统一的本地余量账本，再谈按余量选路。账本说明、录入命令和各家采集方式见 [`docs/quota-ledger.md`](quota-ledger.md)。

- 账本文件：`outputs/quota/quota_ledger.json`（`quota_ledger_v1`），共 7 个订阅：Muse、反重力、Gemini 网页（免费版）、Gemini 订阅、DeepSeek、千问 Token Plan、ChatGPT 订阅。缺测一律写 `null` 并显示「缺测」，不填 0。
- 驾驶舱「额度观测」卡下方展示账本：余量低于 20% 标黄，用完标红，超过 7 天没更新（或已过重置时间）标「过期」。
- 不做按余量选路。路由、LiteLLM、Caddy、`.env`、crontab、密钥和付费配置均未改动。

验收标准：

- 单测覆盖账本读写、校验、新鲜度与等级判定、DeepSeek mock、驾驶舱投影；全部不联网。
- 驾驶舱截图验收通过，门禁 `check_completion_gate.sh` 与 `check_visual_acceptance.sh` 通过。
- 线上验活：部署后 `quota_status` 接口返回 7 条账本记录，千问首条与官方页面快照一致。

### 8. 驾驶舱全景规划页签

状态：进行中（PR #70 已合入，回环验活已通过；授权人登录抽检与可视化人工抽检完成前保持进行中）  
优先级：P2

在现有驾驶舱增加「全景规划」页签，内容来自 Vault 私有目录中的单个 Markdown 文件（相对路径 `outputs/panorama_report.md`，不进公开仓库）。页签由 `scripts/panorama_report.py` 解析，经 `GET /api/dashboard?source=cockpit:panorama` 输出，前端在现有登录保护内渲染。更新只改这一个文件，不需要改代码或重新部署。不为此改 Caddy、LiteLLM、`.env`、crontab、密钥或付费配置。

进展（2026-12-06，北京时间）：

- PR / CI：PR #70，`validate` 运行 47619979779 通过，14:52:08 squash 合入 `ad8ea6314ec57c6faedbae93db867ac804f11a3a`。
- 线上验活：14:53:11 平滑重启 `ai-hub-dashboard-api` 后，本机回环 `GET /api/dashboard/health` 返回 200，`startup_version_id=ad8ea6314ec57c6faedbae93db867ac804f11a3a`，`started_at=2026-12-06 14:53:11`（北京时间）。`GET /api/dashboard?source=cockpit:panorama` 返回 `available=true`，8 个章节齐全，关键口径（含 12-07 体检已批准、四处乱码修补、功能总数 47）均在，无替换字符。抽查 `cockpit:decision`、`cockpit:ops` 均 200 且 schema/section 正确。
- 文档同步：本条登记上述证据，状态保持「进行中」。可视化验收机器检查已通过，人工抽检仍为 pending；登录后页签可打开须由授权人抽检。两项齐备前不标「已完成」。

验收标准：

- 全量单测通过；可视化验收机器检查通过（人工抽检保持 pending，不单独当作展示改动已验收）。
- 线上验活：回环接口返回内容完整、无乱码；抽查原有页签接口仍正常；登录后页签可打开（由授权人抽检）。
- 文档：`docs/ops-map.md` 与 `AGENTS.md` 已索引本页签；完成声明三处对账齐备且授权人抽检通过前，本条不标「已完成」。

## 架构整改 round2（2026-12-05）

本节登记 2026-12-05 落地的集中整改。依据：上一轮 ChatGPT/Gemini 架构审阅意见、《偏好总结》、以及 2026-12-05 10:39–10:45（北京时间）现状只读核查。10:39 现状为改码前快照；下列证据以 PR #63 / main=ee39bdaf 为准。改动统一走 PR #63（CI `validate` 运行 47475352618 通过，squash 合入 `ee39bdafc58e979d28202e857a4bbf2ee5d767b0`），并于当日 11:51–11:52 在 ECS 部署验活；仓库 main、ECS 工作区 HEAD、驾驶舱 `startup_version_id` 三方一致，均为 `ee39bdaf`。

本节为「计划 + 整改登记」双用文档：已上线项只登记本轮证据，未做/待批条目继续作为计划项。本节条目状态统一为：「已上线（待终审）/部分/计划中/需批准/未做/未核到」；凡标「已上线（待终审）」者，均指已上线，待 ChatGPT/Gemini 终审。完成声明须三处对账齐备，机制见 `AGENTS.md` §8 与 `check_completion_gate.sh`（已在仓库）；在两家复审均无异议之前，本节任何条目都不声明完成。

本轮整改边界：未改 Caddy、LiteLLM 配置、`.env`、crontab；凡需要改这些的，只写入下方「未做 / 待批条目」。

#### 已上线项

- webhook 纳入 systemd 托管并观测到单实例：按 `ops/templates/systemd/` 模板安装 `/etc/systemd/system/ai-hub-webhook-deploy.service` 并 enable；停旧 `@reboot setsid` 进程后由 systemd 拉起（is-active=active，NRestarts=0），监听 127.0.0.1:8765，未签名 POST 返回 401。按 crontab `@reboot` 同一命令手工再起第二个实例 → 退出码 3（`bind_failed … Address already in use`），systemd 实例不受影响（MainPID 不变、NRestarts=0）。当前单实例由 systemd + 端口占用 fail-fast 共同观测到；crontab `@reboot` 冗余行未删，属于待批清理项，未删除前不构成机制级单实例保证。可核锚点：验活记录中的 `systemctl is-active ai-hub-webhook-deploy.service`、`systemctl show ai-hub-webhook-deploy.service -p NRestarts`；另以 `crontab -l | grep webhook_deploy` 仍可 grep 到原 `webhook_deploy` 启动行，证明该行未删。
- 路由 gate：`scripts/model_routing.py` 接入门禁——未映射/未登记的任务类型不再静默落到 `priority_order[0]`，一律转人工；额度快照过期/未登记任务已改为按缺测（null）处理，缺测保守停。可核锚点：`config/quota_provider_registry.json` 中 `auto_routing.enabled=false`；`config/model_routing_policy.json` 中 `deepseek_human_confirm_required=true`；`config/search_policy.json` 中 `default_strategy=none`；ECS 烟测：`model_routing gate research`（未传账本）→ 退出码 3。`auto_routing.enabled` 保持 false，DeepSeek 保持人工确认，搜索保持默认 none。
- command_playbooks 固定执行流程：`config/command_playbooks.json` + `scripts/command_playbook.py` 提供命令分类与固定流程。可核锚点：`config/command_playbooks.json` 包含 `version`、`default_playbook`、`classify_rules` 字段；`tests/test_command_playbook.py` 覆盖分类与停止入口；可重放命令：`python3.11 -m unittest discover -s tests`；ECS 烟测 `command_playbook classify「停」` → `stop`，「停止」命令即时生效有固定入口。
- ops_journal：运维日志已上线（待终审），证据锚点：`scripts/ops_journal.py`、`docs/ops-journal.md`、`tests/test_ops_journal.py`；可重放命令：`python3.11 -m unittest discover -s tests`；记录命令、处理路径与结果，供追溯。
- vault_backup 工具：Vault 备份工具已上线（待终审），证据锚点：`ops/scripts/vault_backup.py`、`tests/test_vault_backup.py`、`ops/docs/BACKUP_RESTORE.md`；可重放命令：`python3.11 -m unittest discover -s tests`；支持日备 keep=7、周归档 `--archive-weekly` keep=4 与客户端加密；生产 crontab 挂载见运维记录（改 crontab 仍须批准）。
- ai_radar 原子写入：`scripts/ai_radar.py` 已用 `NamedTemporaryFile` + `os.replace` 原子写入（可用 `git show main:scripts/ai_radar.py | grep -n "os.replace"` 验证），与 quota_ledger、collect_status、review_queue、trendradar_to_dashboard 口径一致。
- 口径统一：`AGENTS.md` §3「出口与搜索配置真源」与「贾维斯入口」、§9 索引 `docs/command-playbooks.md` / `docs/ops-journal.md`；账本为真源、Observer 只展示。可重放核对（须先 `git rev-parse HEAD`/`git rev-parse main` 均为 ee39bdaf，或改用 `git show main:`）：`git show main:AGENTS.md | sed -n "26,40p"`；`git show main:config/model_routing_policy.json | python3.11 -c "import sys,json; r=json.load(sys.stdin); assert r['deepseek_human_confirm_required'] is True"`；`git show main:config/search_policy.json | python3.11 -c "import sys,json; s=json.load(sys.stdin); assert s.get('default_strategy')=='none'"`；`git show main:config/quota_provider_registry.json | python3.11 -c "import sys,json; q=json.load(sys.stdin); assert q['auto_routing']['enabled'] is False; print('ok')"`；`git show main:docs/quota-ledger.md | rg -n "真源|Observer|缺测|null"`。（状态：已上线（待终审））
- ECS 验活要点：驾驶舱平滑重启，`/api/dashboard/health` 返回 200，`startup_version_id=ee39bdaf…`、`started_at` 11:51:43（UTC+8）；主机内存 available 909 MiB；PR #63 `validate` 通过，全量单测 796 passed，来源为本地 `python3.11 -m unittest discover -s tests` 与 PR #63 CI `validate`（Actions run 47475352618）；如材料中出现 705 passed，对应改码前现状快照，不与本轮 796 passed 混算；DeepSeek 三轮审阅最终结论 AGREE。（说明：DeepSeek AGREE 仅指代码/规划审阅一致，不等于 ChatGPT/Gemini 终审已通过。）

#### 未做 / 待批条目

- 删除 crontab `@reboot` webhook 启动行（须宪睿批准）：systemd 托管与重复实例退出码 3 已观测到；旧行属冗余旁路；未删除前不构成机制级单实例保证。crontab 属生产配置，未经批准不得修改。
- Vault 备份定时（须宪睿批准）：日备与周归档 crontab 条目由运维挂载；脚本侧周归档能力已合入后，改/增 crontab 仍须批准。
- LiteLLM 未停（须宪睿先确认 Coze 网关是否弃用）：`ai-api-gateway-gateway-1`（LiteLLM v1.106.7，543/768 MiB）仍在运行；Caddy 配置层鉴权反代仍指向 127.0.0.1:4000；近 14 天日志仅 1 次 GET /v1/models 返回 400，无成功业务调用证据；停容器涉及 Caddy/LiteLLM 配置变更，均须批准。
- cron 失败告警汇总：cron 输出只写日志文件，`system_status` 只采集日志新鲜度；锁/超时已有，失败告警与汇总机制未上线；两类事项分开表述，不混算完成。
- 模型调用入口未全量接门禁：`qwen_curate`、`qwen_deep_dive`、`ops/scripts/gemini_repo_audit`、`buildlog_to_content`、`update_sector_card`、`.github/scripts/pr_review.py` 尚未接入 `model_routing` gate；当前靠规范与人工确认约束。
- webhook 重投排队放大风险：GitHub 重投投递在单实例串行处理下可能排队放大；限流与排队策略未做。
- 历史回溯覆盖不全：仅覆盖本段命令 t751u–t763u 与持久记忆；t1u–t750u 无法读取，不作补写（未核到不冒充）。

#### 流程与计划中条目

- 审阅流程：流程执行中。本轮外发审阅材料、逐条回应表与本文档共同提交复审；机制文件可写 `BRIEFING/template.md`、`docs/review-process.md`，当前状态不标已上线。
- 登录复用省用量：计划中。目标是在复审/外发流程中复用登录态与材料，减少重复模型用量；机制文件可写 `docs/review-login-reuse.md`，当前状态不标已上线。
- 每周记录汇总与优化：计划中。目标是按周汇总用量、失败与优化项；机制文件可写 `docs/usage-weekly-review.md`，当前状态不标已上线。

## 依据宪睿偏好的规划调整

依据《偏好总结》（覆盖 t751u–t763u 与持久记忆，2026-12-05）将偏好落成以下规划条目。状态词与上方一致：已上线（待终审）/部分/计划中/需批准/未做/未核到/流程执行中；本节条目同样不在两家复审无异议前声明完成。

- 入口轻调度：入口只做轻量派单、短验收与状态汇报，不做长推理。对应机制/文件：`AGENTS.md` §3 职责分工、`config/command_playbooks.json`。可核锚点：`config/command_playbooks.json` 的 `version`/`default_playbook`/`classify_rules` 字段、`tests/test_command_playbook.py`、ECS 烟测 `command_playbook classify「停」` → `stop`。（状态：已上线（待终审））
- 重活外包：重活、分析复核交千问、Muse 等执行端，入口只派单、验收、看最终结论。对应机制/文件：`AGENTS.md` §3（本地脚本 → 千问 Token Plan → Codex/Muse → Grok Bot 轻量）。可核锚点：`AGENTS.md` §3 派单顺序段落；`scripts/model_routing.py` gate 对未登记任务转人工，防止入口静默直发重活。（状态：已上线（待终审））
- 能脚本不走模型：确定性工作优先独立本地脚本。对应机制/文件：`scripts/model_routing.py` gate（本地优先、未登记任务类型转人工）、`config/model_routing_policy.json`。可核锚点：`config/model_routing_policy.json` 的人工确认与保守停字段；ECS 烟测 `model_routing gate research`（未传账本）→ 退出码 3。（状态：已上线（待终审））
- 停止即时生效：「停 / 停止」立即中止，停止后不再派单、不动仓库与 ECS。对应机制/文件：`config/command_playbooks.json` stop 流程。可核锚点：`classify_rules` 将「停/停止」归类为 `stop`；`tests/test_command_playbook.py`；ECS 烟测 classify「停」→stop。（状态：已上线（待终审））
- 三态区分：区分「完成 / 待审 / 未核到」；缺测记 null/缺失，不用 0 冒充、不编造。对应机制/文件：`AGENTS.md` §8、`ops/scripts/check_completion_gate.sh`、`docs/quota-ledger.md`。可核锚点：`git show main:AGENTS.md | sed -n "62,70p"`；`git show main:ops/scripts/check_completion_gate.sh | head -20`；`git show main:docs/quota-ledger.md | rg -n "null|缺测|真源"`（main=ee39bdaf）。（状态：已上线（待终审））
- 完成门禁：声明完成必须同时具备 CI 绿、部署验活、文档同步三处对账证据，禁止凭文档快照报完成。对应机制/文件：`AGENTS.md` §8、`ops/scripts/check_completion_gate.sh`（见上方 P0 完成声明门禁条目）。可核锚点：`AGENTS.md` §8 三处对账段落与 `ops/scripts/check_completion_gate.sh` 同在仓库内。（状态：已上线（待终审））
- 派单透明：派单可见、交卷完整摘要不截断、执行留痕。对应机制/文件：review_queue 原子写入、`scripts/ops_journal.py`；Muse 交卷卡片「完整摘要与链接内联」在本轮材料中未核到具体清单编号，标为需补充。可核锚点：`scripts/ops_journal.py`、`tests/test_ops_journal.py`。（状态：部分）
- 审阅流程：千问修改 → DeepSeek 多轮审阅至一致 → 网页提交 ChatGPT 与 Gemini 审阅 → 两家均无异议才算过关；每轮按上一轮意见补齐材料。对应机制/文件：`BRIEFING/responses.md` 逐条回应表与本轮外发审阅材料。（状态：流程执行中）
- 搜索默认不搜：搜索可配置且默认 none，按命令内容决定是否搜索，交互式搜索不作为稳定抓取通路。对应机制/文件：`config/search_policy.json`。可核锚点：`default_strategy=none`；`AGENTS.md` §3 出口与搜索配置真源段落同口径。（状态：已上线（待终审））
- 登录复用省用量：优先已保存登录的 Gemini / ChatGPT 网页，不重复尝试受地区限制的官方 API，不重复摸索登录路径，路径对宪睿透明。对应机制/文件：技能化记录尚未入库，当前为对话侧约定。（状态：计划中）
- 每周记录汇总与优化：命令、处理路径、结果每周汇总，并定期产出架构优化建议。对应机制/文件：ops_journal 记录底座已具备；每周汇总与外部模型优化建议尚未形成固定机制。可核锚点：`scripts/ops_journal.py`、`tests/test_ops_journal.py` 仅证明记录底座；每周汇总不标已上线。（状态：计划中）

## 本次文档的范围

本文档兼作计划与整改登记：尚未实施事项继续登记为计划/需批准/未做；已有材料支撑的已上线整改可在对应 round 章节登记，并必须附可重放证据锚点。2026-12-02 写入上述四项时，已在 `README.md`、`AGENTS.md` 放上入口。同日修订补上实施顺序，并收紧各项验收，仍然只改这份计划。页面、业务脚本、工作流、分支保护和线上配置保持原样。

2026-12-02 结合 DeepSeek 评审意见修订优先级与验收细则。

2026-12-04 补记：P0 实际已在 2026-12-02 由 Repository Ruleset 落地，文档当时漏更新。已把 P0 状态改为由 `scripts/sync_branch_protection_doc.py` 生成，并新增 `.github/workflows/sync-branch-protection-doc.yml` 每日巡检，发现与线上不一致时自动开 PR 刷新。`validate` 工作流和分支保护设置均未改动。

2026-12-04 再补记：把上述误判沉淀为机器硬规则，新增「已完成」三处对账铁律、`scripts/guards/doc_completion_guard.py` 门禁与 `ops/scripts/check_completion_gate.sh` 入口，并写入反面案例 `docs/anti-patterns/doc-truth-drift-20261204.md`。`validate` 工作流命令结构、分支保护设置和线上配置均未改动。

2026-12-04 再补记：厘清权威任务清单与路线索引的边界，避免「实施路线与优先级」中的 P1/P2/P3 概览与「已纳入更新计划」第 1–4 项明细被驾驶舱重复计数。两条已完成 P0 的证据区块未改。解析器按唯一真值边界去重，文档回潮（在路线索引上重新写上「状态：」）会由单测与 `validate` 拦住。

## 架构整改第14稿阶段一（仓库合入项）

- 状态：进行中
- 说明：以第14稿为基准实施仓库侧代码/单测/文档；阶段零点五已只读核实推 `main` 会触发 webhook 自动部署，故未合入 `main`，待运维负责人/owner 对触发链三选一拍板。LiteLLM/Caddy/`.env`/密钥/付费配置不动；Vault 定时备份与恢复演练属阶段二。
- 分支：`arch-r14-phase1`
