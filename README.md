# ai-hub

## 移动端自动化开发闭环

- 在手机端使用 Codex 完成改动，并将提交推送到 `codex/*` 分支。
- GitHub Actions 自动为该分支创建面向 `main` 的 PR，并运行 39 项单元测试和仓库校验。
- 检查通过后，由人工审阅并合并 PR 到 `main`。
- 合并产生的推送事件触发 ECS 上的 Webhook，自动拉取并部署更新。
