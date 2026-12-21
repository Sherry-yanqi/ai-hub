# AGENTS.md — `ai-hub` 个人 OS 中枢与统一驾驶舱规范

> 本文件供 ChatGPT Codex、Muse 及所有自动化 Agent 读取。修改本仓库或执行自动化任务前必须严格遵守以下定位、隐私红线与验收门禁。

## 1. 仓库定位与架构边界（Hub-and-Spoke）
- **核心定位**：个人全场景决策中枢（AI 工程雷达 + 个人记账与消费参谋 + 多域统一驾驶舱 + Webhook 自动部署总线 + 离线门禁与技能库 + 基础设施运维模板）。
- **允许放入本仓库的内容**：
  - 轻量级情报采集、千问清洗与状态探针脚本（`scripts/`）
  - 离线结构校验、防幻觉守卫与测试套件（`scripts/guards/`、`tests/`）
  - 标准化可复用 Agent 技能文档（`skills/`）
  - 脱敏运维模板、健康检查脚本与操作手册（`ops/`、`.github/`）
  - 单文件零内嵌数据驾驶舱（`dashboard.html`）与轻量 Webhook/API 服务（`scripts/webhook_deploy.py`）
  - 轻量级个人模块（如个人记账与消费前参谋）
- **严禁放入本仓库的内容（负面清单）**：
  - 严禁把重型量化回测引擎或跨平台浏览器爬虫塞入本仓库（它们必须留在 `investment-research-system`、`social-media-radar` 等独立业务库，仅通过 JSON 契约对接）。
  - 严禁引入重型 Web 框架（Django/React 编译链）或重型数据库（MySQL/PostgreSQL）；坚持 Python 标准库 + SQLite + 单文件 HTML。

## 2. 隐私红线与物理隔离
- **物理隔离**：所有私有数据、运行日志与密钥统一存放在宿主机 `<VAULT_DIR>/`，严禁进 Git 仓库；`dashboard.html` 必须保持零静态业务数据内嵌。
- **数据外发红线**：
  - 雇主/公司内部资料严禁交给任何外部 AI 模型，仅允许本地离线脚本处理。
  - 未脱敏个人财务账单、银行卡号（含尾号）、证件号、余额、订单号、保单及伴侣档案严禁外发外部模型。
  - 密钥与凭证只引用位置（`vault/.env`），不打印、不进聊天、不进代码；登录授权走官方交互流程。
  - **误报豁免**：仅引用官方文档公开 API 端点 URL（如 `https://generativelanguage.googleapis.com/...` 等不含密钥、Token 或私有数据的公开地址）不属于密钥泄露或未授权外发，审核应予放行。

## 3. 模型出口与预算熔断规范
- **职责分工**：
  - 采集、去重、统计、格式转换与校验：本地确定性 Python 脚本优先。
  - 公开或彻底脱敏的重型调研与归纳：百炼千问（Token Plan）优先。
  - 用户拍板裁决；Gemini 总指挥；Grok 与 Codex 属执行层，按授权在特性分支提交 PR，禁止直推 `main` 或自行上线；Muse 只读监督，不写仓库、不执行生产动作。
- **交付总线**：旧 ECS/outbox 总线已停用，现行交付总线为 Gmail；不得恢复旧轮询交付路径。
- **预算与异常处理**：遇额度未知、预算耗尽或限流时保守暂停，不自动付费、不自动升级、不擅自切换未授权模型；未知用量必须记为 `null`/缺测，严禁用 `0` 冒充。
- **出口与搜索配置真源**：`config/model_routing_policy.json`（经 `scripts/model_routing.py` gate 读取，决策 proceed/stop/ask_human）、`config/search_policy.json`（默认 `none`，不搜索）、`config/quota_provider_registry.json`（`auto_routing.enabled=false`，无静默自动切流）、`config/command_playbooks.json`（固定执行流程与失败处理）。Token Plan 用完改走 DeepSeek 必须人工确认；账本（Ledger）是登记与对账真源，观测面板（Observer）只做驾驶舱展示、不参与门禁判定。

