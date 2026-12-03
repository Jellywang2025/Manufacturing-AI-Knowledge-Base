---
name: implement-spec
description: 版本父编排会话（推荐 Codex gpt-6.2-astra ultra/xhigh，或 Antigravity）在独立工作树中按 8 阶段编排交付整份已确认 Spec：遵循本次选定的授权模式，调度 POC、Codex ultra 契约红灯、并行 Codex xhigh 编码与零 DeepSeek OCR 审查、Codex ultra 独立验收与跨模块终审、单一集成 PR、Codex CI 监控与收尾清理。
disable-model-invocation: true
---

# 交付一份 Spec（版本父编排入口）

由独立工作树中的 **版本父编排会话（推荐 Codex `gpt-6.2-astra` `ultra`/`xhigh`，或按需选用 Antigravity）** 执行。开工前读取 [协作约定](../../../spec/governance/working-agreement.md)、[Orca 编排规范](../../../docs/agents/orchestration.md) 与当前版本的 Spec 及工单图，先确认启动提示词中老板选定的**授权与阶段汇报模式**（严格门禁 / 半自动 / 全流程临时授权），并执行 `<ORCA> skills get orchestration`。

1. **阶段 1 确认与有界 POC**：核对老板已明确批准的 Spec 与拆票计划。若存在未证实的外部假设（CLI/OAuth/系统行为），先派单层有界 `Codex` POC 子会话（`--worktree new-child`）验证并回传证据；POC 代码绝不直接合入。未获老板批准设计前不得开工。
2. **阶段 2 建立 Run 与任务 DAG**：在专属 Spec 集成分支（`feat/spec-<版本号>`）上用 `orca orchestration run-create --environment local` / `task-create --deps` 建立依赖图，写好含权威原件路径、已否决方案与所有权边界的 `--spec-file`。仅当无未决契约依赖且文件所有权不冲突时并行派发（每批不超过 4 路），原子级变更不强拆。
3. **混合模式 · 契约红灯（`Codex ultra`）**：对有明确公开契约或界面行为的就绪票，拉起独立 worktree 的 `Codex`（`gpt-6.2-sol` `ultra`）测试官子会话编写契约红灯测试；核实 `RED_READY`（或带覆盖证据的 `ALREADY_PASSES`）后按当前授权模式（严格门禁下经老板审批）固化交接 SHA。
4. **阶段 3 派发编码子会话（`Codex xhigh` / 升格 `ultra`）**：按 [implement](../implement/SKILL.md) 规范派发独立 worktree 编码子会话，完成实现、TDD 自测与 [OCR 委托 + Codex 审查](../../../docs/agents/open-code-review.md)（零 DeepSeek）。收到 `ask` 时先用中文整理选项向老板请示再 `reply`；收到 `worker_done` 后核查 Diff 与证据，按当前授权模式集成进 Spec 分支，并保留子会话 worktree 现场。
5. **阶段 4 独立验收与跨模块终审（`Codex ultra`）**：在固定候选 SHA 上拉起全新干净 worktree 的 `Codex`（`gpt-6.2-sol` `ultra`）子会话执行单票独立验收；全部子票集齐后，由 `Codex` `ultra` 对照原始需求、已批 Spec、完整集成 Diff、测试与执行偏差做一次**最终跨模块整体意图终审**。发现缺陷优先 `send` 唤醒原责任编码子会话修复，返修后按影响范围复扫审查并复验。
6. **阶段 5~6 单一集成 PR 与 CI 闭环**：本地统一检查全绿后，按当前授权模式（严格门禁下先报老板审批）提交、推送并创建/更新单一集成 PR。跟进线上 CI 直至必需检查全绿（可按需启动只读 `Codex` `gpt-6.2-astra` `medium` 监控子会话），任何失败按四分类记录；代码改动引起的失败唤醒原编码子会话修复并再次按授权推送。
7. **阶段 8 验收汇报与收尾清理**：向老板提交完整验收清单、剩余风险与可清理子会话/worktree 清单（显式标注阶段 1 POC 会话）；严格门禁/半自动模式下待老板同意后再合入与清理，全流程临时授权模式下于 CI 全绿合入 `main` 后执行归档、关票与 `worker-release` / `worktree rm` 并附上最终实测证据汇报。
