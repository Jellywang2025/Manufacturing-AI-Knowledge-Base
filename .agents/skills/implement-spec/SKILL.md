---
name: implement-spec
description: 版本父编排会话（推荐 Codex gpt-6.3-astra ultra/xhigh，或 Antigravity）在独立工作树中按 8 阶段编排交付整份已确认 Spec：遵循本次选定的授权模式，调度 POC、Codex ultra 契约红灯、并行 Codex xhigh 编码与零 DeepSeek OCR 审查、Codex ultra 独立验收与跨模块终审、单一集成 PR、Codex CI 监控与收尾清理。
disable-model-invocation: true
---

# 交付一份 Spec（版本父编排入口）

由独立工作树中的 **版本父编排会话（推荐 Codex `gpt-6.3-astra` `ultra`/`xhigh`，或按需选用 Antigravity）** 执行。开工前读取 [协作约定](../../../spec/governance/working-agreement.md)、[Orca 编排规范](../../../docs/agents/orchestration.md) 与当前版本的 Spec 及工单图，先确认启动提示词中老板选定的**授权与阶段汇报模式**（严格门禁 / 半自动 / 全流程临时授权；临时授权仅限当期版本、绝不自动延续，且强制绑定**单切片/单项返修 > 3 轮或 Docker/环境崩溃 ≥ 2 次即熔断汇报**），并执行 `<ORCA> skills get orchestration`。

1. **阶段 1 确认、指标口径核对与有界 POC**：核对老板已明确批准的 Spec 与拆票计划，确认涉及耗时、加载、并发的 AC 均已写明**测试环境（常驻态/冷态）+ 统计达标线（如 P95/P99 + 单笔硬上限）**，杜绝一刀切零长尾。若存在未证实的外部假设（CLI/OAuth/框架兼容/系统行为），先派单层有界 `Codex` POC 子会话（`--worktree new-child`）验证并回传证据；POC 代码绝不直接合入。未获老板批准设计前不得开工。
2. **阶段 2 轻量资源体检、建立 Run、冻结契约与任务 DAG**：在专属 Spec 集成分支（`feat/spec-<版本号>`）上先做**本机磁盘与 Docker 轻量资源体检**，再**冻结唯一线性 Alembic 迁移号序列（禁双头撞号）与跨切片共享接口签名**，随后用 `orca orchestration run-create --environment local` / `task-create --deps` 建立依赖图，写好含权威原件路径、已否决方案与所有权边界的 `--spec-file`。仅当无未决契约依赖且文件所有权不冲突时并行派发（每批不超过 4 路），原子级变更不强拆。
3. **分级门禁 · 契约红灯（`Codex ultra`，仅高危核心红线票）**：仅对 Spec 中标明的高危权限越权、财务算账/防重、外部防误写红线票，拉起独立 worktree 的 `Codex`（`gpt-6.2-sol` `ultra`）编写契约红灯并固化交接 SHA；常规功能/前端/导出/列表票跳过独立红灯，直接进入阶段 3 由编码子会话自带 TDD 自测推进。
4. **阶段 3 派发编码子会话（`Codex xhigh` / 升格 `ultra`）**：按 [implement](../implement/SKILL.md) 规范派发独立 worktree 编码子会话，完成实现、切片 TDD/定向集成自测与 [OCR 委托 + Codex 审查](../../../docs/agents/open-code-review.md)（零 DeepSeek）。收到 `ask` 时先用中文整理选项向老板请示再 `reply`；收到 `worker_done` 后核查 Diff 与证据，按当前授权模式集成进 Spec 分支，并保留子会话 worktree 现场。
5. **阶段 4 轻检集成、同类一次清零与唯一版本级跨模块终审（`Codex ultra`，分工去重）**：取消逐票重复拉起 `ultra` 独立验收；父会话集成全部子票后仅执行静态检查（`ruff` / `pyright` / 治理检查）、定向/分片快检与跨切片交界回归（不重复跑重型全量慢检/多容器/全页浏览器矩阵）。随后在固定候选 SHA 上拉起全新干净 worktree 的 `Codex`（`gpt-6.2-sol` `ultra`），承担全量快检 + 全量慢检/多容器/E2E/Golden Eval，对照原始需求、已批 Spec、完整集成 Diff 与总账勾销项执行**一次跨模块整体意图终审**。发现缺陷优先 `send` 唤醒原责任编码子会话修复并复验；**遇架构/测试共性问题（如 SQLite 异步写锁、前端框架兼容警告），强制先全仓扫描同类用例一次性打包清零再提交终审和 CI，禁止打地鼠；单切片或单项返修超过 3 轮或 Docker/环境崩溃 ≥ 2 次必须立刻熔断并带证据向老板汇报**。
6. **阶段 5~6 单一集成 PR 与零妥协分层 CI 闭环**：严禁在测试中降低生产级 Argon2 密码参数换取速度；180 秒快检红线锚定在线上分片 CI（本机开发期以受影响切片快测为主），纯文档/归档 PR 跳过重型 CI 仅跑 `governance`（含 PR 格式硬门禁）。必需检查通过后按当前授权模式提交、推送并按仓库 A 档模板通过 `--body-file` 创建/更新单一集成 PR；合入前确保线上 `fast` + `slow` CI 全绿，任何失败按四分类记录并遵循同类一次清零原则唤醒原编码子会话修复。
7. **阶段 8 验收汇报、整树清理与定向资源回收**：向老板提交完整验收清单、剩余风险与可清理子会话/worktree 清单（显式标注阶段 1 POC 会话）；严格门禁/半自动模式下待老板同意后再合入与清理，全流程临时授权模式下于 CI 全绿合入 `main` 后执行归档、关票与 `worker-release` / `worktree rm`；收尾时执行轻量磁盘与 Docker 体检，**仅定向回收本版本临时容器、无用卷及 `E:\Temp\ai-coding` 下本版本大体积产物，绝不误伤其他项目镜像**，并附上最终实测证据汇报。
