# Antigravity × Codex（Orca 多会话编排）项目协作

本项目采用 Orca 原生父子多会话编排：当前 Orca 中的 **Antigravity（Gemini Neon）** 作为唯一面向老板的父编排会话，负责需求澄清、Spec 编写、拆票及全流程监督；有界 POC、契约红灯、编码实现与独立验收/终审均由父会话通过 `orca orchestration` 派发至独立 worktree 的 **Codex** 子会话完成（常规实现使用 `gpt-6.2-sol` `xhigh` 并配 OCR DeepSeek Flash 审查；契约红灯、独立验收与跨模块终审使用全新干净 worktree 的 `gpt-6.2-sol` `ultra` 子会话）。

- [协作入口](AGENTS.md)是父会话与所有子会话开始工作的总入口。
- [Orca 编排规范](docs/agents/orchestration.md)定义 6 类子会话路由、权威长上下文、审批红线与失败四分类。
- [规格索引](spec/README.md)包含协作规则、规格模板和生命周期。
- [测试约定](tests/README.md)包含红灯契约、测试职责、诚实回执和 CI。
- [文档索引](docs/README.md)指向工单约定、Orca 编排规则、OCR 审查和验收报告。

使用 Git Bash 从仓库根目录运行 `bash scripts/check-governance.sh`，检查文档入口、本地链接、规格归档状态、根目录临时项和 Git 差异空白。GitHub Actions 在 PR 中运行同一检查。首个业务切片选定技术栈后，将静态检查和全量测试接入 CI。