## 4. 标准化技能库索引（`skills/`）
执行对应任务前必须先读取技能说明并严格遵循其边界：
- `skills/github-create-private-repo/SKILL.md`：新建独立业务仓库（如 `social-media-radar`）时的官方查重、默认 `--private` 建仓与只读核验规范（严禁自动删除仓库）。
- `skills/task-evidence-acceptance/SKILL.md`：多步任务边界定义、交付证据清单（输入版本、实际动作、结果位置、检查结果、未确认项、`usage`）与“两正一反（陷阱）”验收规范。
- `skills/muse-last30days-research/SKILL.md`：Muse 按需复用 `last30days-skill` v4.8.1 做近 30 天公开舆情抓取；强制本地排序，产物经 `ops/scripts/pack_muse_handoff.py` 打成 `muse_inbox_v1` 放入交接仓 `handoff/`，不直写生产看板。

## 5. 统一数据总线 JSON 契约
外部独立业务库运行完毕后，将结果写入 `<VAULT_DIR>/outputs/`（并同步至运行时挂载的 `outputs/`），驾驶舱自动渲染：
- `curated_candidates.json`：AI 工程雷达深度拆解结果
- `quant_signals.json`：量化投研信号（`MA10趋势 + 动量 + 估值护栏`）
- `media_opportunities.json`：自媒体选题钩子与兼职商机雷达
- `trend_radar.json`：热榜雷达（`trend_radar_v1`，TrendRadar 经 ECS 本机 newsnow 纯关键词增量抓取，由 `ops/scripts/trendradar_to_dashboard.py` 原子写入；关键词表 `config/trend_radar_keywords.json`）
- `roadmap_tasks.json`：个人 OS 演进任务路线图
- `system_status.json`：全任务健康状态、产物新鲜度与 ECS 资源探针数据
- `panorama_report.md`：「全景规划」页签的单一事实源（私有 Markdown，不进仓库；由 `scripts/panorama_report.py` 解析并经 `cockpit:panorama` 渲染，更新只改这个文件）
- `ticket_register.json` 与 `redacted_briefings.json`：「指挥官简报」页签的优先数据源（本地工单登记与脱敏简报，经 `cockpit:commander` 渲染）。登记 JSON 缺失时可回退相对指挥官底座（`COMMANDER_BASE_REL` / `commander-base` / `outputs/commander-base`），约定见 [`docs/commander-data-root.md`](docs/commander-data-root.md)。操作地图、升级计划、队列统计、报错摘要仅在已纳入且经审定时展示；未审定简报正文不进 inclusions。页签不直接读取原始地图、计划、队列或日志，未纳入记缺测。`human_check` 保持未完成
- `overseas_queue_snapshot.json`：决策页海外情报五分项只读快照（schema `overseas_queue_snapshot_v1`，决策键 `overseas_queue`，与 Muse 交卷 `overseas` 分开）。无快照且目录缺失或无法区分时记未核到/缺测，不得填 0，也不得用页头待审或 Muse 交卷数代替

## 6. 离线门禁与 PR 测试要求
- **带 `runner:codex` 标签的 Issue**：Codex 必须先读工单全文，只改工单范围内的文件。提交前必须跑完全量 `python3 -m pytest`、`python3 -m unittest discover -s tests -v` 和 `bash ops/scripts/validate-repository.sh`，全部通过后仅提交 Draft PR，严禁自动合并。
- Draft PR 描述必须明确关联原 Issue（如 `Refs #123`），列出改动摘要、文件清单、测试命令与完整通过结果，并填写仓库 PR 模板的全部区块。
- 离线校验（`scripts/guards/`）覆盖路径白名单、工具白名单与参数完整性，防止路径穿越与符号链接逃逸；结构校验通过不等于生产权限已开通，历史批准不可重放。
- 机器硬锁门禁（`scripts/guards/hard_lock_gate.py`，含外发扫描与跨助手权限边界）已接入 `ops/scripts/validate-repository.sh`：当前为只读告警，不拦住合并；一周观察与尚未覆盖的入口见 [`docs/hard-lock-alert-week.md`](docs/hard-lock-alert-week.md)。离线通过不等于生产权限已开通。
- 任何 PR 提交前必须确保 `python3 -m unittest discover -s tests -v` 全部通过。
- 完成声明门禁（`scripts/guards/doc_completion_guard.py`，入口 `bash ops/scripts/check_completion_gate.sh`）已接入 `ops/scripts/validate-repository.sh`，随 `validate` 必需检查运行：`docs/system-upgrade-plan.md` 里标为「已完成」的条目缺 PR 号、CI 通过说明、线上验活记录或文档同步记录时，构建失败并阻断合并。
- 前端展示改动的可视化验收：改了 `dashboard.html`、`dashboard-legacy.html` 或 `tests/fixtures/visual-acceptance/` 后，在声明该次展示改动已验收之前必须运行 `python3 ops/scripts/visual_accept.py`（实现见 `scripts/visual_acceptance.py`），提交当次真实截图和验收记录。门禁入口 `bash ops/scripts/check_visual_acceptance.sh` 已接入 `ops/scripts/validate-repository.sh`：记录与当前页面/夹具哈希不一致、机器检查未通过、关键点击未发生或截图缺失时阻断。截图验收与代码单测各记各的结果。没有人看过的截图，不单独当作已验收；抽检结论须写在记录的 `human_review` 字段。说明见 [`docs/visual-acceptance/README.md`](docs/visual-acceptance/README.md)。

