# Muse 收件箱（路线 A）

公开交接仓里的低敏文本，由本机主动拉下来，校验后放进 Vault 内的隔离目录。通过的件只进待审区。本脚本不调用模型，不写 `outputs/`，不改 `AGENTS.md`，也不读取密钥。

页面上的「待审 N 条」不在这一批里做。驾驶舱目前只增加一个只读计数接口。

## 目录

全部在仓库外，默认根目录是 `/home/lixianrui/vault/inbox/muse`。不要把这些目录提交进 Git。

```text
inbox/muse/staging/    校验过程中的临时文件
inbox/muse/pending/    校验通过，等待人工确认
inbox/muse/rejected/   结构不对、同号异文、体积超限
inbox/muse/.cache/     公开仓库的浅克隆，可用 --cache-dir 改位置
inbox/muse/pull.log    计数和原因码，不含正文
```

脚本会把目录权限收成 `0700`，文件收成 `0600`。

状态只有这三档。确认之后如何写入板块，不在这个脚本里做。

## 交接文件

独立公开仓库里只放纯文本或 JSON，目录固定为 `handoff/`。不要把私有投资仓加进来，也不要在地址里放账号、口令或 Token。

只接受对象 `muse_inbox_v1`，多出来的字段会拒绝：

| 字段 | 要求 |
| --- | --- |
| `schema` | 固定为 `muse_inbox_v1` |
| `task_id` | 1 到 64 位，只含字母、数字、点、下划线和连字符 |
| `version` | 必填，短字符串或 0 到 9999 的整数 |
| `result_text` | 必填，不能是空白 |
| `sources` | 可省略。每一项只有 `title` 和 `url`，地址必须是不带账号口令的 `https://` |

示例：

```json
{
  "schema": "muse_inbox_v1",
  "task_id": "muse-20261202-001",
  "version": "1",
  "result_text": "这里只放已经脱敏的结论。",
  "sources": [{"title": "公开来源", "url": "https://example.com/report"}]
}
```

单文件不超过 64 KiB，单次读取累计不超过 64 MiB。超限的文件整件拒绝，不会截断后当成有效件。

落盘文件名由脚本生成，形如 `20261202T071500Z_` 加内容哈希前 12 位。交接仓里的原始文件名不会被使用，也不会被写进结果。

同一 `task_id` 再次拉到相同内容时忽略。同一编号但内容不同时，原待审件保留，新件进入 `rejected/`，原因码是 `task_id_conflict`。

## 手动运行

先看会怎么处理，不写收件箱：

```bash
python3 ops/scripts/inbox_muse_pull.py \
  --source-dir /path/to/handoff \
  --inbox-root /home/lixianrui/vault/inbox/muse \
  --dry-run
```

`--source-dir` 指向本地目录，供离线核对。该目录下如果有 `handoff/`，只读这一层里的文件。

从公开仓库拉取：

```bash
python3 ops/scripts/inbox_muse_pull.py \
  --repo https://github.com/example/muse-handoff.git \
  --cache-dir /home/lixianrui/vault/inbox/muse/.cache \
  --inbox-root /home/lixianrui/vault/inbox/muse
```

`--repo` 只接受 `https://github.com/所有者/仓库` 这种地址。出现用户名、口令、查询参数或其他主机时直接拒绝，并且不会发起拉取。同时给了 `--source-dir` 时，以本地目录为准，不会再去拉取。

标准输出是一行计数 JSON：`accepted`、`ignored`、`rejected` 和 `reasons`。里面没有正文，也没有 Vault 的绝对路径。

## 定时运行

脚本自己会用 `flock` 取得收件目录的排他锁，拿不到锁就退出，不会排队重试。

定时任务直接调用脚本即可。不要再用 `flock` 去锁同一个目录，否则脚本会一直看到锁被占用并以 `lock_busy` 结束。

下面的路径是占位示例。`/path/to/ai-hub` 换成服务器上的仓库检出目录；仓库地址换成实际的公开交接仓。

```cron
15 7 * * * python3 /path/to/ai-hub/ops/scripts/inbox_muse_pull.py --repo https://github.com/example/muse-handoff.git --inbox-root /home/lixianrui/vault/inbox/muse
```

建议每天一次。失败只在 `pull.log` 记原因码，不自动连续重试，也不要把正文重定向进仓库目录。

## 只读计数

`scripts/dashboard_api.py` 增加了虚拟源 `inbox_pending_summary`。它只返回：

```json
{"count": 0, "newest_at": null, "oldest_at": null}
```

`count` 是 `pending/` 里的文件数，两个时间是这些文件里最早和最晚的修改时间。没有正文，没有文件名，也没有仓库外的绝对路径。现有的提交研报接口语义没有改。

## 回滚

