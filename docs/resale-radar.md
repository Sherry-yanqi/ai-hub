# 转卖商机与自动选品雷达（MVP 第一期）

## ECS · SMZDM

单次入口 `python3 scripts/resale_radar.py smzdm`，仅使用 Python 标准库及 HTTPS。查询数码、家电、游戏主机、户外及国补的近期发现频道结果，按近 24 小时、有投票且值率严格超过 80% 筛选，按值率、值票数及评论数排序去重后取至多 30 条。另查入榜好价详情的购买按钮，缺少时将直达链接置为 `null`，保留好价原页。价格保留券、拼单等原始条件。

## 云电脑 · 闲鱼及 Mercari

云电脑使用独立的 Python 3.11+ Playwright 环境和 Chromium（安装入口 `python -m pip install playwright` 和 `python -m playwright install chromium`）。单次入口 `python scripts/resale_radar.py goofish`。五类共八个关键词串行各查一页，间隔至少 60 秒，云电脑同一目录两次扫描至少间隔 24 小时。每词最多保留 20 条近 24 小时挂牌。明确商家标签会剔除，缺少个人或信用标签时保留缺测，供 Gemini 判断。公开标签和挂牌价只提供线索，成交价与周转速度仍待确认。

运行使用全新浏览器会话。看到登录、滑块、会话拒绝、HTTP 401/403/407/429/451 或搜索响应无法确认时暂停，并在报告中记录。后续自动执行读取暂停状态直接退出。人工复核后可将暂停的 JSON 归档到 Vault，再决定是否重新试跑。若云电脑闲鱼访问受限，可单独执行 `python scripts/resale_radar.py mercari`，检查日本 Mercari 是否可公开看到中古相机结果。该探针只报告可见商品链接数量及可行性状态。

同型号锚点由人工核对公开价格后写入 Vault 的 `outputs/resale-radar/anchors.json`。文件为 JSON 数组，每条包含 `probe`（精确探针词）、`model`（含容量、套装或成色）、`kind`（`新机补贴价`、`爱回收保底参考价` 或 `转转保底参考价`）、`price_cny`、`url`（对应公开来源）和 `observed_at`（带时区的 ISO 8601）。缺少已核价的记录显示为 `null`。挂牌原价不作为锚点。

## 汇总与回传

运行产物位于 `/home/lixianrui/vault/outputs/resale-radar/`。云电脑若使用不同 Vault 路径，在子命令前加 `--vault /绝对路径`。审批上线后，需由现有内部传输流程将两端的结构化 JSON 汇聚到同一个私有 Vault 目录，由现有宿主调度每日各跑一次采集，汇总完成后发送一次。报告内的成功率是成功检查数除以实际尝试数，SMZDM 列表请求和购买链接检查均有独立记录，未采来源为 `null`。暂停报告留存，其他超过 24 小时的报告在邮件中视作缺测。

- 首测邮件预览 `python3 scripts/resale_radar.py mail --feedback`。北京时间 2026-12-14 的主题为 `[Jarvis-Feedback] Grok｜转卖选品雷达首批实测 2026-12-14`。
- 每日邮件入口 `python3 scripts/resale_radar.py mail --send`。主题为 `[Jarvis-Sync] Grok｜转卖商机扫描 YYYY-MM-DD`。首测实际发送加 `--feedback --send`。
- 发件复用已有 SMTP。仅在本地 Vault 的 `.env` 设置 `JARVIS_SMTP_HOST`、`JARVIS_SMTP_PORT`（默认 465）、`JARVIS_SMTP_USER`、`JARVIS_SMTP_PASS` 和 `RESALE_RADAR_MAIL_TO`（本地填写用户指定的 Gemini 归口收件地址）。执行 `chmod 600 /home/lixianrui/vault/.env`，并由本地运行环境导出 `RESALE_RADAR_MAIL_TO`。禁止提交凭据、运行数据和 Cookie。脚本不需 Cookie 配置。

公开采集结构参考 [SMZDM 监控](https://github.com/archie96211/smzdm) 与 [闲鱼监控](https://github.com/Usagi-org/ai-goofish-monitor)。云端运行、真实邮件和业务验收由审批上线后核实。
