# 项目协作入口

老板确认需求、公开行为与验收口径，并对 Git 集成、推送、PR 及工作树清理行使最终审批权。

本项目采用 **Orca 多会话父子编排（Antigravity × Codex × OCR）**：

- **父编排会话（Antigravity / Gemini Neon）**：唯一面向老板对话的会话，负责 `grill → to-spec → to-tickets`，并通过 `orca orchestration` 统筹全部独立 worktree 子会话（阶段 1 有界 POC、契约红灯、编码实现、独立验收与跨模块终审、CI 监控与修复）。
- **编码实现子会话（Codex）**：在独立 worktree 内完成实现、TDD 自测与 OCR（DeepSeek Flash）审查（常规 `gpt-6.2-sol` `xhigh`，架构难题升格 `ultra`）；禁止直接向老板发问、私自提 PR 或再派生子会话，遇歧义通过 `ask` 带选项回报父会话。
- **独立测试官与跨模块终审子会话（Codex）**：由父会话拉起的独立干净 worktree 会话，固定使用 `gpt-6.2-sol` `ultra`，承担契约红灯编写、固定 SHA 独立验收与 PR 合并前跨模块整体意图终审。

相关入口：

- [协作约定](spec/governance/working-agreement.md)定义 8 阶段交接、混合红灯节奏与交付门禁。
- [Orca 编排规范](docs/agents/orchestration.md)定义 6 类子会话路由、权威上下文、审批红线与失败四分类。
- [工单约定](docs/agents/issue-tracker.md)和[分诊标签](docs/agents/triage-labels.md)定义状态与交付入口。
- [技能索引](.agents/skills/README.md)指向父编排入口 `implement-spec` 与子会话入口 `implement`（须显式读取本检出的文件）。
- [测试约定](tests/README.md)和[OCR 审查](docs/agents/open-code-review.md)提供验证与代码审查入口。
