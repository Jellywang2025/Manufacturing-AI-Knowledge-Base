# 工程技能版本

Antigravity（父编排会话）和 Codex（独立 worktree 子会话）按任务读取本目录的 `SKILL.md` 及其引用文件。上游技能和许可固定在 [mattpocock/skills 的同一提交](https://github.com/mattpocock/skills/tree/abeeaf95660ba9e8b7c753eb38f441ca707a8823)。本仓库的 [implement-spec](implement-spec/SKILL.md) 是 Antigravity 父编排入口，[implement](implement/SKILL.md) 是 Codex 编码子会话单票执行入口，协作与编排细节以 [协作约定](../../spec/governance/working-agreement.md) 与 [Orca 编排规范](../../docs/agents/orchestration.md) 为准。

| 环节 | 执行者与 Orca 角色 | 技能 / 入口 |
| --- | --- | --- |
| 项目初始化 | Antigravity | [setup-matt-pocock-skills](setup-matt-pocock-skills/SKILL.md)（新项目使用全局 `project-init`） |
| 需求、术语、规格与设计期 POC | Antigravity 父会话（必要时派 Codex POC 子会话） | [grill-with-docs](grill-with-docs/SKILL.md)、[grilling](grilling/SKILL.md)、[domain-modeling](domain-modeling/SKILL.md)、[to-spec](to-spec/SKILL.md) |
| 拆票与 DAG 规划 | Antigravity 父会话 | [to-tickets](to-tickets/SKILL.md)、[triage](triage/SKILL.md) |
| 整份 Spec 多会话统筹编排 | Antigravity 父会话（Gemini Neon） | [implement-spec](implement-spec/SKILL.md)、[Orca 编排规范](../../docs/agents/orchestration.md) |
| 契约红灯、独立验收与跨模块终审 | Orca 独立 `Codex`（`gpt-6.2-sol` `ultra`）子会话 | [Orca 编排规范](../../docs/agents/orchestration.md)、[测试约定](../../tests/README.md) |
| 单票编码实现、诊断与自测 | Orca `Codex`（常规 `xhigh`，架构难题 `ultra`）子会话 | [implement](implement/SKILL.md)、[tdd](tdd/SKILL.md)、[diagnosing-bugs](diagnosing-bugs/SKILL.md) |
| 编码前差异审查 | 编码子会话调用 OCR（DeepSeek Flash） | [code-review](code-review/SKILL.md)、[OCR 审查](../../docs/agents/open-code-review.md) |
| CI 门禁监控与失败修复 | 只读 Antigravity 监控子会话（可选）+ 唤醒原 Codex 编码子会话 | [Orca 编排规范](../../docs/agents/orchestration.md) |

`to-spec` 将确认稿（含 POC 结论与已否决方案）写入仓库 Spec，工单引用 Spec 的路径、版本和提交 SHA。`to-tickets` 依据已确认 Spec 拆分业务切片并避免过度拆分，粒度和依赖由 Antigravity 与老板核对。子会话遇到业务或公开契约歧义时，通过 `orca orchestration ask` 带选项回传 Antigravity 父会话裁决；工单与 PR 规范见 [项目工单约定](../../docs/agents/issue-tracker.md)。

`grill-with-docs` 引用的 `grilling` 和 `domain-modeling` 都随仓库提供。需要升级时，两边在同一变更中更新技能原文、来源和[上游许可](LICENSE.mattpocock)。
