# 可视化验收记录

- 生成时间：2026-12-12 20:32 (UTC+8)
- 页面范围：驾驶舱研报首页、筛选、正文抽屉与系统运维收纳页切换。使用本机 127.0.0.1 脱敏样例数据渲染。
- 机器检查：通过
- 人工抽检：pending（没有人看过的截图，不单独当作已验收）
- 展示改动已验收：否

## 人工抽检（单独记录）

请打开下方截图，核对照片里是否出现「预期」列的文字和页签，并确认吸顶栏在滚动后仍固定在顶部。

- 抽检人：（待填写）
- 抽检时间：（待填写）
- 结论：待抽检

## 步骤对照（预期 vs 实际）

### 业务决策

- 动作：打开页面并点击页签
- 截图：`screenshots/01-decision.png`
- 步骤结果：通过

| 检查 | 预期 | 实际 | 结果 |
| --- | --- | --- | --- |
| click | 关键点击已发生 | "clicked" | 通过 |
| screenshot | 当次运行产生真实截图 | "written" | 通过 |
| sticky_chrome | 吸顶容器可见且贴在顶部 | {"exists": true, "position": "sticky", "cssTop": "0px", "visible": true, "y": 0, "height": 112, "yAfterScroll": 0} | 通过 |
| topbar | 顶部状态栏可见 | true | 通过 |
| active_tab | 当前页签为 decision | {"activeTab": "decision", "aria": "true", "panelActive": true} | 通过 |
| text | 业务决策 | "present" | 通过 |
| text | 行动清单 | "present" | 通过 |
| text | 方法回测：不能证明有效 | "present" | 通过 |
| text | 产业现状 | "present" | 通过 |
| text | 股价与产业关联 | "present" | 通过 |
| text | 产业未来 | "present" | 通过 |
| text | 板块结论 | "present" | 通过 |
| text | VISACCEPT-THESIS-SENTINEL | "present" | 通过 |
| text | VISACCEPT-FALSIFY-SENTINEL | "present" | 通过 |
| text | 缺数据 | "present" | 通过 |
| text | 量化信号总览 | "present" | 通过 |
| text | VISACCEPT-QUANT-SENTINEL | "present" | 通过 |
| text | VISACCEPT-OVERSEAS-SENTINEL | "present" | 通过 |
| text | VISACCEPT-OVERSEAS-FULL-SUMMARY | "present" | 通过 |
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
| sticky_chrome | 吸顶容器可见且贴在顶部 | {"exists": true, "position": "sticky", "cssTop": "0px", "visible": true, "y": 0, "height": 112, "yAfterScroll": 0} | 通过 |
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
| sticky_chrome | 吸顶容器可见且贴在顶部 | {"exists": true, "position": "sticky", "cssTop": "0px", "visible": true, "y": 0, "height": 112, "yAfterScroll": 0} | 通过 |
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
| sticky_chrome | 吸顶容器可见且贴在顶部 | {"exists": true, "position": "sticky", "cssTop": "0px", "visible": true, "y": 0, "height": 112, "yAfterScroll": 0} | 通过 |
| topbar | 顶部状态栏可见 | true | 通过 |
| active_tab | 当前页签为 ops | {"activeTab": "ops", "aria": "true", "panelActive": true} | 通过 |
| text | 服务器与运维 | "present" | 通过 |
| text | VISACCEPT-SERVICE-SENTINEL | "present" | 通过 |
| text | 日备最近成功时间 | "present" | 通过 |
| text | 12-03 04:25 | "present" | 通过 |
| text | 周归档最近时间 | "present" | 通过 |
| text | 硬锁告警摘要 | "present" | 通过 |
| text | 只读告警（不拦住合并） | "present" | 通过 |
| text | 额度观测 | "present" | 通过 |
| text | 已核到 | "present" | 通过 |
| sticky_after_scroll | 滚动后吸顶栏仍贴在顶部 | {"y": 0, "position": "sticky"} | 通过 |

### 全景规划

- 动作：点击页签
- 截图：`screenshots/05-panorama.png`
- 步骤结果：通过

