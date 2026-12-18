# 系统操作地图（Feature / Ops Map）

记录日期：2026-12-04（2026-12-06 补充全景规划页签；2026-12-07 补充运维入口、指挥官简报、工单底座回退与海外五分项）  
适用范围：`Sherry-yanqi/ai-hub`  
本图只做索引：写路径、入口和禁止项，不复制源码或操作步骤。细节留在现有手册和脚本里。本地图不新增生产、部署或外发权限。

标注约定：

- **仓库路径**：相对仓库根目录，由 CI 校验脚本 `scripts/guards/ops_map_paths.py` 核对其是否真实存在。
- **机器路径**：宿主机或运行时位置，与仓库路径分开标注。本轮实施未登录主机复核的，一律写明「未知」，并给出复核到期日；到期仍未核实的，继续标为未知。
- **接口 / 入口**：调用方式或命令入口，不是仓库文件，不参与路径存在性校验。

## 1. 驾驶舱页签、卡片与接口

页面、只读服务和板块注册是跨模块时的第一定位点。页签数据由 `cockpit:*` 源组装，经同一只读接口输出。

### 页面与只读服务

- 仓库路径：`dashboard.html`、`dashboard-legacy.html`、`scripts/dashboard_api.py`、`scripts/cockpit_v2.py`、`config/dashboard_modules.json`
- 接口：默认只读服务 `python3 scripts/dashboard_api.py`（约定监听 `127.0.0.1:8766`，启动说明见 [`README.md`](../README.md)）
- 接口：`GET /api/dashboard?source=cockpit:<section>`，其中 `<section>` 为 `overview`、`decision`、`tasks`、`architecture`、`ops`
- 接口：`GET /api/dashboard/health`
- 禁止项：页面保持零静态业务数据内嵌；不要把 Vault 目录或原始日志单独公开。沿用现有访问控制，详见 [`README.md`](../README.md) 与 [`AGENTS.md`](../AGENTS.md)。

### 业务决策页签

- 仓库路径：`dashboard.html`、`scripts/cockpit_v2.py`、`scripts/overseas_queue_blocks.py`、`tests/test_overseas_queue_blocks.py`、`config/dashboard_modules.json`、`config/sector_framework_evidence.json`、`docs/sector-framework.md`、`docs/commander-data-root.md`
- 接口：`GET /api/dashboard?source=cockpit:decision`
- 对应卡片（数据源为运行时产物，属机器路径，不在仓库内）：量化信号、11 板块状态卡、海外前沿雷达、海外情报五分项、热榜雷达、待审队列与 Muse 待审。运行时约定见第 3 节与 [`docs/commander-data-root.md`](commander-data-root.md)。
- 海外情报五分项是只读决策键 `overseas_queue`，与 Muse 交卷 `overseas` 分开。目录缺失或无法区分时记未核到/缺测，不得填 0，也不得用页头待审徽章或 Muse 交卷数代替。
- 板块注册表仍在 `config/dashboard_modules.json`，用于原生模块与数据源声明；新版四页签以 `cockpit_v2.py` 为准。
- 决策页板块卡为四格（产业现状 / 股价与产业关联 / 产业未来 / 板块结论）；顶部为行动清单。研报覆盖按最近研报日期是否在 14 天内显示「齐全 / 过期 / 空窗」。配置 / 等待 / 回避只表示规则信号，方法说明与回测口径见 [`docs/sector-framework.md`](sector-framework.md)。
- 禁止项：不要把「已消化入库」或「交卷已处理」显示成已经齐备；估值、量化、MA10 或动量缺失须标「缺数据」，不得留空；空窗按板块分句判断，不得用交卷前 400 字把整篇报空连带标到其他板块；不要打开 `AI_HUB_ALLOW_SECTOR_LLM`，也不要在接口里重算回测。

### 任务与进展页签

