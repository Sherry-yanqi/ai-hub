# 抖音与小红书对标账号每日监控

入口为 `python3 ops/scripts/media_monitor.py`。脚本消费独立业务库提供的回环 JSON，先处理抖音，再处理小红书。每个账号每次只取主页第一页，请求之间随机等待 8–15 秒。某平台返回 HTTP 错误或采集错误时，本次停止该平台，日志仅记录平台、账号序号和错误类型或错误码，另一平台继续运行。退出码 1 表示至少一条链路有异常，即使另一条已发出日报。

## 上游评估和接口

- [Evil0ctal/Douyin_TikTok_Download_API](https://github.com/Evil0ctal/Douyin_TikTok_Download_API) 提供抖音 Web 数据采集。上游整套部署包含归档和离线语音转写功能，1.8 GiB 主机上只考虑由独立业务库接入单页作品列表的轻量逻辑。作品有平台提供的文字字幕时直接映射。
- [cv-cat/Spider_XHS](https://github.com/cv-cat/Spider_XHS/blob/master/apis/xhs_pc_apis.py) 的 `get_user_note_info` 是用户主页单页候选，`get_user_all_notes` 会翻页。采用独立业务库的单页接口，保留实际失败码，遇登录、限流或风控响应时停止。主页原始响应缺失的字段保留为空。
- 采集服务和平台凭据归独立业务库。下面是 ai-hub 所需的消费接口，两个上游项目都需要在业务库侧适配这一契约。采集端仅监听 `127.0.0.1`，不启无头浏览器，不安装 whisper、torch 或 ffmpeg。

每个端点接收 `GET <path>?account=<id>&page=1`，响应上限 512 KiB、50 条。成功响应结构为 `{"ok":true,"items":[...]}`，空页返回空数组。失败使用实际 HTTP 状态或 `{"ok":false,"error_code":123}`，字符串错误码仅接受大写字母、数字、下划线及连字符。作品字段如下。

| 字段 | 类型 |
| --- | --- |
| `id` | 作品公开 ID，对应抖音 `/video/<id>` 或小红书 `/explore/<id>` |
| `published_at` | Unix 秒，整数 |
| `title`、`text`、`subtitles` | 字符串或 null，分别为标题、公开文案、平台现成字幕 |
| `likes`、`favorites`、`comments` | 非负整数或 null |

## Vault 配置和运行

在 `/home/lixianrui/vault/media-monitor.json` 创建配置并执行 `chmod 600 /home/lixianrui/vault/media-monitor.json`。以下账号和端口仅用于展示结构，按实测账号替换。可以只配置已经实测跑通的平台。抖音填 3–5 个账号，小红书填 5–8 个账号。各平台以运营方配置的 `min_likes` 判断高互动作品。

```json
{
  "douyin": {
    "endpoint": "http://127.0.0.1:8781/posts",
    "accounts": ["example_dy_1", "example_dy_2", "example_dy_3"],
    "min_likes": 100
  },
  "xiaohongshu": {
    "endpoint": "http://127.0.0.1:8782/posts",
    "accounts": ["example_xhs_1", "example_xhs_2", "example_xhs_3", "example_xhs_4", "example_xhs_5"],
    "min_likes": 100
  }
}
```

在 Vault 中单独创建 `media-monitor.env`，执行 `chmod 600 /home/lixianrui/vault/media-monitor.env`。本地文件用以下空值格式，填入已授权 Gmail SMTP 发送账号和应用密码。平台 Cookie 仅放在采集端自己的 Vault 环境变量文件，同样设为 600。实际配置、凭据和日志均留在 Vault。

```dotenv
JARVIS_SMTP_USER=
JARVIS_SMTP_PASS=
```

1. 用 `python3 ops/scripts/media_monitor.py --dry-run` 检查所选账号第一页、Markdown 和日志中的 `peak_rss_kib`。预览包含采集文本，如需保存仅写入 Vault。此模式会向采集接口发请求，邮件和水位保持原状。
2. 实测通过后，在 ECS 每日一次的任务中使用以下命令，记录保存在 Vault。任务开始、每次请求前及发送前检查 `MemAvailable`，低于 384 MiB 则退出。Python 进程地址空间上限为 128 MiB，日志报告该进程的峰值 RSS。采集端的资源占用须单独测量，容器须另设内存和 CPU 上限。

   ```text
   15 8 * * * umask 077 && cd /path/to/ai-hub && timeout 10m python3 ops/scripts/media_monitor.py >> /home/lixianrui/vault/media-monitor.log 2>&1
   ```

3. 有达标新增时发送 Markdown 纯文本至指定 Gmail，主题为 `[Jarvis-Sync] Grok-Media YYYY-MM-DD`，日期按北京时间。检查收信、Gemini 拆解和只读日报站刷新。

SQLite 水位保存在 Vault。首次看最近 24 小时，后续按账号记录最新发布时间及同秒作品 ID。已越过水位的旧作品不会因点赞增长再次进入日报，采集范围限第一页。SMTP 报错时不提交水位，可在下次重新读取。邮件服务器接收后、SQLite 提交前如发生进程中断，下次运行可能重复投递。

本 PR 的证据范围为离线测试。对标账号、实际字段覆盖、ECS 内存、生产定时、Gmail 和 Gemini 刷新待实测。
