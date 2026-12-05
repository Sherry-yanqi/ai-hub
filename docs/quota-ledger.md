# 订阅余量统一账本

账本文件：`<vault>/outputs/quota/quota_ledger.json`（schema `quota_ledger_v1`，权限 600，原子写入）。代码在 `scripts/quota_ledger.py`，驾驶舱「额度观测」卡下方展示。余量未知一律为 `null` / 「缺测」，不填 0。

## 出口优先级语义（任务类型分派）

出口优先级是「任务类型分派」，不是故障切换，也不是按余量自动切流。现行表述对齐 AGENTS.md 第 3 节：

1. **本地确定性脚本优先**：能用本地脚本完成的任务，不走任何外部出口。
2. **公开/脱敏重活：千问 Token Plan**：需要大模型处理的公开或已脱敏内容，优先走千问 Token Plan。
3. **代码：Codex / Muse（走 PR）**：代码生成与修改类任务，通过 Codex 或 Muse 以 PR 形式交付。
4. **入口（Grok Bot）仅轻量派单与短验收**：Grok Bot 只负责轻量级任务派发和简短验收，不作为重活出口。
5. **DeepSeek 直连**：Token Plan 用完或不可用时须人工确认后才用；当前无预设自动规则。

**失败/额度不足/未知用量处置原则**：用完即停；缺测记 null；不自动付费；不擅自切换未授权模型。

**按余量自动选路 = 未做 / 未获准。** 任何情况下不得依据余量数据自动切换出口路由。

## 路由配置路径与人工确认约束

- **路由策略配置**：`config/model_routing_policy.json`。该文件定义任务类型到出口的映射与熔断规则。
- **读取方式**：路由配置仅在被 `scripts/model_routing.py` 显式调用时读取。导入库或配置文件存在不等于 cron 会自动加载（与阶段 3 一致）。
- **人工确认约束**：Token Plan 用完切 DeepSeek 必须仍走人工确认参数（`human_confirm_deepseek=True`）；不得做成静默自动切换。当 `human_confirm_deepseek=False` 时，即使千问 critical 也不得允许 deepseek 出口。
- **搜索策略配置**：`config/search_policy.json`，默认策略为 `none`（不搜索）。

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
- 等级：已用 ≥ 100%（或无百分比且余额为 0）为「已用完」（红色熔断）；剩余低于 20% 为「余量低于20%」（黄色预警）。
- 本步不做按余量选路。

## 清单差异与对齐（账本 vs observer）

以账本为登记与对账源；observer 为驾驶舱展示快照。本轮不对齐改代码 PROVIDERS，只做文档/配置映射。

**口径统一结论**：任何路由/门禁只读账本；observer 数值仅展示，不参与 gate 判定；observer 的 gemini 映射到账本 `gemini_web` + `gemini_subscription`，均为禁用出口（Gemini/ChatGPT 管家约束禁用，仅宪睿点名审阅例外）。

- **账本 7 条**（`quota_ledger.py` PROVIDERS）：muse, antigravity, gemini_web, gemini_subscription, deepseek, qwen_token_plan, chatgpt
- **observer 6 条**（`quota_observer.py` PROVIDERS）：deepseek, qwen_token_plan, codex, grok, gemini, antigravity

**差异项：**
- 仅账本有：muse, chatgpt, gemini_web, gemini_subscription
- 仅 observer 有：codex, grok, gemini（未拆分）
- 两边都有：deepseek, qwen_token_plan, antigravity

**映射建议：**
- `gemini`（observer）↔ `gemini_web` + `gemini_subscription`（账本，展示层可合并标注，登记层保持拆分）
- `codex` / `grok` 记入「观测器侧补充展示项」，不强制并入账本 7 条，除非日后另批扩表
- `muse` / `chatgpt` 仅人工录入账本，缺测允许

**依赖 .env 的观测项：**
deepseek 的 `record-deepseek` / on_demand 刷新需要 `DEEPSEEK_API_KEY`。阶段 1 只读时主机相关 `.env` 未配置；后续若获准写入，仅允许使用已有密钥，不得把密钥提交进仓库。

## 路由读取原则与可配置出口策略

- **读谁**：读账本（`quota_ledger_v1`）作为登记与对账真源；observer 只服务驾驶舱 providers 展示与按需刷新。
- **配置载体**：`config/model_routing_policy.json`（不含凭据）；库入口 `scripts/model_routing.py`。
- **语义**：优先级是任务类型分派，不是故障切换，也不是静默按余量自动切流。
- **硬约束**：Token Plan 用完切 DeepSeek **必须** `human_confirm_deepseek=True`；未确认不得允许 deepseek。用完即停；缺测记 null；不自动付费；已用 ≥ 100%（或无百分比且余额为 0）为红色熔断。
- **禁用 / 候选**：Gemini / ChatGPT 管家禁用；LiteLLM 候选、默认禁用、未验证。
- **加载方式**：须显式调用库读取配置；不因配置文件存在而改变 crontab 行为。`config/quota_provider_registry.json` 中 `auto_routing.enabled` 仍为 `false`。

## 禁用与约束

- **Gemini / ChatGPT**：管家约束禁用（不做出口调用）；覆盖账本 `gemini_web` / `gemini_subscription` / `chatgpt`，以及 observer 侧未拆分的 `gemini`。账本仍可保留缺测条目作登记，不等于允许调用。
- **LiteLLM**：候选出口、默认禁用、未验证；不得写成已验证供应商。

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