- 仓库路径：`dashboard.html`、`scripts/cockpit_v2.py`、`docs/system-upgrade-plan.md`、`scripts/work_ledger.py`
- 接口：`GET /api/dashboard?source=cockpit:tasks`
- 对应内容：升级计划权威清单、已合并 / 进行中的 PR、工作账本部署流水、Muse 收发件箱任务流。解析规则见 `scripts/cockpit_v2.py` 与 `scripts/guards/upgrade_plan_inventory.py`，不要再把 `outputs/roadmap_tasks.json` 当作计划真值。

### 系统架构页签

- 仓库路径：`dashboard.html`、`scripts/cockpit_v2.py`、`docs/ops-map.md`
- 接口：`GET /api/dashboard?source=cockpit:architecture`
- 页面入口：架构页提供指向本文件的链接（相对路径 `./docs/ops-map.md`），不把整份地图原文堆进页面。
- 旧档案 `context/my_architecture.md` 已不再作为主展示；该路径若未在本仓库出现，不要当作现行入口。

### 服务器与运维页签

- 仓库路径：`dashboard.html`、`scripts/cockpit_v2.py`、`ops/scripts/vault_backup.py`
- 接口：`GET /api/dashboard?source=cockpit:ops`
- 对应卡片：运维页面入口（日备最近成功时间、周归档最近时间、硬锁告警摘要、额度观测）、主机资源、核心服务状态灯、产物新鲜度、证书提醒、空壳数据源折叠区。探活命令写在 `scripts/cockpit_v2.py`，本图不重复步骤。
- 运维入口只展示读到的时间或告警摘要。读不到记缺测，不编造时间或次数。额度块只保留「已核到 / 缺测 / 观测时点」，不请求、不渲染、不保存余量数字；「已核到」只表示观测证据，不是正式验收。硬锁告警不等于已经阻断。这些入口不能代替人工登录核看。

### 全景规划页签（私有 Markdown 单文件）

- 仓库路径：`dashboard.html`、`scripts/panorama_report.py`、`scripts/cockpit_v2.py`、`tests/test_panorama_report.py`、`tests/fixtures/visual-acceptance/panorama.json`
- 接口：`GET /api/dashboard?source=cockpit:panorama`
- 内容来源（单一事实源）：Vault 里的一个 Markdown 文件 `outputs/panorama_report.md`（机器路径：`/home/lixianrui/vault/outputs/panorama_report.md`）。页签只读取并渲染它，更新该文件即可刷新页面，不需要改代码或重新部署；本页每次请求重新读取文件。
- 更新方式：用现有私有推送通路（ssh 到 ECS）把新文件覆盖到上述机器路径；覆盖前保留上一版副本。每周功能全览更新也只改这一个文件。
- 禁止项：报告正文不进公开仓库（仓库仅放解析代码和与真实报告无关的合成样例夹具，`outputs` 已在 `.gitignore`）；正文里不写 IP、令牌、主机名、本机绝对路径、雇主内部数据；接口输出仍经 `cockpit_v2` 的脱敏检查；不为此页签改 Caddy、LiteLLM、`.env`、crontab、密钥或付费配置。

### 指挥官简报页签

