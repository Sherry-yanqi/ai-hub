# AGENTS.md — `ai-hub` 个人 OS 中枢与统一驾驶舱规范

> 本文件是供 ChatGPT Codex、Muse 及所有自动化编码 Agent 读取的单一架构约束文件。修改本仓库前必须严格遵守以下定位与边界。

## 1. 仓库定位与职责边界
- **核心定位**：个人全场景决策中枢（AI 工程雷达 + 个人记账与消费参谋 + 多域统一驾驶舱 + 自动化部署总线）。
- **允许放入本仓库的内容**：
  - 轻量级情报采集与千问清洗脚本（`scripts/`）
  - 统一前端驾驶舱（`dashboard.html`）
  - 轻量交互与 Webhook 服务（`scripts/webhook_deploy.py`、`api_server.py`）
  - 轻量级个人模块（如个人记账与消费前评估）
- **严禁放入本仓库的内容（负面清单）**：
  - 严禁把重型量化回测引擎或跨平台浏览器爬虫塞入本仓库（它们必须留在各自的独立业务仓库，仅通过 JSON 契约对接）。
  - 严禁在代码中硬编码任何 API Key、服务器密码、真实财务账单、持仓金额或私有研究结论。
  - 严禁引入重型 Web 框架（如 Django/React 编译链）或重型数据库（如 MySQL/PostgreSQL）；坚持 Python 标准库 + SQLite + 单文件零内嵌 HTML。

## 2. 数据物理隔离规范
- 所有私有数据、密钥与运行时产物统一存放在宿主机 `/home/lixianrui/vault/`（通过软链接映射到 `outputs/`、`archives/`、`logs/`、`context/`）。
- 前端 `dashboard.html` 必须保持**零静态内嵌数据**，所有数据通过同源 `fetch('./outputs/*.json')` 动态加载。

## 3. 统一数据总线 JSON 契约（对接外部独立业务库）
外部业务库（如 `investment-research-system`、`social-media-radar`）运行完毕后，将结果写入 `/home/lixianrui/vault/outputs/` 下的约定 JSON 文件，驾驶舱自动渲染：
- `curated_candidates.json`：AI 工程雷达深度拆解结果
- `quant_signals.json`：量化投研信号与估值护栏状态
- `media_opportunities.json`：自媒体选题钩子与兼职商机雷达
- `system_status.json`：全任务健康状态与调度探针数据

## 4. 自动化与自我迭代工作流规范
- 所有由 Agent 发起的功能新增或架构重构，**严禁直接推送到 `main` 分支**，必须创建特性分支并提交 Pull Request（PR）。
- 每次提交 PR 必须附带可运行的单元测试（`python3 -m unittest`），确保不破坏现有 JSON 输出格式与探针脚本。
