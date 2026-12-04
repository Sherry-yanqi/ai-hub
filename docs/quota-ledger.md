# 订阅余量统一账本

账本文件：`<vault>/outputs/quota/quota_ledger.json`（schema `quota_ledger_v1`，权限 600，原子写入）。代码在 `scripts/quota_ledger.py`，驾驶舱「额度观测」卡下方展示。余量未知一律为 `null` / 「缺测」，不填 0。

## 订阅清单（7 条）

| id | 名称 | 采集方式 | 说明 |
|---|---|---|---|
| `qwen_token_plan` | 千问 Token Plan | 网页快照（人工或助手录入） | 官方页面只给百分比；不抓网页、不用 cookie |
| `deepseek` | DeepSeek | 官方接口 | 复用 `quota_observer` 的官方余额接口；运维点「按需刷新」或 `record-deepseek` 时才联网 |
| `muse` | Muse | 缺测，人工录入 | 未发现公开查询接口 |
| `antigravity` | 反重力 Antigravity | 缺测，人工录入 | 同上 |
| `gemini_web` | Gemini 网页（免费版） | 缺测，人工录入 | 免费版无额度页 |
| `gemini_subscription` | Gemini 订阅 | 缺测，人工录入 | 同上 |
| `chatgpt` | ChatGPT 订阅 | 缺测，人工录入 | 同上 |

## 判定规则

- 新鲜度：没有观测为「缺测」；观测超过 7 天，或已过 `reset_at`（周期已滚动），为「过期」。
- 等级：已用 ≥ 100%（或无百分比且余额为 0）为「已用完」（红）；剩余低于 20% 为「余量低于20%」（黄）。
- 本步不做按余量选路。

## 录入命令（纯参数，不访问网络）

```
python3 scripts/quota_ledger.py record --dir <vault>/outputs/quota \
  --provider qwen_token_plan --plan Lite --used-percent 16.45 \
  --reset-at 2026-12-17T00:00:00+08:00 --observed-at 2026-12-04T18:45:00+08:00 \
  --source web_snapshot
python3 scripts/quota_ledger.py show --dir <vault>/outputs/quota
```

`record-deepseek --dir ...` 是唯一联网入口，从环境变量读取 key，只在运维显式执行时调用官方余额接口。

## 对开源项目 CodexBar 的采集方式研究（只读其文档，结论用于选型）

CodexBar 查余量主要依赖浏览器 Cookie、本地 CLI（agy、Gemini CLI、Codex CLI RPC、Bailian CLI）和本地 OAuth 凭证文件；唯一公开的官方接口是 OpenAI Admin/API 的 organization costs，只对 API 成本有效，不适用于 ChatGPT 订阅限额。本仓库不采用 Cookie 抓取、不接入 CodexBar CLI、不读本地凭证文件，所以账本只保留「官方接口 / 网页快照 / 人工」三类采集方式。文档没写的部分（Muse 等）标为未知，不推断。