- 仓库路径：`dashboard.html`、`scripts/commander_briefing.py`、`scripts/project_commander_register.py`、`scripts/cockpit_v2.py`、`tests/test_commander_briefing.py`、`tests/fixtures/visual-acceptance/commander.json`、`docs/commander-data-root.md`
- 接口：`GET /api/dashboard?source=cockpit:commander`（沿用现有驾驶舱登录，不另开公开路由）
- 入口：`python3 scripts/project_commander_register.py`（离线投影，不重启服务）
- 数据源优先两份本地材料：`outputs/ticket_register.json`（工单登记，schema `ticket_register_v1`）和 `outputs/redacted_briefings.json`（脱敏简报，schema `redacted_briefings_v1`）。登记 JSON 缺失时可回退相对指挥官底座（`COMMANDER_BASE_REL` / `commander-base` / `outputs/commander-base`）。发现顺序见 [`docs/commander-data-root.md`](commander-data-root.md)。操作地图、升级计划、队列统计、报错摘要仅在已纳入材料且 `reviewed` 为真时展示；未审定简报正文不进入 inclusions。页签不直接读取 `docs/ops-map.md`、`docs/system-upgrade-plan.md`、队列或日志。未纳入的记缺测。
- 简报条目须同时标 `script_redacted=true` 与 `human_reviewed=true`，输出前仍再跑脚本脱敏。人工登录核看由页面固定标为未完成，接口不能改成已完成。
- 禁止项：不改 Caddy、LiteLLM、`.env`、crontab、密钥、付费配置或硬锁开关；不把余量数字、密钥、绝对路径或雇主内部资料写进该页。

### 其他仍在用的驾驶舱接口

细节与鉴权边界见 [`README.md`](../README.md) 和 [`docs/muse-outbox.md`](muse-outbox.md)，此处只列入口名称：

- 接口：`POST /api/sector-report`（板块研报入库，令牌与模型开关按手册）
- 接口：`GET /api/muse/outbox`、`POST /api/muse/outbox`、`POST /api/muse/ack`、`POST /api/muse/inbox`
- 接口：`POST /api/quota-refresh`、`POST /api/repo-deep-dive`
- 禁止项：地图不发放这些接口的写令牌或生产调用权限。

## 2. 日常高频任务入口

只列入口。完整参数、验收和禁止事项以链接手册为准，不要在本图展开操作步骤。

### 提交前校验

- 仓库路径：`ops/scripts/validate-repository.sh`、`scripts/guards/doc_completion_guard.py`、`ops/scripts/check_completion_gate.sh`、`scripts/guards/upgrade_plan_inventory.py`、`scripts/guards/ops_map_paths.py`、`.github/workflows/validate.yml`
- 入口：`python3 -m unittest discover -s tests -v`
- 入口：`bash ops/scripts/validate-repository.sh`
- 入口：声明「已完成」前先跑 `bash ops/scripts/check_completion_gate.sh`（规则见 [`AGENTS.md`](../AGENTS.md) 第 6、8 节）

### 启动驾驶舱只读服务

- 仓库路径：`scripts/dashboard_api.py`、`ops/scripts/health-check.sh`
- 入口：`python3 scripts/dashboard_api.py`
- 入口：`bash ops/scripts/health-check.sh http://127.0.0.1:8766 /api/dashboard/health`（也可用 `curl` 访问同一健康检查接口，说明见 [`README.md`](../README.md)）

### 板块卡与待审队列

- 仓库路径：`ops/scripts/update_sector_card.py`、`ops/scripts/update_sector_quant.py`、`ops/scripts/review_queue.py`、`ops/docs/INBOX.md`、`config/sector_framework_evidence.json`
- 入口：`python3 ops/scripts/update_sector_card.py`
- 入口：`python3 ops/scripts/review_queue.py`
- 机器路径（约定，运行状态：未知，复核到期日 2026-12-11）：`/home/lixianrui/vault/outputs/sector_cards.json`、`/home/lixianrui/vault/inbox/review`

### Muse 交接与收发件

- 仓库路径：`ops/scripts/pack_muse_handoff.py`、`ops/scripts/inbox_muse_pull.py`、`scripts/muse_outbox.py`、`scripts/muse_inbox.py`、`docs/muse-outbox.md`、`ops/docs/INBOX.md`、`skills/muse-last30days-research/SKILL.md`
- 入口：`python3 ops/scripts/pack_muse_handoff.py`
- 入口：`python3 ops/scripts/inbox_muse_pull.py`
- 抓 X 前置检查使用云电脑私有机器路径 `/workspace/jarvis-gmail-bus/LESSONS.md`（仓外，存在性未知，复核到期日 2026-12-23）。
- 错题本硬上限 30–50 行，严禁含密钥或个人身份信息（PII）。规则脚本化后即删除对应条目，绝不提交进公开仓。
- 机器路径（约定，运行状态：未知，复核到期日 2026-12-11）：`/home/lixianrui/vault/inbox/muse`、`<VAULT_DIR>/muse/outbox.json`
- 调度状态：主机 `.cache` 为空，crontab 无 `inbox_muse_pull.py` 行，主机实际在用的交接仓地址未核到。不得把公开仓 `Sherry-yanqi/muse-handoff` 写成主机已在拉取的交接仓。