| 检查 | 预期 | 实际 | 结果 |
| --- | --- | --- | --- |
| click | 关键点击已发生 | "clicked" | 通过 |
| screenshot | 当次运行产生真实截图 | "written" | 通过 |
| sticky_chrome | 吸顶容器可见且贴在顶部 | {"exists": true, "position": "sticky", "cssTop": "0px", "visible": true, "y": 0, "height": 112, "yAfterScroll": 0} | 通过 |
| topbar | 顶部状态栏可见 | true | 通过 |
| active_tab | 当前页签为 panorama | {"activeTab": "panorama", "aria": "true", "panelActive": true} | 通过 |
| text | 全景规划 | "present" | 通过 |
| text | VISACCEPT-PANORAMA-SENTINEL | "present" | 通过 |
| sticky_after_scroll | 滚动后吸顶栏仍贴在顶部 | {"y": 0, "position": "sticky"} | 通过 |

### 指挥官简报

- 动作：点击页签
- 截图：`screenshots/06-commander.png`
- 步骤结果：通过

| 检查 | 预期 | 实际 | 结果 |
| --- | --- | --- | --- |
| click | 关键点击已发生 | "clicked" | 通过 |
| screenshot | 当次运行产生真实截图 | "written" | 通过 |
| sticky_chrome | 吸顶容器可见且贴在顶部 | {"exists": true, "position": "sticky", "cssTop": "0px", "visible": true, "y": 0, "height": 112, "yAfterScroll": 0} | 通过 |
| topbar | 顶部状态栏可见 | true | 通过 |
| active_tab | 当前页签为 commander | {"activeTab": "commander", "aria": "true", "panelActive": true} | 通过 |
| text | 指挥官简报 | "present" | 通过 |
| text | 本地工单登记 | "present" | 通过 |
| text | 脱敏简报 | "present" | 通过 |
| text | VISACCEPT-COMMANDER-SENTINEL | "present" | 通过 |
| text | 缺测 | "present" | 通过 |
| text | 人工登录核看 | "present" | 通过 |
| sticky_after_scroll | 滚动后吸顶栏仍贴在顶部 | {"y": 0, "position": "sticky"} | 通过 |

### 11 板块研报

- 动作：点击页签
- 截图：`screenshots/07-sector-reports.png`
- 步骤结果：通过

| 检查 | 预期 | 实际 | 结果 |
| --- | --- | --- | --- |
| click | 关键点击已发生 | "clicked" | 通过 |
| screenshot | 当次运行产生真实截图 | "written" | 通过 |
| sticky_chrome | 吸顶容器可见且贴在顶部 | {"exists": true, "position": "sticky", "cssTop": "0px", "visible": true, "y": 0, "height": 98, "yAfterScroll": 0} | 通过 |
| topbar | 顶部状态栏可见 | true | 通过 |
| active_tab | 当前页签为 sector_reports | {"activeTab": "sector_reports", "aria": "true", "panelActive": true} | 通过 |
| text | 重点跟踪 | "present" | 通过 |
| text | 机器人研报样例 | "present" | 通过 |
| text | 恒生科技研报样例 | "present" | 通过 |
| text | 其他齐全板块 | "present" | 通过 |
| text | 待补齐：过期 1 · 空窗 7 | "present" | 通过 |
| default_home | 默认展开两张重点研报，仅近期同步显示新角标，待补齐折叠 | true | 通过 |
| system_navigation | 点击系统运维后可展开旧页面导航 | true | 通过 |
| report_pending | 展开待补齐可见过期和空窗，过期详情无来源时按钮置灰 | true | 通过 |
| report_drawer | 点击打开正文和来源链接，关闭后返回首页 | true | 通过 |
| viewport_width | 研报首页无横向溢出 | true | 通过 |
| sticky_after_scroll | 滚动后吸顶栏仍贴在顶部 | {"y": 0, "position": "sticky"} | 通过 |

单测结果不写在本文件里，由 `python3 -m unittest` 单独记录。
