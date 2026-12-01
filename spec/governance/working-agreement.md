# Antigravity × Codex（Orca 多会话编排）协作约定

1. **阶段 1 · 需求设计与有界 POC**：Antigravity 父会话与老板确认公开行为、规格版本、验收编号与已否决方案。凡涉及未证实的外部假设，冻结 Spec 前由父会话派生单层、有界的 Codex POC 子会话（独立 worktree）证伪/证实并回传证据；POC 代码**严禁直接合入生产分支**。未获老板明确批准详细设计与计划前，严禁进入实现阶段。
2. **阶段 2 · 拆票与防过度拆分**：Antigravity 从已确认 Spec 拆出可独立验收的切片工单，写明 Spec 提交 SHA、AC 编号、`In/Out of Scope`、文件所有权、依赖与权威原件路径（含已被否决的备选方案）。仅当子任务无未决契约依赖且文件修改面不冲突时才并行；原子级切换不得强行拆分制造不可用中间态。一份 Spec 共用一个集成分支与一个面向 main 的单一集成 PR。
3. **混合模式 · 契约红灯（`Codex ultra`）**：对有明确公开契约或界面行为的票，实现前由父会话在独立 worktree 启动 `Codex`（`gpt-6.2-sol` `ultra`）测试官子会话编写公开入口契约测试并记录基线；确认 `RED_READY` 后经老板批准固定交接提交。`ALREADY_PASSES` 须附真实覆盖证据，`BLOCKED` 须写明原因。
4. **阶段 3 · 编码实现与 OCR 审查**：父会话按依赖并行（最多约 4 路）或串行启动 Codex 编码子会话（常规 `gpt-6.2-sol` `xhigh`，架构判断/疑难诊断升格 `ultra`），各占独立 worktree。编码子会话直读权威原件，完成实现、TDD 自测并在干净候选树完成 [OCR 审查](../../docs/agents/open-code-review.md)（DeepSeek Flash）及发现处置。遇模糊点禁止脑补，须通过 `orca orchestration ask` 带选项回报父会话。
5. **阶段 4 · 独立验收与跨模块终审（`Codex ultra`）**：父会话核对差异并经老板批准集成至 Spec 分支后，基于固定 SHA 启动全新干净 worktree 的 `Codex`（`gpt-6.2-sol` `ultra`）执行单票独立验收；全部子票集齐后由 `Codex` `ultra` 对照原始需求、已批 Spec、完整集成 Diff、测试与偏差执行一次**最终跨模块整体意图终审**。若产出变化，按影响范围重跑测试、OCR 复扫并复验。
6. **阶段 5~6 · 单一集成 PR 与 CI 门禁闭环**：本地统一检查全绿且获老板明确审批后，由父会话提交、推送并创建/更新单一集成 PR。跟进 CI 直至必需检查全绿（可按需启动只读 Antigravity 监控子会话），任何失败按 [Orca 编排规范](../../docs/agents/orchestration.md) 做四分类；改动引起的失败优先 `send` 唤醒原责任 Codex 编码子会话原地修复。
7. **阶段 8 · 审批红线、证据留档与经批准清理**：详细设计获批不代表批准 `commit` / `push` / 提 PR / 重跑 CI / 清理 worktree。完整会话记录留本机，公开工单与 PR 仅引用脱敏后的命令结果（如实区分 `pass` / `fail` / `skip` / `not-run`）、公开 SHA 与证据摘要。全部子会话与 worktree 保留至门禁全绿与验收完成，仅在老板明确批准后统一释放与清理并关闭关联子 Issue。
