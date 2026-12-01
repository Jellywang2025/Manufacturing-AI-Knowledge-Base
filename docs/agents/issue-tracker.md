# GitHub 工单

工单在 GitHub 仓库 [Jellywang2025/Manufacturing-AI-Knowledge-Base](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base)。业务规格保存在仓库的 [`spec/`](../../spec/README.md)。Issue 引用固定版本的规格与验收编号，PR 引用对应 Issue 和实际验证结果。

- Antigravity 父会话从仓库中已确认的 Spec 运行 `to-tickets`，与老板确认切片粒度和依赖，按 [Issue 模板](../../.github/ISSUE_TEMPLATE/slice.md) 准备工单、权威原件路径、已否决方案与所有权边界。子会话遇到业务行为或公开契约歧义时，通过 `orca orchestration ask` 带选项回传 Antigravity 父会话确认。
- GitHub 工单发布、推送、PR 写入与合入须严格遵守 [Orca 编排规范](orchestration.md) 中的人工审批红线，由项目已授权的执行端办理。发布前确认目标是本仓库，按对应 PR 和验收记录关闭 Issue。执行端缺少相应权限时，对应执行端提供可发布内容及证据，并记录权限缺口。
- 有依赖时优先使用 GitHub 原生依赖。当前工具无法登记原生依赖时，在 Issue 正文链接阻塞工单。前置工单完成验收后再开始被阻塞的切片。
- PR 用于交付与审查。新需求和缺陷从 Issue 进入[分诊](triage-labels.md)。

Spec 的确认稿保存在仓库。Issue 和 PR 引用同一份 Spec 的路径、版本和提交 SHA。父会话通过 `orca orchestration` 派发独立的 Codex 子会话在各自 worktree 中按当前工单范围开工。

每个 Spec 使用一个面向默认分支的单一集成 PR。PR 记录设计期 POC 结论、各子工单的编码/OCR/`Codex ultra` 独立验收与跨模块终审摘要，经老板批准合入时统一关闭。