### 热榜雷达

- 仓库路径：`ops/scripts/trendradar_to_dashboard.py`、`ops/scripts/trendradar_to_muse_inbox.py`、`config/trend_radar_keywords.json`
- 入口：`python3 ops/scripts/trendradar_to_dashboard.py`
- 入口：`python3 ops/scripts/trendradar_to_muse_inbox.py`
- 机器路径（2026-12-04 23:42–23:45 北京时间只读见到）：`/home/lixianrui/vault/outputs/trend_radar.json`（正在更新，mtime 2026-12-04 23:40:07 北京时间）
- 本机 newsnow 容器名、监听地址与定时任务 crontab 行（2026-12-04 23:42–23:45 北京时间只读见到）：容器名 `newsnow-local`，监听 `127.0.0.1:4444`，状态 running；crontab 行为 `10,40 * * * * /bin/bash /home/lixianrui/trendradar-hotlist/run.sh >/dev/null 2>&1`。不建议、不执行 crontab 修改。

### 个人记账（官方导出对账）

- 仓库路径：`scripts/bookkeeping/`、`scripts/bookkeeping/official_import.py`、`scripts/bookkeeping/reconcile.py`、`scripts/bookkeeping/sanitize.py`、`scripts/bookkeeping/__main__.py`、`docs/bookkeeping-official-import.md`、`tests/test_bookkeeping_official_import.py`、`tests/fixtures/bookkeeping/wechat_official_sample.csv`、`tests/fixtures/bookkeeping/generic_sanitized.csv`
- 入口：ECS 上使用仓库 `.venv/bin/python` 或 `python3.11 -m scripts.bookkeeping --source wechat --input <导出文件> --ledger <账本路径> --window-minutes <正整数>`。不要用系统默认 `python3`（当前为 3.6，会失败）。
- 机器路径（约定，运行状态：未知，复核到期日 2026-12-18）：`/home/lixianrui/vault/ledger/personal_official.jsonl`
- 禁止项：不做截图、OCR 或存图；支付宝个人导出在官方帮助页核实前不得作为 official 来源；私人账单、卡号、证件号、余额、订单号不得进入本仓库或外发外部模型；不改 crontab、Caddy、LiteLLM、`.env`、密钥和付费配置。说明见 [`docs/bookkeeping-official-import.md`](bookkeeping-official-import.md)。

### 状态采集、账本与周账单

- 仓库路径：`scripts/collect_status.py`、`scripts/work_ledger.py`、`scripts/weekly_billing_snapshot.py`、`scripts/quota_observer.py`
- 入口：`python3 scripts/collect_status.py`
- 入口：`python3 scripts/weekly_billing_snapshot.py`
- 机器路径（约定，运行状态：未知，复核到期日 2026-12-11）：`/home/lixianrui/vault/outputs/`、`/home/lixianrui/vault/ledger/work_ledger.sqlite`
- 工作账本默认关闭，开启条件见 [`README.md`](../README.md)，不在本图复述。

### AI 工程雷达（ai_radar）