## 7. 基础设施与运维安全红线（`ops/`）
- **小规格主机约束**：ECS 为 2 vCPU / 1.8 GiB 内存配置，任何新容器必须设置内存与 CPU 上限；临时测试环境用完即清理，部署前须确认可用内存与磁盘余量。
- **网络与服务隔离**：所有后端端口一律绑定回环地址 `127.0.0.1`（禁止 `0.0.0.0` 暴露内部端口），保持 Caddy 管理接口隔离；量化系统与中枢使用独立目录，防止发布时误重启 Caddy、SSH 或代理进程。
- **数据保护与最小权限**：发布脚本绝不覆盖生产环境 SQLite / Parquet 文件；SQLite 备份须使用在线备份并校验；Bot / 助手仅限仓库只读与提 PR 草案权限，严禁授予服务器 SSH 私钥、云管理员凭据或免审合并权限。
- **配置模板目录**：`ops/templates/` 仅存放 `.example` 脱敏示例，真实环境变量统一保存在 `<VAULT_DIR>/`，推送前可运行 `bash ops/scripts/validate-repository.sh` 复核。

## 8. 执行底线、防幻觉与纠错四级漏斗
- **先查状态再动手**：修改前先读取真实文件与当前工作区状态，保留未提交内容；不编造文件内容、接口状态、测试结果或完成证据，不确定时明确标为未知。
- **完成声明三处对账（硬规则）**：任何任务或条目在被口头或书面声明「已完成」之前，必须同时具备 ① CI 绿 / PR 证据（明确 PR 号，且 `validate` 通过）、② 部署 / 线上验活证据（实时 API、规则集或服务的验活记录与实查时间）、③ 文档同步证据（文档与实时状态源核对并落盘），缺一不可；禁止仅凭文档、历史快照或旧接口摘要报完成，文档只是待核对的线索，不是真值。声明前必须运行 `bash ops/scripts/check_completion_gate.sh --task <关键词> --pr <PR号> --verify-record <验活记录>`，非零退出就不得声明。反面案例见 [`docs/anti-patterns/doc-truth-drift-20261204.md`](docs/anti-patterns/doc-truth-drift-20261204.md)。
- **最小聚焦与验收分离**：每次改动保持最小、聚焦，不擅自扩大范围；交付时必须区分「机器验证结果（命令、退出码、用例数）」与「人工业务验收结论（未确认标为待验收）」。
- **纠错四级漏斗（防规则膨胀）**：
  1. 优先固化为确定性脚本或单元测试门禁；
  2. 一次性的临时偏好直接丢弃，不写入长期规则；
  3. 单项目专属问题沉淀进对应仓库的 `AGENTS.md`；
  4. 跨项目复现至少两次的通用方法才提炼进 `skills/`，且常驻核心技能总数不超过 10 个。

## 9. 系统更新计划与操作地图
- 已排期、尚未实施的事项写在 [`docs/system-upgrade-plan.md`](docs/system-upgrade-plan.md)。
- 该文件里的条目，在单独落地并通过各自验收标准之前，不构成现行规则。
- 跨模块定位先查 [`docs/ops-map.md`](docs/ops-map.md)。地图只索引路径、入口和禁止项，不复制操作步骤，也不新增生产、部署或外发权限；详细步骤仍以本文件、`ops/docs/` 和脚本入口为准。
- 固定执行流程、失败降级与新问题兜底见 [`docs/command-playbooks.md`](docs/command-playbooks.md)。
- 全程运维记录（只存本机、不进公开仓）与周汇总见 [`docs/ops-journal.md`](docs/ops-journal.md)。
