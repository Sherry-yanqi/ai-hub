# 告警收件箱（var/alerts/inbox.json）

- 唯一数据源：`var/alerts/inbox.json`（可用环境变量 `AI_HUB_ALERTS_INBOX` 覆盖完整路径，便于单测）。
- 四态英文枚举：`unacknowledged` / `acknowledged` / `resolved` / `exempted`。
- 完成门禁读取该文件；缺失、损坏、非法 status 或未解决告警均阻断完成声明，不得视为无告警。
- 观察周期 ≠ 数据保留周期。
- 本目录不提交真实告警内容。