- 仓库路径：`scripts/ai_radar.py`
- 入口：`python3 scripts/ai_radar.py`（支持 `--sources`、`--top`、`--queries`、`--days`、`--summarize-cmd`、`--dry-run`、`--out`、`--archive-out`）
- 机器路径（2026-12-04 23:42–23:45 北京时间只读见到）：主机 cron 输出到 `/home/lixianrui/ai-hub/outputs/latest_report.md` 与 `/home/lixianrui/ai-hub/archives/latest_candidates.json`，日志追加到 `/home/lixianrui/ai-hub/logs/cron_radar.log`。不要写成写入 `vault/outputs/curated_candidates.json`。
- 调度状态：有主机 crontab 衔接，每周一 08:00（北京时间）。cron 覆盖了 `--days 8` 和两个输出路径，未覆盖 `--queries`；默认查询词仍写死在脚本常量 `DEFAULT_QUERIES`，没有独立 JSON 配置文件。
- 禁止项：不得将默认查询词描述为「已有配置表」。交互式搜索不能当稳定抓取通路。

### 千问策展（qwen_curate）

- 仓库路径：`scripts/qwen_curate.py`
- 入口：`python3 scripts/qwen_curate.py`（仅支持 `--no-dedup`，输入输出路径与模型主要来自脚本常量及环境变量，参数化程度低）
- 调度状态：无人值守 crontab 已于 2026-12-02 禁用，当前 crontab 无对应执行行。

### arXiv 学术采集（fetch_arxiv）

- 仓库路径：`ops/scripts/fetch_arxiv.py`
- 入口：`python3 ops/scripts/fetch_arxiv.py`（支持 `--categories`、`--days`、`--max-results`、`--dry-run`）
- 调度状态：本次只读 crontab 未见该脚本的执行行。

### 海外 AI × 个人实战选题（buildlog_to_content）

- 仓库路径：`ops/scripts/buildlog_to_content.py`
- 预览：`python3 ops/scripts/buildlog_to_content.py --dry-run`（支持 `--days`、`--frontier-dir`；默认过去 7 个本地日历日，含今天）。素材为近期修改的 frontier Markdown、两库 Git 提交摘要和按日期筛选的 `docs/build-log.md`；可选目录缺失时继续。
- 正式运行：`python3 ops/scripts/buildlog_to_content.py`。仅终端手动运行，核对屏幕上的脱敏素材和预算后输入 `YES`；禁止挂 crontab。基础脱敏不替代人工核对，只允许公开或彻底脱敏的素材，不得外发雇主资料。
- 千问凭据优先读环境中的 `DASHSCOPE_API_KEY`，否则读 Vault 的 `.env`；可用 `QWEN_BASE_URL`、`QWEN_MODEL` 覆盖兼容端点和模型。保留现有出站检查和模型门禁。
- 草稿：`outputs/content_drafts/weekly_xhs_topics_YYYY-MM-DD.md` 和 `outputs/content_drafts/latest_drafts.md`；不自动发布，原文和截图需人工核对。

### 余量账本（quota_ledger）

- 仓库路径：`scripts/quota_ledger.py`、`docs/quota-ledger.md`、`config/quota_provider_registry.json`
- 路由策略配置：`config/model_routing_policy.json`（须显式调用 `scripts/model_routing.py` 读取，不因文件存在而改变 cron 行为）
- 路由 CLI：`python3.11 scripts/model_routing.py --task-type <类型> [--human-confirm-deepseek]`
- 入口：`python3.11 scripts/quota_ledger.py`（系统 `python3` 为 3.6 时请用 3.11）
- 机器路径（2026-12-04 23:42–23:45 北京时间只读见到）：`/home/lixianrui/vault/outputs/quota/quota_ledger.json`（存在且可读，schema `quota_ledger_v1`，共 7 条；本次只读见到仅 `qwen_token_plan` 有观测，其余缺测；observer 6 条均为 unconfigured）
- 调度状态：文件在，本次只读 crontab 未见对应行。
- 角色定位：账本为登记与对账源，observer 为驾驶舱展示；优先级语义与清单对齐见 docs/quota-ledger.md。
- 人工确认约束：Token Plan 用完切 DeepSeek 必须仍走人工确认参数；不得做成静默自动切换。
- 禁止项：不得抄录额度百分比等易过期的观测数字。策略配置已落地，但静默自动切流仍禁用；不得把「已自动切流」写成已上线。切 DeepSeek 须人工确认。

