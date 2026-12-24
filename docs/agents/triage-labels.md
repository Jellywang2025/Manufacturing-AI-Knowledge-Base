# 工单与 PR 双维标签规范

本仓库采用 **「类型标签 × 状态标签」双维标签体系**，并由 `.github/workflows/governance.yml` 在 Issue 与 PR 两端自动强校验（任何 Issue 与 PR 均须携带至少 1 个下表中的合法标签）。

## 1. 类型标签（描述「这是什么改动 / 工单」）

| 标签 | 适用场景 | 典型配对前缀 |
| --- | --- | --- |
| `bug` | 功能缺陷、回归问题、安全越权缺陷或紧急回滚 | `[Bug][...]`、`fix(...)`、`revert(...)` |
| `enhancement` | 新业务需求、版本功能集成与体验增强 | `[Feat][...]`、`feat(...)` |
| `perf` | 性能优化、慢查询治理与基准提升 | `perf(...)` |
| `documentation` | 工程文档、使用指南、复盘与归档记录 | `docs(...)` |
| `spec` | 产品规格、ADR 架构决策与设计排雷文档 | `docs(...)`、`[0.0.x][S.../AC-...]` |
| `chore` | 协作治理规范、流程维护、结构重构与技术债任务 | `[Chore][...]`、`chore(...)`、`refactor(...)` |
| `ci` | GitHub Actions 流水线、自动化门禁与测试基建 | `ci(...)`、`test(...)` |

## 2. 状态 / 分诊标签（描述「当前所处流转阶段」）

| 标签 | 触发条件 |
| --- | --- |
| `needs-triage` | 新提缺陷、需求或治理任务，等待维护者判断范围、优先级与排期 |
| `needs-info` | 缺少规格、复现步骤、环境信息或必要上下文 |
| `ready-for-agent` | 规格、边界及前置依赖已明确，可交给执行者开工（Spec 切片 Issue 默认必带） |
| `ready-for-human` | 需要老板或维护者作业务/安全决策，或执行保留给人的操作 |
| `accepted-pending-merge` | 切片工单已独立验收通过，随整份 Spec 单一集成 PR 尚待合入 |
| `wontfix` | 已决定暂不处理，Issue 中须记录明确否决原因 |

## 3. 使用与门禁约定

- **Issue 双维搭配**：
  - Spec 实现切片（`[0.0.x][S1/AC-01] ...`）：必带状态标签 `ready-for-agent`（可叠加类型标签）；
  - 缺陷报告（`[Bug][...] ...`）：默认 `bug` + `needs-triage`；
  - 需求增强（`[Feat][...] ...`）：默认 `enhancement` + `needs-triage`；
  - 治理/技术债（`[Chore][...] ...`）：默认 `chore` + `needs-triage`。
- **PR 必填标签**：面向 `main` 的 PR 必须携带至少 1 个上述合法类型或状态标签（通常优先打类型标签，如 `enhancement`、`bug`、`chore`、`ci`、`documentation`、`spec`、`perf`）；若创建时漏打标签被门禁拦截，补打标签后会经 `pull_request: labeled` 自动重跑变绿。
- **严禁臆造标签**：通过 `gh issue create` / `gh pr create` / `gh pr edit` 附加标签前，必须先执行 `gh label list` 核对仓库已有标签。
- **状态同步**：状态标签沿用 [Matt Pocock 技能的默认分诊角色](../../.agents/skills/setup-matt-pocock-skills/triage-labels.md)，详见 [GitHub 工单与 PR 规范](issue-tracker.md)。统筹父会话按项目授权同步工单状态，切片验收通过后标记 `accepted-pending-merge` 直至集成 PR 合入关闭。
