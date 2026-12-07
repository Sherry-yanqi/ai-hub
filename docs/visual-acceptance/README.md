# 可视化证据回传验收

驾驶舱和相关页面的前端、展示改动，在代码单测之外，还要对高频核心页面和当次改动实际走到的路径自动打开、点击，并回传真实截图。验收记录把预期和截图中的实际结果放在一起核对。

## 何时必须跑

改了以下任一文件后，在声明该次展示改动已验收之前必须重跑，并把当次截图与记录一并提交：

- `dashboard.html`
- `dashboard-legacy.html`
- `tests/fixtures/visual-acceptance/`

未改页面、只改脚本或文档时，不必重跑；门禁会核对记录中的文件哈希是否仍与当前页面和夹具一致。

## 入口

完整验收（启动本机无头 Chrome，失败非零退出）：

```bash
python3 ops/scripts/visual_accept.py
# 等价：python3 scripts/visual_acceptance.py
```

只核对已有记录（CI 与本地，不启动浏览器）：

```bash
bash ops/scripts/check_visual_acceptance.sh
python3 scripts/visual_acceptance.py --check-only --record docs/visual-acceptance/latest/record.json
```

该门禁已接入 `ops/scripts/validate-repository.sh`，随 `validate` 必需检查运行。CI 不安装、不启动浏览器，只核对提交的记录、截图哈希和当前文件哈希。

## 运行方式

脚本在 `127.0.0.1` 上用脱敏夹具渲染页面，不访问公网，不使用 basic auth，也不把令牌或公网 IP 写入仓库。需要本机已安装 Chrome 或 Chromium，也可用 `CHROME_BIN` 指定可执行文件。依赖仅为 Python 标准库。

当前高频核心路径：

1. 打开新版驾驶舱 `dashboard.html`
2. 依次点击页签：业务决策、任务与进展、系统架构、服务器与运维、全景规划、指挥官简报
3. 服务器与运维页核对日备、周归档、硬锁告警和额度观测入口
4. 核对顶部状态栏与吸顶页签可见，滚动后仍贴在顶部

当次改动如果还走到其他关键路径，把页面范围写进当次 `record.md`，并在脚本或调用参数里补上对应步骤。

## 怎样算通过

- 机器检查：关键点击确实发生，当次运行写出真实 PNG 截图，预期文字和吸顶状态与截图/DOM 中的实际结果一致。任一项对不上则记录为未通过，退出码为 1，不能把这次展示改动记成已验收。
- 人工抽检：结论单独写在 `record.json` 的 `human_review` 字段（抽检人、时间、结论，`status=pass`）。没有人看过的截图，不单独当作已验收；`display_change_accepted` 只有在机器检查和人工抽检都通过时才为真。
- 单测：`python3 -m unittest discover -s tests -v` 继续单独记录，不与截图验收混写。

## 目录约定

- 夹具（脱敏样例）：`tests/fixtures/visual-acceptance/`
- 当前基线记录与截图：`docs/visual-acceptance/latest/record.json`、`record.md`、`screenshots/`

记录和截图里禁止出现公网 IP、令牌、口令或 basic auth 密码。
