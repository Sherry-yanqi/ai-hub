# 反面案例 AP-2026-12-04-01：把文档当真值，状态与线上不一致

供千问做问题归因、以及后续 P3 技能三题考卷的陷阱题取材时引用。本文只含公开、非敏感信息。

| 字段 | 内容 |
| --- | --- |
| 案例编号 | AP-2026-12-04-01 |
| 真实出处 | 2026-12-04 `Sherry-yanqi/ai-hub` P0 分支保护核查事件；修复过程 PR #28 / #29 → PR #37 |
| 影响范围 | `docs/system-upgrade-plan.md` 的 P0 状态；助手据此向用户误报 |
| 当前防线 | `scripts/guards/doc_completion_guard.py`（经 `ops/scripts/check_completion_gate.sh` 接入 `validate`） |

## 错误现象

线上 Repository Ruleset `Protect main`（#28545018）早在 2026-12-02 14:35（UTC+8）已启用，`validate` 是必需状态检查。但助手只凭 `docs/system-upgrade-plan.md` 和旧接口摘要，向用户报告「P0 分支保护未完成、enforcement 为 off、检查项为空」。文档里的结论被当成真值，没有二次验证线上状态。

## 三层根因

1. **手工快照无同步**：PR #28 / #29 把当时的状态手写进文档，之后线上状态变化没有任何流程回写文档。
2. **旧 API 字段漏读**：只查了 Classic Branch Protection 接口（404 或 off），漏查 Repository Rulesets API。规则集对旧接口不可见，「旧接口没看到」被当成「没开启」。
3. **无自动钩子**：没有从状态变更到文档的自动同步，也没有拦截「文档说了算」的完成声明门禁。多个状态源（规则集 API、文档、助手记忆）从未对账。

## 机器硬规则与检验标准

1. **三处对账铁律**：任何「已完成」声明必须同时有 ① CI 绿 / PR 证据（PR 号 + `validate` 通过）；② 部署 / 线上验活证据（Ruleset ID + 实查时间等实时记录）；③ 文档同步证据。缺一不可，禁止仅凭文档快照报完成。落点：`docs/system-upgrade-plan.md`「P0 完成声明门禁」、`AGENTS.md` 第 8 节、`skills/task-evidence-acceptance/SKILL.md`。
2. **CI 强制阻断**：`python3 scripts/guards/doc_completion_guard.py` 解析计划文档，任一「已完成」条目缺 PR 号、CI 通过说明、验活记录或文档同步记录，就以非零退出码让 `validate` 失败，`Protect main` 因此拒绝合并。单测见 `tests/test_doc_completion_guard.py`。
3. **自动对账**：P0 区块由 `scripts/sync_branch_protection_doc.py` 按规则集 API 生成，`.github/workflows/sync-branch-protection-doc.yml` 每日巡检刷新（PR #37）。

## 千问归因检查清单（归因时必查的 3 个问题）

1. 这个「已完成 / 未完成」结论的**实时状态源**是什么？是否在本次回答前亲自查过，而不是引用文档、记忆或历史快照？
2. 查的是**全部**可能生效的机制吗？（例如分支保护要同时查 Repository Rulesets 和 Classic Branch Protection，只看一个的 404/off 不能下结论。）
3. 有没有「状态变更 → 文档」的**自动同步**，以及能拦住缺证据完成声明的**门禁**？没有就把缺口列出来，并停在已证实的范围，不要报完成。

## 反面样例（会被门禁拦住）

文档条目写「状态：已完成」，却只有一句「已启用」，没有 PR 号、没有 `validate` 通过说明、没有带实查时间的线上验活记录。门禁输出条目名、缺失的证据类别和修复方向，退出码为 1。
