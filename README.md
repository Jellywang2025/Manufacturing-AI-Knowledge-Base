# Antigravity × Codex（Orca 多会话编排）项目协作

本项目采用 **Orca 多会话父子编排（Antigravity × Codex × 零 DeepSeek OCR 委托审查）**：主工作树 `main` 上的 **Antigravity（Gemini Neon）** 作为总统筹会话承担需求澄清、架构定案、Spec 编写、拆票与全局监督；版本执行期拉起独立顶层工作树父会话（推荐 Codex `gpt-6.2-astra` 或按需 Antigravity），通过 `orca orchestration` 派发独立 worktree 的 **Codex** 子会话完成有界 POC、契约红灯、编码实现（`gpt-6.2-sol` `xhigh` + 零 DeepSeek OCR 委托审查）与独立验收/跨模块终审（全新干净 worktree `gpt-6.2-sol` `ultra`）。

- [协作入口](AGENTS.md)是父会话与所有子会话开始工作的总入口（含 6 条强制研发交付铁律）。
- [Orca 编排规范](docs/agents/orchestration.md)定义 7 类会话路由、双选择题派发、权威长上下文、审批红线与失败四分类。
- [开源组件锁定清单](docs/tech-lock.md)与[V1 复盘与演进总控地图](docs/review/00-review-index.md)记录已锁定的 7 桌演进决议与强制开源白名单。
- [规格索引](spec/README.md)包含协作规则、规格模板和生命周期。
- [测试约定](tests/README.md)包含红灯契约、测试职责、诚实回执和 CI。
- [文档索引](docs/README.md)指向工单约定、Orca 编排规则、OCR 审查和验收报告。

使用 Git Bash 从仓库根目录运行 `bash scripts/check-governance.sh`，检查文档入口、本地链接、规格归档状态、根目录临时项和 Git 差异空白。GitHub Actions 在 PR 中运行同一检查。首个业务切片选定技术栈后，将静态检查和全量测试接入 CI。
