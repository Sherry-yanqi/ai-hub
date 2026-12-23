# ECS 零 AI 机械巡检与来源到页面全流程对账

## 模块说明
纯 Python 3 标准库实现（零 LLM/API 推理调用），严格只读检查 Gmail（IMAP `readonly=True` + `BODY.PEEK`）、GitHub REST API（GET）和 Reader 线上 `meta.json`：
- **5 项机械巡检**：死信队列、超时工单（ACK 30 分钟 / 终态 180 分钟）、重复告警风暴、三仓 PR 状态（CI 失败与滞留提醒，严禁自动合并）、Reader 批次消费滞后。
- **来源到页面全流程对账**：扫描最近 24 小时 `[Jarvis-Sync]` 来源邮件，若超过 60 分钟（可配置）仍未出现对应 `[Jarvis-Reader-v2.1]` 数据包，则触发 `SYNC_TO_READER_GAP` 告警并附北京时间、主题、消息 ID 与滞后分钟数，配合状态文件防重复刷屏。

## 本地验证与试跑
```bash
python3 -m unittest discover -s tests -p "test_ecs_mechanical_patrol.py" -v
python3 scripts/ecs_mechanical_patrol.py --config deploy/patrol_config.example.json --dry-run --json
```

## 推送到 ai-hub Draft PR（手动步骤）
1. 在 `Sherry-yanqi/ai-hub` 基于最新 `main` 新建分支（如 `feat/ecs-mechanical-patrol`），不要改动正在复审的 `#123`/`#124`。
2. 解压本压缩包到仓库根目录，跑一遍上面的单元测试。
3. 推送分支并在 GitHub 创建 **Draft PR**，等待 CI 全绿后提交 Muse 增量复审。
