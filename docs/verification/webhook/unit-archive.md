# webhook unit 脱敏归档（阶段一）

> 原始含主机绝对路径的 unit 仅保存在仓外私有位置。公开仓只保留脱敏摘要。

```
[Unit]
Description=AI Hub webhook deploy listener
Before=crond.service
After=network.target local-fs.target

[Service]
Type=simple
User=<user>
WorkingDirectory=<repo>
Environment=AI_HUB_WORK_LEDGER_PATH=<vault>/ledger/work_ledger.sqlite
Environment=AI_HUB_WORK_LEDGER_PLATFORM=ecs
ExecStart=<repo>/.venv/bin/python <repo>/scripts/webhook_deploy.py
Restart=on-failure
RestartSec=5
MemoryMax=128M
CPUQuota=50%
NoNewPrivileges=yes

[Install]
WantedBy=multi-user.target
```

阶段零点五只读核实（2026-12-05 Asia/Shanghai）：服务 enabled/active，监听 `127.0.0.1:8765`，未签名 POST `/webhook` → 401。crontab `@reboot` 行仍在（删除属阶段二）。
