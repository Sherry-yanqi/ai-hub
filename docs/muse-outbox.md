# Muse 反向收件箱（Muse Outbox）

本文档说明 ai-hub 驾驶舱 API 新增的 Muse 反向收件箱三个端点。Muse 没有 webhook 入口，因此采用轮询模型：贾维斯将指令写入收件箱，Muse 定时拉取，执行完后回执确认。

所有 URL 一律使用占位：

- 服务基址：https://<YOUR_HOST>
- 拉取指令：https://<YOUR_HOST>/api/muse/outbox
- 回执确认：https://<YOUR_HOST>/api/muse/ack

## 1. 鉴权与令牌

复用现有 Bearer 鉴权，令牌比较使用恒定时间比较。所有端点都要求请求头：

    Authorization: Bearer <YOUR_TOKEN>

### 1.1 读令牌（reader）

读令牌用于：

- GET /api/muse/outbox
- POST /api/muse/ack

读取顺序：

1. 环境变量 MUSE_OUTBOX_TOKEN
2. 若未配置，则回退到现有 SECTOR_WEBHOOK_TOKEN

这样 Muse 在零额外配置的情况下，也可以继续使用现有的 SECTOR_WEBHOOK_TOKEN 拉取收件箱。

### 1.2 写令牌（writer）

写令牌用于：

- POST /api/muse/outbox

环境变量：

- MUSE_OUTBOX_WRITE_TOKEN

写令牌只应配置给贾维斯（指令写入方），不应交给 Muse。

### 1.3 配置错误与未配置

- 若写令牌未配置，POST /api/muse/outbox 返回 503：

      {"error":"outbox_write_unconfigured"}

- 若写令牌与读令牌取值相同，视为配置错误，POST /api/muse/outbox 返回 503：

      {"error":"outbox_write_misconfigured"}

- 若读令牌与写令牌都未配置，GET /api/muse/outbox 和 POST /api/muse/ack 返回 503：

      {"error":"outbox_unconfigured"}

- 若 Bearer 缺失、格式错误、令牌不匹配，返回 401：

      {"error":"unauthorized"}

- 若使用 reader 令牌访问写端点，返回 403：

      {"error":"forbidden"}

## 2. 存储与队列文件

队列文件路径优先级：

1. 服务对象的 server.muse_outbox_path（测试注入）
2. 否则为 server.vault / "muse" / "outbox.json"

如果服务既没有配置 server.muse_outbox_path，也没有配置 server.vault，则不会回退到当前目录，而是直接返回 503：

    {"error":"outbox_unavailable"}

文件格式：

    {
      "schema": "muse_outbox_v1",
      "items": [ ... ]
    }

约束：

- 父目录不存在时创建为 0o700。
- 队列文件写入后为 0o600。
- 若队列文件路径、父目录或锁文件是符号链接，拒绝服务，返回 503：

      {"error":"outbox_unavailable"}

- 所有读改写都在同一把文件锁内完成，锁文件为 outbox.json.lock。
- 打开锁文件和队列文件时会尽量使用 O_NOFOLLOW，并检查目标必须是普通文件。
- 写入使用同目录临时文件、fsync、原子替换，并尝试 fsync 目录。
- 若文件损坏（非法 JSON 或结构不正确），返回 503：

      {"error":"outbox_unavailable"}

  且不会覆盖损坏文件。

### 2.1 容量与清理

- 未过期 pending 条目最多 200 条；超过时写入返回 429：

      {"error":"outbox_full"}

- 文件总条目上限 1000 条；超过时写入也返回 429。
- 写入新条目时会顺带清理：
  - 已 ack 超过 30 天的条目；
  - 已过期超过 30 天的 pending 条目。

## 3. 端点说明

### 3.1 POST /api/muse/outbox

写入一条给 Muse 的指令。该端点只接受写令牌。

请求体必须是 JSON 对象，Content-Length 范围 1 到 16384 字节。

允许字段：

- task_id：可选。若提供，必须匹配 ^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$。若缺省，服务端自动生成：

      muse-YYYYMMDDTHHMMSSZ-<8位hex>

- topic：必填。去除首尾空白后长度 1 到 200 字符；不允许换行或控制字符。
- instruction：必填。长度 1 到 4000 字符；允许换行，禁止其他控制字符。
- priority：可选。low、normal、high，默认 normal。
- expires_at：可选。ISO 8601，必须带时区；必须晚于当前时间，且不晚于 90 天后。入库时会统一规范化为 UTC、秒精度、Z 结尾。

不允许客户端传入：