### 搜索策略（search_policy）

- 仓库路径：`scripts/search_policy.py`、`config/search_policy.json`
- 入口：`python3.11 scripts/search_policy.py --command "..."`（主机系统 `python3` 为 3.6，本模块需 3.11+；与账本/驾驶舱一致）
- 默认策略：`none`（不搜索）。未命中规则默认不搜索。
- 调度状态：无 cron 绑定；仅显式调用时生效。
- 禁止项：不要把交互式 `--enable-search` 写成稳定抓取通路。搜索必须能明确选择「不搜索」。

### 深度调研（qwen_deep_dive）

- 仓库路径：`scripts/qwen_deep_dive.py`
- 入口：该文件无 argparse、无 `main()`，不是可独立执行的抓取 CLI；由 `scripts/dashboard_api.py` 在请求体 `trigger` 为 `operator_click` 时调用 `interactive_deep_dive()`；其他触发会被拒绝。
- 调度状态：仓内文件存在，本次只读 crontab 未见对应行。

### 固定执行流程（command_playbook）

- 仓库路径：`scripts/command_playbook.py`、`config/command_playbooks.json`、`docs/command-playbooks.md`
- 入口：`python3.11 scripts/command_playbook.py classify "<命令原文>"`（参数以脚本 `--help` 为准）
- 调度状态：按需调用；无 cron 绑定。
- 禁止项：不按余量静默切流；未登记命令类型走 new_problem 兜底并 ask_human，不得猜测执行；搜索默认 `none`。

### 全程记录（ops_journal，本机）

- 仓库路径：`scripts/ops_journal.py`、`docs/ops-journal.md`
- 入口：`python3.11 scripts/ops_journal.py append|weekly-summary|redact-file`
- 运行位置与机器路径（约定，未经单独复核，复核到期日 2026-12-18）：本工具在贾维斯（Grok Bot）所在的工作机（box）运行，不在 ECS 上运行；记录目录缺省 `/workspace/ops-journal`（box 口径），可用环境变量 `AI_HUB_OPS_JOURNAL_DIR` 覆盖；如将来在 ECS 运行，必须用该环境变量指向 `/home/lixianrui/vault/` 下目录（如 `/home/lixianrui/vault/ops-journal`），不进公开仓库。
- 调度状态：追加为按需执行；周汇总定时任务由贾维斯在本仓库之外建立，本仓库不加 crontab。
- 禁止项：记录与周报文件不进 Git；未脱敏内容不外发外部模型或聊天。

### Vault 备份（vault_backup；日备 + 周归档）

- 仓库路径：`ops/scripts/vault_backup.py`
- 入口：`python3.11 ops/scripts/vault_backup.py`（参数以脚本 `--help` 为准）
- 保留：每日明文 stamp `--keep 7`（旁路 `.tar.gz.enc`）；周归档 `--archive-weekly --weekly-keep 4`（只保留加密包）。
- 调度状态：生产 crontab 挂日备（约 04:25）与周归档（约周日 04:40）；细节与恢复步骤见 `ops/docs/BACKUP_RESTORE.md`。密钥仓外独立，离机只拷加密包。
- 禁止项：备份产物与密钥不进公开仓库；不打印或复制凭据内容；改 crontab / 密钥 / 付费配置须宪睿单独批准。

### webhook systemd 托管（已安装；crontab @reboot 仍在）

