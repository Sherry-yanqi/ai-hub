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
