# ai-hub

系统更新计划见 [`docs/system-upgrade-plan.md`](docs/system-upgrade-plan.md)。其中标为「已纳入更新计划（待实施）」的条目尚未落地。

## 移动端自动化开发闭环

- 在手机端使用 Codex 完成改动，并将提交推送到 `codex/*` 分支。
- GitHub Actions 自动为该分支创建面向 `main` 的 PR，并运行单元测试和仓库校验。
- 模型审核默认关闭，待按量授权与预算硬停配置后才可启用。
- 检查通过后，由人工审阅并合并 PR 到 `main`。
- 合并产生的推送事件触发 ECS 上的 Webhook，自动拉取并部署更新。

## 业务中心接入

- 在 `config/dashboard_modules.json` 复制一条模板。设置唯一的 `id` 和展示字段 `name`、`category`、`icon`、`status`、`summary`，并移除 `template: true`。
- 通过 `entry_type` 与 `source` 设置数据 JSON（`native_data`，相对路径以 `outputs/` 或 `archives/` 开头）、HTTPS 外链（`external_link`）或 HTTPS 嵌入（`iframe`）。嵌入需目标站允许展示，可用抽屉里的原文链接打开。
- 原生 JSON 可提供 `summary`、`updated_at`、`items` 和 `metrics`；条目使用 `title`、`summary`、`body`、`url` 等字段。注册表的 `metrics` 声明展示项，每项填写 `label`、点号路径 `path`，可选 `format`（`number`、`datetime`、`text`）。
- 可选 `outputs/pr_review_status.json` 提供标签评测明细（`status`、`generated_at`、`summary`、`url`、按标签的 `passed`）。可选 `outputs/research_reports.json` 使用 `items` 数组接入独立研报。这些产物由下方只读服务读取。

## 驾驶舱实时数据服务

- 使用 `python3 scripts/dashboard_api.py` 启动只读服务，默认监听 `127.0.0.1:8766`。运行账户需能读取已发布产物；`--vault` 可指定当前工作目录下的相对测试目录。状态响应不附带原始日志。
- 在现有受保护的驾驶舱站点内，把与 `dashboard.html` 同级的 `api/dashboard`、`api/dashboard/health` 路由反代到回环服务。若页面路径为 `/ai-hub/dashboard.html`，反代时去掉 `/ai-hub` 前缀。沿用现有访问控制，别将 API 或 Vault 目录单独公开。保留现有采集与外部业务导出调度。
- 默认查询本项目公开的 GitHub 状态，可通过 `DASHBOARD_GITHUB_REPO` 切换仓库。可选用环境绑定注入具备 Actions、Pull requests 只读权限的 `DASHBOARD_GITHUB_TOKEN`；有凭证时 GitHub 内存 TTL 为 30 秒，匿名查询为 5 分钟。
- 本地数据每次请求重新读取。产物以最新已发布文件为准；Cron、Webhook、容器和仓库跟踪文件探针最多复用 30 秒，这些弱信号不会记成已验收运行版本。对外白名单摘要是 `outputs/system_status.summary.json`。评测基线是门槛配置，GitHub Actions 提供真实运行结论。标签实测计数需由导出方写入可选的 `outputs/pr_review_status.json`。
- 只读验活命令为 `curl -fsS http://127.0.0.1:8766/api/dashboard/health`。代码合并后，现有静态站点还需完成服务启动和反代接入。
- `POST /api/sector-report` 仍校验调用方令牌。未把 `AI_HUB_ALLOW_SECTOR_LLM` 设为 `1` 时，鉴权通过也只返回待审状态，不调用模型。采集脚本默认按产物权威侧单向同步；只有显式设置 `AI_HUB_SYNC_MODE=bidirectional` 才恢复按修改时间双向复制，板块卡文件始终不参与复制。
- 工作账本默认关闭。ECS 上同时设置 `AI_HUB_WORK_LEDGER_PATH=<VAULT_DIR>/ledger/work_ledger.sqlite` 与 `AI_HUB_WORK_LEDGER_PLATFORM=ecs` 后，Webhook 才会把部署、补偿和回滚写入该库。驾驶舱只读源 `work_ledger` 返回分类、次数、耗时和失败率。回滚方式是去掉 `AI_HUB_WORK_LEDGER_PATH` 并重启进程，库文件留在 Vault，不删除。GitHub Actions 不能写生产库。采集很频繁，只有再设 `AI_HUB_WORK_LEDGER_RECORD_LOCAL=1` 才记录状态采集。

## 11 个核心板块状态卡

- 在业务中心打开模块即可查看核心、卫星板块及证据链。API 在运行文件缺失时读取 `config/sector_cards.seed.json`。
- 用 `python3 ops/scripts/update_sector_card.py --init` 初始化运行文件 `outputs/sector_cards.json`。设置 `SECTOR_VAULT_DIR` 可将运行文件写到 Vault，未设置时写入仓库的 `outputs/`。运行文件不入 Git，`--data` 可覆盖默认路径。
- 用 `python3 ops/scripts/update_sector_card.py --report-file report.json` 提交公开或彻底脱敏的研报。JSON 提供 `text` 或 `summary`，以及 `title`、`source`、`date`（`YYYY-MM-DD`）、`url`（完整 HTTPS 链接），可选 `score`（0–100）。
- 也可用 `--text` 与 `--title`、`--source`、`--date`、`--url` 直接传入。脚本复用雷达的千问端点配置 `DASHSCOPE_BASE_URL`。加 `--dry-run` 可离线校验，不请求千问或写文件。