- 仓库路径：`ops/templates/systemd/ai-hub-webhook-deploy.service.example`、`ops/docs/WEBHOOK_SYSTEMD.md`、`scripts/webhook_deploy.py`
- 现状（阶段零点五只读核实，2026-12-05）：`ai-hub-webhook-deploy.service` 已 enabled/active，监听 `127.0.0.1:8765`；未签名 POST `/webhook` 返回 401。DeliveryStore 去重与 DeployFileLock 已在源码接线。
- crontab：`@reboot setsid ... webhook_deploy.py` 行**仍在**；删除该行属阶段二生产专项，须运维负责人/owner 另批，本阶段未改。
- 合入 `main` 在连通正常时会触发自动部署；阶段一未处理触发链前不得合入 main。
- 禁止项：未获单独批准不得改生产 unit/crontab、Caddy、LiteLLM、`.env` 或密钥；模板保持 `.example` 脱敏。

## 3. ECS 常用只读检查与服务管理位置

下列部分路径已由 2026-12-04 23:42–23:45（北京时间）只读复核更新，未登录 ECS 主机做现场核实的仍标「未知」。

### 仓库内手册与检查入口

- 仓库路径：`ops/docs/OPERATIONS.md`、`ops/docs/BACKUP_RESTORE.md`、`ops/docs/SECURITY.md`、`ops/docs/SECURITY_AUDIT.md`、`ops/docs/INBOX.md`、`ops/scripts/health-check.sh`、`ops/scripts/deploy.sh`、`ops/scripts/rollback.sh`、`scripts/webhook_deploy.py`、`ops/templates/caddy/Caddyfile.example`、`ops/templates/deploy/docker-compose.yml`、`ops/templates/deploy/manifest.example.env`
- 入口：只读健康检查用 `ops/scripts/health-check.sh`；发布与回滚步骤留在 [`ops/docs/OPERATIONS.md`](../ops/docs/OPERATIONS.md) 和上述脚本，本图不抄流程。
- 禁止项：未获单独批准不得改生产 Caddyfile、LiteLLM、`.env` 或 `crontab`。地图不授予这些变更权限。

### 主机约定路径

- 机器路径：`/home/lixianrui/vault/`（私有数据、日志与密钥的约定根目录，详见第 4 节）
- 机器路径：`/home/lixianrui/vault/.env`
- 机器路径：`/home/lixianrui/vault/outputs/`
- 机器路径：`/home/lixianrui/vault/logs/webhook_deploy.log`
- 机器路径：`/home/lixianrui/vault/logs/webhook_delivery_state.json`
- 机器路径：`/home/lixianrui/ai-hub`（`scripts/webhook_deploy.py` 中的仓库检出约定路径。2026-12-04 23:42–23:45 北京时间只读见到：工作区 HEAD 为 `fd642237b6f0a591014be66505d70b0483f8e03e`，与公开仓 main 一致）
- 机器路径：`/home/lixianrui/investment-research-system`（同文件中的独立业务库约定路径）
- 运行版本区分（2026-12-04 23:42–23:45 北京时间只读见到）：公开仓 / 主机工作区 HEAD 是 `fd642237`；正在运行的驾驶舱进程是 `0a1275e487110f6f026aab22a06f1f840cc8e2a5`，状态为 `pending_confirmation` / `running_version_unverified`。不要把运行版本写成已确认到 fd642237。
- systemd 单元文件的真实路径、服务启用状态：未知，复核到期日 2026-12-11。驾驶舱展示名是 `ai-hub-dashboard-api`，不代表已经核实单元文件位置。
- 生产 Caddy / LiteLLM 路径（2026-12-04 23:42–23:45 北京时间只读见到）：Caddy 容器 `coze-https-caddy`，配置文件 `/home/lixianrui/coze-https/Caddyfile`；LiteLLM 容器 `ai-api-gateway-gateway-1`，配置文件 `/opt/ai-api-gateway/config.yaml`。LiteLLM 仍是候选、默认禁用、未验证。容器在运行 ≠ 已验证为任务出口。
- 机器路径（约定，运行状态：未知，复核到期日 2026-12-11）：`/home/lixianrui/vault/logs/`、`/home/lixianrui/vault/muse/`、`/home/lixianrui/vault/inbox/`、`/home/lixianrui/vault/ledger/`。
- [`ops/docs/OPERATIONS.md`](../ops/docs/OPERATIONS.md) 记载的推荐布局 `/opt/investment-system/`：未知，复核到期日 2026-12-11。未核实前不要把它当成当前主机实况。

