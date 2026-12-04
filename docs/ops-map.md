# 系统操作地图（Feature / Ops Map）

记录日期：2026-12-04  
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

- 仓库路径：`dashboard.html`、`scripts/cockpit_v2.py`、`config/dashboard_modules.json`、`config/sector_framework_evidence.json`、`docs/sector-framework.md`
- 接口：`GET /api/dashboard?source=cockpit:decision`
- 对应卡片（数据源为运行时产物，属机器路径，不在仓库内）：量化信号、11 板块状态卡、海外前沿雷达、热榜雷达、待审队列与 Muse 待审。运行时约定见第 3 节。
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

- 仓库路径：`dashboard.html`、`scripts/cockpit_v2.py`
- 接口：`GET /api/dashboard?source=cockpit:ops`
- 对应卡片：主机资源、核心服务状态灯、产物新鲜度、证书提醒、空壳数据源折叠区。探活命令写在 `scripts/cockpit_v2.py`，本图不重复步骤。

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
- 机器路径（约定，运行状态：未知，复核到期日 2026-12-11）：`/home/lixianrui/vault/inbox/muse`、`<VAULT_DIR>/muse/outbox.json`

### 热榜雷达

- 仓库路径：`ops/scripts/trendradar_to_dashboard.py`、`ops/scripts/trendradar_to_muse_inbox.py`、`config/trend_radar_keywords.json`
- 入口：`python3 ops/scripts/trendradar_to_dashboard.py`
- 入口：`python3 ops/scripts/trendradar_to_muse_inbox.py`
- 机器路径（约定，运行状态：未知，复核到期日 2026-12-11）：`/home/lixianrui/vault/outputs/trend_radar.json`
- 本机 newsnow 容器名、监听地址与定时任务 crontab 行：未知，复核到期日 2026-12-11。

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

## 3. ECS 常用只读检查与服务管理位置

本轮实施未登录 ECS 主机做现场核实。下列「约定」路径来自本仓库文档或脚本中的默认值，只能用于定位，不能当成已经核验的运行状态。主机上的实际路径以复核为准。

### 仓库内手册与检查入口

- 仓库路径：`ops/docs/OPERATIONS.md`、`ops/docs/BACKUP_RESTORE.md`、`ops/docs/SECURITY.md`、`ops/docs/SECURITY_AUDIT.md`、`ops/docs/INBOX.md`、`ops/scripts/health-check.sh`、`ops/scripts/deploy.sh`、`ops/scripts/rollback.sh`、`scripts/webhook_deploy.py`、`ops/templates/caddy/Caddyfile.example`、`ops/templates/deploy/docker-compose.yml`、`ops/templates/deploy/manifest.example.env`
- 入口：只读健康检查用 `ops/scripts/health-check.sh`；发布与回滚步骤留在 [`ops/docs/OPERATIONS.md`](../ops/docs/OPERATIONS.md) 和上述脚本，本图不抄流程。
- 禁止项：未获单独批准不得改生产 Caddyfile、LiteLLM、`.env` 或 `crontab`。地图不授予这些变更权限。

### 主机约定路径（运行状态：未知，复核到期日 2026-12-11）

- 机器路径：`/home/lixianrui/vault/`（私有数据、日志与密钥的约定根目录，详见第 4 节）
- 机器路径：`/home/lixianrui/vault/.env`
- 机器路径：`/home/lixianrui/vault/outputs/`
- 机器路径：`/home/lixianrui/vault/logs/webhook_deploy.log`
- 机器路径：`/home/lixianrui/vault/logs/webhook_delivery_state.json`
- 机器路径：`/home/lixianrui/ai-hub`（`scripts/webhook_deploy.py` 中的仓库检出约定路径）
- 机器路径：`/home/lixianrui/investment-research-system`（同文件中的独立业务库约定路径）
- systemd 单元文件的真实路径、服务启用状态：未知，复核到期日 2026-12-11。驾驶舱展示名是 `ai-hub-dashboard-api`，不代表已经核实单元文件位置。
- 生产 Caddyfile、LiteLLM 配置、证书续期脚本在主机上的路径与运行状态：未知，复核到期日 2026-12-11。
- [`ops/docs/OPERATIONS.md`](../ops/docs/OPERATIONS.md) 记载的推荐布局 `/opt/investment-system/`：未知，复核到期日 2026-12-11。未核实前不要把它当成当前主机实况。

### 驾驶舱使用的本机探活位置（运行状态：未知，复核到期日 2026-12-11）

以下探活对象写在 `scripts/cockpit_v2.py`，供只读状态灯定位；本轮未在主机上复测，状态均为未知。

- 接口 / 探活：Dashboard API 当前进程；Caddy（`docker` 容器名 `caddy` 或本机 `127.0.0.1:443`）；定时服务 `crond` / `cron`；NewsNow（`docker` 容器名过滤 `newsnow`）；部署回钩本机端口 `127.0.0.1:8765`。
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
