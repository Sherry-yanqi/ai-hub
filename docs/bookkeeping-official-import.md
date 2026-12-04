# 个人记账：官方导出账单 + 本地对账

查看日期：2026-12-04（Asia/Shanghai，UTC+8）

本模块只落地「用户主动导出的官方账单 → 本机脱敏 → 写入本地账本并去重」。**不做截图补录，不建 OCR 或存图管道。** 依据调研报告 `/workspace/reports/finance-realtime-advanced-20261204.md`（仓库外工作稿）与宪睿 2026-12-04 批准范围。

## 入口

在仓库根目录执行。ECS 上不要用系统默认的 `python3`（当前是 3.6，会因 `from __future__ import annotations` 失败），应使用仓库 `.venv` 或 `python3.11`：

```bash
cd /home/lixianrui/ai-hub
.venv/bin/python -m scripts.bookkeeping --source wechat --input /path/to/export.csv --ledger /home/lixianrui/vault/ledger/personal_official.jsonl --window-minutes 30
# 或：python3.11 -m scripts.bookkeeping ...
# 或：export BOOKKEEPING_LEDGER=/home/lixianrui/vault/ledger/personal_official.jsonl
.venv/bin/python -m scripts.bookkeeping --source wechat --input /path/to/export.csv --ledger /tmp/preview.jsonl --window-minutes 30 --dry-run
```

- `--source wechat`：按已核实的微信支付个人对账导出解析（csv / xlsx / 含上述文件的 zip）。旧式 `.xls` 会被拒绝，请另存为 xlsx 或 csv。
- `--source alipay`：会被拒绝。支付宝个人导出的官方帮助页尚未核实，不能当作官方路径。
- `--source unverified_generic`：仅接受已脱敏的通用 CSV（至少含时间、金额），并标记为 `unverified`，不得写成官方来源。
- `--window-minutes` 必须显式填写，不在仓库里编生产默认分钟数。
- `--ledger` 或环境变量 `BOOKKEEPING_LEDGER` 必须提供。约定写在宿主机 `/home/lixianrui/vault/ledger/personal_official.jsonl`。拒绝把账本写进 Git 工作树。
- 「不计收支」或「/」记为中性流水，不计入月度收支合计。
- 本模块不改 crontab，也不部署定时任务。若以后要自动提醒导出，须先单独报方案，经宪睿批准后再改定时配置。

## 微信官方导出步骤（已核实）

路径：【我】→【服务】→【钱包】→【账单】→ 右上角【...】→【下载账单】→【用于个人对账】。官方对照表写文件格式为 Excel，每次最长一年，24 小时内发到「微信支付」服务号或邮箱。来源：[微信支付用户手册·账单](https://pay.weixin.qq.com/doc/user/4021834826)、[腾讯客服](https://kf.qq.com/touch/sappfaq/190314vE7VZF190314ZVreAz.html)。

导入前只在本机保存该文件；导入后建议按个人策略删除或加密留存在 vault，不要提交到仓库，也不要把未脱敏文件交给外部模型。

## 明确不做或暂不纳入

- 截图、OCR、相册读图、无障碍读屏。
- 硬抓或模拟登录支付宝 / 微信。
- 把 Plaid、Salt Edge、TrueLayer 当作国内数据源（不覆盖中国大陆银行 / 微信 / 支付宝）。
- 钱迹等第三方记账 App 只作对照，不作为本方案总账，也不接入其云同步。
- hledger、GnuCash、Beancount、Firefly III 可作为自托管备选存储，不是必须项；本模块默认写 JSONL 本地账本。
- 不改 Caddy、LiteLLM、`.env`、crontab、密钥和付费配置。

## 脱敏规则

写入账本前会删除交易单号、商户单号、订单号、余额、密码、证件号、卡号、账号/昵称等字段，并去掉 15 位及以上连续数字。未通过该检查的行不会交给外部模型。分类规则若含人名，不得放入本仓库。

## 运行与测试

在仓库根目录：

```bash
# 同样使用 .venv 或 python3.11，不要用 ECS 默认的 python3 3.6
.venv/bin/python -m unittest tests.test_bookkeeping_official_import -v
```

测试夹具均为合成数据，不含真实账单。