### 驾驶舱使用的本机探活位置

以下探活对象写在 `scripts/cockpit_v2.py`，供只读状态灯定位。

- 接口 / 探活：Dashboard API 当前进程（2026-12-04 23:42–23:45 北京时间只读见到：pid 2767081，运行中，cwd `/home/lixianrui/ai-hub`）；Caddy（`docker` 容器名 `caddy` 或本机 `127.0.0.1:443`，只读见到容器 `coze-https-caddy` 运行中）；定时服务 `crond` / `cron`；NewsNow（`docker` 容器名过滤 `newsnow`，只读见到 `newsnow-local` 运行中，监听 `127.0.0.1:4444`）；部署回钩本机端口 `127.0.0.1:8765`（只读见到 `webhook_deploy.py` 在运行）。
- crontab 实况（2026-12-04 23:42–23:45 北京时间只读见到）：14 行，SHA-256 为 `60bad34912f255234826a5cbe346a29e6177a157a16f1fb1fbdf593b4fdf5ab8`。`system_status` 里 `crontab_entry_unverified` 是采集器自身的未核实标记，不能用来否定本次人工只读见到的 crontab 原文；也不要把采集器状态改写成「采集器已核对 crontab」。不建议、不执行 crontab 修改。
- 禁止项：不要把本机回环端口改绑到 `0.0.0.0`。网络隔离要求见 [`AGENTS.md`](../AGENTS.md) 第 7 节。

## 4. 禁止触碰的红线目录与凭据

下列位置只允许按既有授权做只读引用（例如引用 `vault/.env` 的位置），禁止把内容写入本仓库、聊天、日志或外部模型。详细红线以 [`AGENTS.md`](../AGENTS.md) 第 2、7 节为准。

- 机器路径：`/home/lixianrui/vault/` 及其下私有数据、运行日志、密钥与 `.env`（包括但不限于 `outputs/`、`inbox/`、`ledger/`、`logs/`、`muse/`）
- 禁止项：助手不得持有或被授予服务器 SSH 私钥、云管理员凭据，或免审合并权限（见 [`AGENTS.md`](../AGENTS.md) 第 7 节）。
- 禁止项：雇主 / 公司内部资料，以及未脱敏的个人财务账单、银行卡号、证件号、余额、订单号、保单和伴侣档案，不得外发外部模型。
- 禁止项：密钥与凭证只引用位置，不打印、不进聊天、不进代码。
- 禁止项：重型量化引擎、跨平台爬虫、重型 Web 框架和重型数据库不得塞进本仓库。
- 本地图只帮助定位，不新增生产、部署或外发权限。结构校验或路径校验通过，不等于已经开通这些权限。

## 相关入口

- 协作规范：[`AGENTS.md`](../AGENTS.md)
- 更新计划：[`docs/system-upgrade-plan.md`](system-upgrade-plan.md)
- 运维手册：[`ops/docs/OPERATIONS.md`](../ops/docs/OPERATIONS.md)、[`ops/docs/INBOX.md`](../ops/docs/INBOX.md)、[`ops/docs/SECURITY.md`](../ops/docs/SECURITY.md)
- 仓库校验入口：`ops/scripts/validate-repository.sh`（已接入本图的路径存在性检查）
- 路径校验脚本：`scripts/guards/ops_map_paths.py`
- 完成声明门禁：`ops/scripts/check_completion_gate.sh`
- 驾驶舱架构页入口：`dashboard.html` 中的「系统操作地图」链接
