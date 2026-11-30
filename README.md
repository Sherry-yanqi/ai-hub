# ai-hub

## 移动端自动化开发闭环

- 在手机端使用 Codex 完成改动，并将提交推送到 `codex/*` 分支。
- GitHub Actions 自动为该分支创建面向 `main` 的 PR，并运行 39 项单元测试和仓库校验。
- 检查通过后，由人工审阅并合并 PR 到 `main`。
- 合并产生的推送事件触发 ECS 上的 Webhook，自动拉取并部署更新。

## 业务中心接入

- 在 `config/dashboard_modules.json` 复制一条模板。设置唯一的 `id` 和展示字段 `name`、`category`、`icon`、`status`、`summary`，并移除 `template: true`。
- 通过 `entry_type` 与 `source` 设置数据 JSON（`native_data`，相对路径以 `outputs/` 或 `archives/` 开头）、HTTPS 外链（`external_link`）或 HTTPS 嵌入（`iframe`）。嵌入需目标站允许展示，可用抽屉里的原文链接打开。
- 原生 JSON 可提供 `summary`、`updated_at`、`items` 和 `metrics`；条目使用 `title`、`summary`、`body`、`url` 等字段。注册表的 `metrics` 声明展示项，每项填写 `label`、点号路径 `path`，可选 `format`（`number`、`datetime`、`text`）。
- 静态服务器需在驾驶舱所在目录下同步提供 `config/dashboard_modules.json`、`evals/baseline.json` 和现有数据。可选 `outputs/pr_review_status.json` 接收门禁状态（`status`、`generated_at`、`summary`、`url`、按标签的 `passed`）；未提供时仅展示基线。可选 `outputs/research_reports.json` 使用 `items` 数组接入独立研报。