- status
- created_at
- acked_at
- ack_note
- 其他任何未列出字段

若出现未知字段，返回 422：

    {
      "error": "invalid_field",
      "field": "<字段名>",
      "detail": "简短中文原因"
    }

服务端会写入：

- created_at：UTC ISO 8601，秒精度，Z 结尾。
- status：pending。

写入前会对 topic 与 instruction 执行出站敏感信息扫描。若命中，返回 422：

    {
      "error": "sensitive_content",
      "detail": "<脱敏安全提示>"
    }

成功返回 201：

    {
      "item": {
        "task_id": "...",
        "topic": "...",
        "instruction": "...",
        "priority": "normal",
        "created_at": "...Z",
        "status": "pending"
      }
    }

常见错误：

- 400：请求体大小非法或 JSON 非法。
- 413：请求体超过 16384 字节。
- 422：字段校验失败或敏感内容拦截。
- 409：task_id 已存在。
- 429：队列已满。
- 503：存储不可用、写令牌未配置或配置错误。

### 3.2 GET /api/muse/outbox

Muse 或贾维斯拉取收件箱。读令牌或写令牌均可。

查询参数：

- limit：整数，1 到 100，默认 20。
- include_acked：只接受 true 或 false，默认 false。

重复参数、非法取值返回 422：

    {"error":"invalid_query"}

未知参数会被忽略。

默认只返回：

- status == pending；
- 且未过期：无 expires_at，或 expires_at 晚于当前服务端时间。

include_acked=true 时，额外返回已 ack 条目，即 status 为 done 或 failed。过期的 pending 仍然不返回。

排序规则：

1. priority：high 优先于 normal，normal 优先于 low；
2. created_at 升序。

成功返回 200：

    {
      "items": [ ... ],
      "count": 本次返回条数,
      "pending_total": 未过期 pending 总数,
      "server_time": "...Z"
    }

若队列文件不存在，返回空列表，且不创建文件：

    {
      "items": [],
      "count": 0,
      "pending_total": 0,
      "server_time": "...Z"
    }

### 3.3 POST /api/muse/ack

Muse 执行完指令后回执。读令牌或写令牌均可。

如果队列文件不存在，该端点直接返回 404，并且不会创建队列目录、队列文件或锁文件：

    {"error":"task_not_found"}

请求体必须是 JSON 对象，Content-Length 范围 1 到 8192 字节。

允许字段：

- task_id：必填，格式同写入端点。
- status：必填，只允许 done 或 failed。
- note：可选，最多 1000 字符，允许换行，禁止其他控制字符。

未知字段返回 422。

note 会经过出站敏感信息扫描；命中时返回 422：

    {
      "error": "sensitive_content",
      "detail": "<脱敏安全提示>"
    }

行为：

- task_id 不存在，返回 404：

      {"error":"task_not_found"}

- 条目为 pending（包括已过期但未清理的 pending）时，服务端写入：

      status = done | failed
      acked_at = UTC ISO 8601 Z
      ack_note = note

  返回 200：

      {
        "item": { ... },
        "idempotent": false
      }

- 若条目已 ack，且本次状态相同，返回 200，原记录不变，不修改文件：

      {
        "item": { ... },
        "idempotent": true
      }

- 若条目已 ack，但本次状态不同，返回 409：

      {
        "error": "already_acked",
        "status": "done"
      }

  或：

      {
        "error": "already_acked",
        "status": "failed"
      }

## 4. 安全要求

- 错误响应不回显令牌、请求原文、文件路径。
- 所有令牌比较使用恒定时间比较。
- 敏感内容拦截只返回脱敏安全提示，不返回命中原文。
- 队列文件权限收敛，临时文件原子替换。
- 符号链接路径会被拒绝，避免被引导写入非预期位置。
- 队列文件与锁文件打开时要求是普通文件，避免被特殊文件干扰。

## 5. 环境变量示例

仅示例占位，不要写入真实令牌：

- MUSE_OUTBOX_TOKEN=<YOUR_MUSE_OUTBOX_TOKEN>
- MUSE_OUTBOX_WRITE_TOKEN=<YOUR_JARVIS_WRITE_TOKEN>
- SECTOR_WEBHOOK_TOKEN=<YOUR_EXISTING_SECTOR_TOKEN>

如果未设置 MUSE_OUTBOX_TOKEN，Muse 可以使用 SECTOR_WEBHOOK_TOKEN 作为读令牌。

如果未设置 MUSE_OUTBOX_WRITE_TOKEN，写端点不可用。