1. 先备份当前 crontab，再删掉上面新增的那一行。
2. 停止后再跑这个脚本即可。`vault/inbox/muse` 可以留着当记录；确认不需要之后再整目录删除。
3. 不要用收件箱里的任何文件覆盖 `outputs/`、板块卡片或 Vault 里的其他生产文件。
4. 这一批没有改反向代理和模型网关，通常不用动那些服务。
5. 如果只读计数已经合并，再开一个 PR 撤回对应提交，不要直接推 `main`。

## 跨来源待审队列

Muse 收件箱仍只收 `muse_inbox_v1`。海外 Muse、国内 TrendRadar 以及其他采集通道的条目，走旁边这条队列，不写进 `pending/` 里那批交接文件，也不进生产看板。

默认根目录是 `/home/lixianrui/vault/inbox/review`。不要把这个目录提交进 Git。

```text
inbox/review/staging/    原子写入的临时文件
inbox/review/pending/    等待人工处理，最多 50 条
inbox/review/rejected/   人工拒收、超时拒收、超限归档、重试耗尽
inbox/review/approved/   人工审核通过的留档，不是生产看板
inbox/review/spool/      写入失败时的暂存，等待幂等重推
inbox/review/review.log  状态和原因码，不含标题、网址或正文
```

目录权限 `0700`，文件权限 `0600`。脚本只用 Python 标准库。

入队字段只有 `source`、`title`、`url`，可选 `body` 和 `external_id`。`source` 用小写短名，例如 `muse`、`trendradar`。`url` 必须是不带账号口令的 `http` 或 `https`。

去重在入队前做。网址会去掉跟踪参数、片段、默认端口和尾部斜杠，主机名忽略大小写，其余查询参数按键排序。标题做 NFKC、大小写折叠，并去掉标点。规范网址相同，或标题指纹相同，都视为同一条，返回 `duplicate_url` 或 `duplicate_title`，以及已经在队列里的 `item_id`。人工拒收、超时拒收和超限归档都会留下来挡重复入队。

容量到 50 条时，新条目直接拒绝，原因码 `capacity_exceeded`，原来的 50 条不动。如果目录里已经多过 50 条，下一次入队会先把最旧的超限项改成拒收，原因码 `capacity_archived`，再拒绝这条新的。两条都不会进 `approved/` 或 `outputs/`。

超时默认 24 小时，可用 `--timeout-hours` 调整。滞留时间严格超过阈值才转入 `rejected/`，原因码 `timeout_rejected`。刚好卡在阈值上的仍留在待审。清理超时项不需要审核人，也不会标成通过。

人工入口：

```bash
python3 ops/scripts/review_queue.py --root /home/lixianrui/vault/inbox/review enqueue \
  --source muse --title "标题" --url "https://example.com/story"
python3 ops/scripts/review_queue.py --root /home/lixianrui/vault/inbox/review approve \
  --item-id rv_0123456789abcdef --reviewer operator
python3 ops/scripts/review_queue.py --root /home/lixianrui/vault/inbox/review reject \
  --item-id rv_0123456789abcdef --reviewer operator
python3 ops/scripts/review_queue.py --root /home/lixianrui/vault/inbox/review expire
python3 ops/scripts/review_queue.py --root /home/lixianrui/vault/inbox/review retry
python3 ops/scripts/review_queue.py --root /home/lixianrui/vault/inbox/review health
```

`approve` 和 `reject` 必须带审核人。通过只是把文件挪到 `approved/`，`dashboard_released` 保持 `false`。本脚本没有写入 `outputs/`、板块卡片或 `AGENTS.md` 的动作。

写入待审或下游推送出现临时的 `OSError` 时，`submit` 会先把原条目原子写入 `spool/`。同一条重复失败不会再占一个新文件。`retry` 成功或发现已存在时删掉暂存，不会再次入库。重试次数默认最多 5 次，耗尽后转入拒收，原因码 `retry_exhausted`，待审区不加这条。队列已满不算一次失败，暂存留着等有空位。暂存本身也以 50 条为上限，再多就返回 `spool_capacity_exceeded`。读不回来的暂存文件会原样留下，不会当成成功。

驾驶舱只读源是 `review_queue_health`。它只返回：

```json
{
  "schema": "review_health_v1",
  "pending_count": 0,
  "max_dwell_hours": null,
  "alert_over_12h": false,
  "digested_24h": 0,
  "timeout_rejected_24h": 0
}
```

`pending_count` 是当前待审条数。`max_dwell_hours` 是最长滞留小时数，没有待审时为 `null`。`alert_over_12h` 只在最长滞留严格超过 12 小时时为 `true`。`digested_24h` 统计近 24 小时的人工通过和人工拒收。`timeout_rejected_24h` 只统计这段时间里的超时拒收。响应里没有标题、网址、正文、文件名或本机路径。

停用时不要把 `inbox/review` 里的文件拷进 `outputs/`。确认不需要之后再整目录删除。Muse 收件脚本和它的三态目录保持原样。
