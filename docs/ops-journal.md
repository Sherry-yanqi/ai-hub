
# 运维全程记录（ops_journal）

定位：B4「全程记录」的落盘实现。每一次命令执行的关键事实（意图、走的 playbook、
路由出口、失败与处理、用量估计、宪睿纠正、新问题）都以 JSONL 追加记录在**本机**，
支持周汇总与历史回填。代码入口：`scripts/ops_journal.py`（标准库，库 + CLI）。

## 存放位置与权限

- 记录**只写本机，不进公开仓库**，也不进驾驶舱静态数据。
- 目录取环境变量 `AI_HUB_OPS_JOURNAL_DIR`，缺省 `/workspace/ops-journal`。
  本工具在贾维斯（Grok Bot）所在的工作机（box）运行，缺省目录即 box 口径；
  不在 ECS 上运行。如将来在 ECS 运行，必须用 `AI_HUB_OPS_JOURNAL_DIR` 指向
  vault 下目录（如 `/home/lixianrui/vault/ops-journal`，Vault 级目录，不在 Git 内）。
- 目录权限 700；按月文件 `journal-YYYY-MM.jsonl`，权限 600（每次追加后重新确保）。
- 追加为单行原子写（`O_APPEND`，一次 `os.write` 一行）并用 `fcntl.flock` 互斥，
  多进程并发追加安全。单行 ≤4096 字节依赖内核 `O_APPEND` 原子性；超过 4096 字节的行
  依赖文件级 flock 串行，二者都保证不交错、不丢条。

## 记录字段

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `ts` | string | 事件时间，ISO8601 带时区；写入前统一转 `+08:00` 存储；追加时缺省则补记录时刻 |
| `msg_id` | string | 本条记录唯一标识；缺省 null |
| `command` | string | 命令原文 |
| `intent` | string | 意图分类 |
| `playbook` | string | 命中的固定执行流程名（`config/command_playbooks.json`） |
| `route` | string | 最终出口（gate 结果对应出口）；未走出口记 null |
| `search_strategy` | string | 搜索策略；默认 `none` |
| `tools` | list | 实际使用的工具列表 |
| `models` | list | 实际调用的模型列表 |
| `result` | string | `ok` / `partial` / `failed` / `stopped` |
| `failures` | list | 失败条目 `{step, error, handling}` |
| `usage_estimate` | object | 用量估计 `{tokens, calls, ...}`；**未知为 null，不得用 0 冒充** |
| `corrections` | list | 宪睿纠正（原话或要点） |
| `new_problem` | bool | 是否暴露新问题 |
| `notes` | string | 自由补充说明 |
| `source` | string | `live`（实时）/ `backfill`（历史回填） |

缺字段一律记 `null`（`ts` 例外：追加时自动补记录时刻）。白名单外的多余字段会被丢弃，
保证 schema 稳定。

## 需要一并记录的其他信息（逐条 append）

- **授权与拍板原话**：谁批准了什么、原话、时间。
- **停止指令**：任何「停 / 立刻停止」指令与当时停在哪一步。
- **批准卡结果**：每次人工确认（含 DeepSeek 切换确认）的通过 / 拒绝与范围。
- **PR / 部署 / 回滚**：PR 号、部署事件、回滚触发与结果（含 `landed_unverified`）。
- **额度快照**：每次 `quota_ledger` 录入事件与来源（web_snapshot / api / 人工）。
- **登录与外部账号使用事件**：何时使用了哪个外部账号（**不记**密码、cookie、令牌）。
- **Muse 派单与通知**：outbox 派单、inbox 回执、超时提醒。
- **用户纠正**：宪睿的口径纠正写入 `corrections`。
- **新问题与沉淀去向**：`new_problem=true`，并在 `notes` 记最终沉淀到哪级漏斗
  （脚本门禁 / 丢弃 / 仓库 AGENTS.md / `skills/`）。

## 用法

    python3.11 scripts/ops_journal.py append --json record.json
    cat records.jsonl | python3.11 scripts/ops_journal.py append
    python3.11 scripts/ops_journal.py weekly-summary --week-start 2026-12-01 --days 7 --out <输出路径>
    python3.11 scripts/ops_journal.py redact-file <原始文本> --out <脱敏输出>

- `append` 支持单个 JSON 对象、对象数组或 JSONL；`--json -`（或缺省）读 stdin。
- `weekly-summary` 缺省窗口为**上一自然周的周一**起 7 天；输出 Markdown 已脱敏且
  `chmod 600`；汇总里附给 Gemini / ChatGPT 的固定提问段落。
- **定时任务由贾维斯在本仓库之外建立，本仓库不加 crontab。**

## 脱敏规则（redact_text）

- **整行剔除并计数**：含 人保 / PICC（任意大小写）/ 中国人民保险 / 保单 / 理赔内部
  的行；含 伴侣 / 老婆 / 女友 / 男友 / 对象 / 媳妇 / 爱人 的行。伴侣关键词包含「对象」，
  取宁枉勿纵口径：「JSON 对象」等技术表述也会整行剔除，宁可人工复查也不漏删。
- **替换**：公网 IPv4（保留 127.x、10.x、172.16–31.x、192.168.x 原样）→ `<ip>`；
  IPv6 → `<ipv6>`；邮箱 → `<email>`；大陆手机号 → `<phone>`；13 位以上卡号/长数字
  → `<long-number>`；金额（¥/￥/元/CNY/USD/$ 相邻数字）→ `<amount>`；常见令牌
  （sk- / ghp_ / gho_ / github_pat_ / AKIA / xox[bp]- / Bearer 后的串 / 32 位以上
  十六进制或 base64 串）→ `<token>`；URL 中可疑 query 参数（token/key/secret 等）
  → `<redacted>`；`user:password@` 的密码部分 → `<password>`。
- 周汇总与 `redact-file` 的输出都先经过脱敏；文末附脱敏统计（剔除行数等）。

## 历史回填方式

1. 原始历史文本先用 `redact-file` 脱敏。
2. 把每条记录整理成 JSON（一行一条），`"source": "backfill"`，`ts` 用原始事件时间
   （带时区；无法确定则留空，由追加时刻补齐并注明；写入时统一转 `+08:00` 存储）。
3. 通过 `append` 管道写入；回填记录与实时记录共用月文件与周汇总统计。

## 禁止项

- 记录文件、周报与回填中间产物不得进 Git 或公开仓库。
- 未脱敏记录不得发给任何外部模型；周报外发（固定提问段落）仅限宪睿点名审阅，
  Gemini / ChatGPT 属「宪睿点名审阅例外」，不是常规出口。
- 未知用量必须记 `null`/缺测，不得用 0 冒充；不自动付费；不静默切流。
