# 指挥官数据根配置与发现约定

生成时点：2026-12-07（北京时间）
性质：补丁说明（千问设计 + 执行器按现网签名集成）

## 发现顺序

1. 标准投影：`outputs/ticket_register.json`（schema=`ticket_register_v1`）、`outputs/redacted_briefings.json`（schema=`redacted_briefings_v1`），经 vault → repo root 查找，拒绝 symlink 与 `..`。
2. 若登记 JSON 缺失：环境变量 `COMMANDER_BASE_REL`（相对路径，禁绝对与 `..`），再试 `commander-base/`、`outputs/commander-base/`（同样在 vault/root 下）。
3. 底座内优先 `tickets/TICKET-REGISTER.md` 的「状态」列；否则 `views/STATUS-VIEW.json`（无「状态」字段，从「阻塞」/「下一步」推导短状态）。

## 海外五分项

- 快照：`outputs/overseas_queue_snapshot.json`（schema=`overseas_queue_snapshot_v1`，键为中文五分项）。
- 无快照时：仅 `inbox/muse/staging` 可作为「收件」已观测计数；「待审」「获批」须目录内存在 `.overseas_only` 标记，否则未核到；「正式发布」「超时留档」无可靠区分时未核到。
- 目录缺失 → 缺测/未核到，**不得填 0**。不得用页头待审、决策页待审队列或 Muse 交卷数冒充。

## 只读部署步骤（本补丁不执行）

1. 在含 `commander-base/` 的工作目录运行：`python3 scripts/project_commander_register.py`（或设 `COMMANDER_BASE_REL`）。
2. 将生成的 `outputs/ticket_register.json`（及可选 `outputs/overseas_queue_snapshot.json`）只读放到 ECS vault 的 `outputs/`。
3. 按既有 PR → CI → 合并流程合入本补丁；**合并后须另获权再重启驾驶舱接口**。本说明与本回合均不执行重启、不改 crontab/Caddy/密钥/`.env`/硬锁。
4. 缺目录或缺文件时页面记缺测；接口返回不能代替授权人登录核看。

## 仍须授权人登录核看

决策页、热榜正式核看；指挥官页人工登录复核；简报人工复核未通过前不得把未审定正文当已审定展示。试点 001/002 不可关单。不宣称办结第 1–14 天或指挥官专项。
