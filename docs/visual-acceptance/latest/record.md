# 可视化验收记录

- 生成时间：2026-12-04 11:01 (UTC+8)
- 页面范围：新版驾驶舱 dashboard.html 四个顶层页签切换，以及顶部状态栏 / 吸顶页签可见性；使用本机 127.0.0.1 脱敏样例数据渲染。
- 机器检查：通过
- 人工抽检：pass（抽检人：宪睿；时间：2026-12-04 18:20，UTC+8；结论：通过。范围：截图机制可靠性，即页面完整、无白屏、无报错）
- 展示改动已验收：是

## 人工抽检（单独记录）

请打开下方截图，核对照片里是否出现「预期」列的文字和页签，并确认吸顶栏在滚动后仍固定在顶部。

- 抽检人：宪睿
- 抽检时间：2026-12-04 18:20 (UTC+8)
- 结论：通过。抽检范围：截图机制可靠性，即页面完整、无白屏、无报错。页面内容改版不在本次抽检范围。
- 备注：对话原话「通过」（2026-12-04 18:20，UTC+8）。

## 步骤对照（预期 vs 实际）

### 业务决策

- 动作：打开页面并点击页签
- 截图：`screenshots/01-decision.png`
- 步骤结果：通过

| 检查 | 预期 | 实际 | 结果 |
| --- | --- | --- | --- |
| click | 关键点击已发生 | "clicked" | 通过 |
| screenshot | 当次运行产生真实截图 | "written" | 通过 |
| sticky_chrome | 吸顶容器可见且贴在顶部 | {"exists": true, "position": "sticky", "cssTop": "0px", "visible": true, "y": 0, "height": 129, "yAfterScroll": 0} | 通过 |
| topbar | 顶部状态栏可见 | true | 通过 |
| active_tab | 当前页签为 decision | {"activeTab": "decision", "aria": "true", "panelActive": true} | 通过 |
| text | 业务决策 | "present" | 通过 |
| text | 量化信号总览 | "present" | 通过 |
| text | VISACCEPT-QUANT-SENTINEL | "present" | 通过 |
| text | VISACCEPT-OVERSEAS-SENTINEL | "present" | 通过 |
| text | VISACCEPT-RADAR-SENTINEL | "present" | 通过 |
| sticky_after_scroll | 滚动后吸顶栏仍贴在顶部 | {"y": 0, "position": "sticky"} | 通过 |

### 任务与进展

- 动作：点击页签
- 截图：`screenshots/02-tasks.png`
- 步骤结果：通过

| 检查 | 预期 | 实际 | 结果 |
| --- | --- | --- | --- |
| click | 关键点击已发生 | "clicked" | 通过 |
| screenshot | 当次运行产生真实截图 | "written" | 通过 |
| sticky_chrome | 吸顶容器可见且贴在顶部 | {"exists": true, "position": "sticky", "cssTop": "0px", "visible": true, "y": 0, "height": 129, "yAfterScroll": 0} | 通过 |
| topbar | 顶部状态栏可见 | true | 通过 |
| active_tab | 当前页签为 tasks | {"activeTab": "tasks", "aria": "true", "panelActive": true} | 通过 |
| text | 任务与进展 | "present" | 通过 |
| text | 升级路线真值 | "present" | 通过 |
| text | VISACCEPT-ROADMAP-SENTINEL | "present" | 通过 |
| text | VISACCEPT-DELIVERY-SENTINEL | "present" | 通过 |
| text | VISACCEPT-MUSE-SENTINEL | "present" | 通过 |
| sticky_after_scroll | 滚动后吸顶栏仍贴在顶部 | {"y": 0, "position": "sticky"} | 通过 |

### 系统架构

- 动作：点击页签
- 截图：`screenshots/03-architecture.png`
- 步骤结果：通过

| 检查 | 预期 | 实际 | 结果 |
| --- | --- | --- | --- |
| click | 关键点击已发生 | "clicked" | 通过 |
| screenshot | 当次运行产生真实截图 | "written" | 通过 |
| sticky_chrome | 吸顶容器可见且贴在顶部 | {"exists": true, "position": "sticky", "cssTop": "0px", "visible": true, "y": 0, "height": 129, "yAfterScroll": 0} | 通过 |
| topbar | 顶部状态栏可见 | true | 通过 |
| active_tab | 当前页签为 architecture | {"activeTab": "architecture", "aria": "true", "panelActive": true} | 通过 |
| text | 系统架构 | "present" | 通过 |
| text | VISACCEPT-ARCH-SENTINEL | "present" | 通过 |
| sticky_after_scroll | 滚动后吸顶栏仍贴在顶部 | {"y": 0, "position": "sticky"} | 通过 |

### 服务器与运维

- 动作：点击页签
- 截图：`screenshots/04-ops.png`
- 步骤结果：通过

| 检查 | 预期 | 实际 | 结果 |
| --- | --- | --- | --- |
| click | 关键点击已发生 | "clicked" | 通过 |
| screenshot | 当次运行产生真实截图 | "written" | 通过 |
| sticky_chrome | 吸顶容器可见且贴在顶部 | {"exists": true, "position": "sticky", "cssTop": "0px", "visible": true, "y": 0, "height": 129, "yAfterScroll": 0} | 通过 |
| topbar | 顶部状态栏可见 | true | 通过 |
| active_tab | 当前页签为 ops | {"activeTab": "ops", "aria": "true", "panelActive": true} | 通过 |
| text | 服务器与运维 | "present" | 通过 |
| text | VISACCEPT-SERVICE-SENTINEL | "present" | 通过 |
| sticky_after_scroll | 滚动后吸顶栏仍贴在顶部 | {"y": 0, "position": "sticky"} | 通过 |

单测结果不写在本文件里，由 `python3 -m unittest` 单独记录。
