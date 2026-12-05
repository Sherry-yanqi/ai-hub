
# webhook_deploy systemd 迁移说明

> 状态更正（阶段一）：`scripts/webhook_deploy.py` 已具备 DeliveryStore 去重与 DeployFileLock；不得再写「无可复用去重」。systemd 单元已在生产安装（见阶段零点五核实）；删除 crontab `@reboot` 仍须运维负责人/owner 另批，本阶段未执行。

本文档只描述迁移与回滚步骤。实际启用、停用、删除 crontab 行都属于生产变更，须宪睿单独批准。

**以下所有命令在宪睿批准前一律不执行，仅作步骤记录**（与 `docs/ops-map.md` 的禁止项口径一致）。

## 1. 迁移步骤（待批准后执行）

1. 将示例 unit 复制为正式 unit：
   ```bash
   sudo cp /home/lixianrui/ai-hub/ops/templates/systemd/ai-hub-webhook-deploy.service.example \
     /etc/systemd/system/ai-hub-webhook-deploy.service
   ```
2. 重新加载 systemd：
   ```bash
   sudo systemctl daemon-reload
   ```
3. 停止旧的 `setsid` 进程：
   ```bash
   ss -ltnp | grep 127.0.0.1:8765
   # 确认 PID 后：
   kill <旧进程 PID>
   ```
4. 启动并设置开机启动：
   ```bash
   sudo systemctl enable --now ai-hub-webhook-deploy.service
   ```
5. 验活：
   ```bash
   systemctl is-active ai-hub-webhook-deploy.service
   ss -ltn | grep 127.0.0.1:8765
   tail -n 20 /home/lixianrui/vault/logs/webhook_deploy.log
   ```

## 2. 回滚到旧的手动 setsid 方式

1. 停止并禁用 systemd 服务：
   ```bash
   sudo systemctl disable --now ai-hub-webhook-deploy.service
   ```
2. 按原命令手工拉起：
   ```bash
   cd /home/lixianrui/ai-hub
   setsid /home/lixianrui/ai-hub/.venv/bin/python /home/lixianrui/ai-hub/scripts/webhook_deploy.py >/dev/null 2>&1 &
   ```
3. 再次验活 `127.0.0.1:8765` 与日志。

## 3. 部署失败后的回滚流程

- 优先使用现有维护命令：
  ```bash
  /home/lixianrui/ai-hub/.venv/bin/python /home/lixianrui/ai-hub/scripts/webhook_deploy.py rollback ai-hub
  ```
- 如需指定 SHA 补偿：
  ```bash
  /home/lixianrui/ai-hub/.venv/bin/python /home/lixianrui/ai-hub/scripts/webhook_deploy.py compensate ai-hub <sha>
  ```
- 部署后验活失败不会自动回滚，仍记录 `landed_unverified`；是否回滚由人工判断并执行上述命令。

## 4. 互斥说明

- 进程内仍保留原有 `threading.Lock`，用于同一服务进程内串行。
- 新增跨进程文件锁，默认锁文件：
  `/home/lixianrui/vault/logs/webhook_deploy.lock`
- 可用环境变量覆盖：
  - `AI_HUB_DEPLOY_LOCK`
  - `AI_HUB_DEPLOY_LOCK_TIMEOUT`
- 超过超时仍拿不到锁时，不部署，返回：
  - `deploy_result=held`
  - `deploy_reason=deploy_locked`
- 重投说明：GitHub 重投同一 delivery 不会短路为 `held`，会再次进入等锁流程；
  若锁仍被占用，会再次等满超时并返回 `deploy_result=held`。
- 已知排队放大风险（非自动去重）：重投 N 次可能依次等锁 120s×N；本工具不把重复
  delivery 短路，需要处理重复部署时在锁释放后用第 3 节的 `compensate` 命令补偿到
  指定 SHA。

## 5. crontab @reboot 行处理

建议删除 crontab 中的 `@reboot ... webhook_deploy.py &` 行。  
该操作属于修改 crontab，必须宪睿单独批准。

未删除前，靠 unit 中 `Before=crond.service` 让 systemd 先启动并占用 `127.0.0.1:8765`。  
残留的 crontab 实例后启动时绑定失败，会以退出码 3 结束，不产生双实例。
