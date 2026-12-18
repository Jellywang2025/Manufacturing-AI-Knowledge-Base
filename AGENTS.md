# 项目协作入口

老板确认需求、公开行为与验收口径，并对 Git 集成、推送、PR 及工作树清理行使最终审批权（可在启动版本父会话时按需选择严格门禁、半自动或全流程临时授权）。

本项目采用 **Orca 多会话父子编排（Antigravity × Codex × OCR 委托审查）**：

- **项目总统筹会话（Antigravity / Gemini Neon · 🏠 主工作树 `main`）**：老板日常高频主沟通总控台，承担全局业务与技术讨论、调研、方案定案、`grill → to-spec → to-tickets`、进度巡检与发版复盘；保持主工作树干净在 `main`（不在主树切功能分支混跑编码），每当一个版本（如 `0.0.1`）定版入库后，先弹窗请老板选定执行引擎与授权模式，再拉起独立顶层工作树「`<版本号> 父会话统筹`」。
- **版本父编排会话（推荐 Codex `gpt-6.3-astra` `ultra`/`xhigh`，或按需选用 Antigravity · 独立工作树 `feat/spec-<版本号>`）**：该版本执行期的主沟通窗口，以独立顶层工作树（`--no-parent`）专注承担该版本端到端交付，通过 `orca orchestration` 统筹全部独立 worktree 子会话（阶段 1 有界 POC、契约红灯、编码实现、独立验收与跨模块终审、CI 监控与修复），严格遵循本次启动时老板选定的授权模式，合入 `main` 后按授权或经批准整棵树清理。
- **编码实现子会话（Codex）**：在独立 worktree 内完成实现、TDD 自测与基于 Codex 额度的 OCR 差异审查（常规 `gpt-6.2-sol` `xhigh`，架构难题升格 `ultra`）；禁止直接向老板发问、私自提 PR 或再派生子会话，遇歧义通过 `ask` 带选项回报父会话。
- **独立测试官与跨模块终审子会话（Codex）**：由父会话拉起的独立干净 worktree 会话，固定使用 `gpt-6.2-sol` `ultra`，按**分级门禁提速策略**仅承担高危安全/算账/防误写红线的契约红灯，以及全部切片集齐后的**版本级跨模块整体意图终审**（常规切片取消逐票 `ultra` 复验）。

相关入口：

- [协作约定](spec/governance/working-agreement.md)定义 8 阶段交接、混合红灯节奏、交付门禁与 6 条仓库级新协作铁律。
- [开源组件锁定清单](docs/tech-lock.md)定义强制复用白名单（违规手搓一票否决）、轻量化负面清单与严禁外包的自研护城河。
- [V1 复盘与演进总控地图](docs/review/00-review-index.md)沉淀 7 张专题桌已锁定决议，对应 [ADR-0006](docs/adr/0006-ontology-core-harness-and-event-driven-hitl.md) 与 [ADR-0007](docs/adr/0007-four-container-worker-tech-lock-and-eval-governance.md)。
- [Orca 编排规范](docs/agents/orchestration.md)定义 7 类会话路由、双选择题派发规范、权威上下文、审批红线与失败四分类。
- [工单约定](docs/agents/issue-tracker.md)和[分诊标签](docs/agents/triage-labels.md)定义状态与交付入口。
- [技能索引](.agents/skills/README.md)指向父编排入口 `implement-spec` 与子会话入口 `implement`（须显式读取本检出的文件）。
- [测试约定](tests/README.md)和[OCR 审查](docs/agents/open-code-review.md)提供验证与零 DeepSeek 代码审查入口。

## 强制研发交付铁律（自 `Spec-04a` 起全域生效）

1. **专题分桌解耦先行**：业务功能（What/Why）→ 架构边界（分层/本体/Harness）→ 技术选型（Tech Lock）依次冻结，单份规格或讨论不混谈跨层细节。
2. **强制 `Tech Lock` 一票否决**：所有编码子会话须严格遵循[开源组件锁定清单](docs/tech-lock.md)，跳过白名单私自手搓薄轮子在 OCR 审查与 `ultra` 终审阶段直接打回。
3. **「机制 + 双异构实例」反硬编码**：凡声称可复用的引擎机制（本体对象/接口、多指标裁决、HITL 提案卡、数据体检等），验收必须同时跑通至少 2 个不同结构的实例。
4. **全局基础生命周期、全站历史可查与列表 DoD**：凡实体管理页默认必含完整 CRUD + 停用/逻辑删除 + 搜索筛选分页 + 权限回收验证；凡产生版本、批次、体检、审批草案、人工补录/校准或审计记录的模块，默认必含完整历史列表、时间/状态筛选分页与详情/Diff 表单；严禁模块间循环依赖与跨层直接调用 HTTP 路由函数。
5. **黄金沙箱同步验收**：每次 Spec 交付须同步维护一键实景演示工作空间与跨页业务导流，验收须覆盖真实沙箱端到端业务旅程，而非仅靠临时内存无头单测。
6. **先还底座债、再叠新业务 + AI 评测门禁 + 务实提速边界**：优先完成底座解耦与生态替换再叠加大型新业务；凡换模型、改 Prompt、改检索或上新分析场景，须跑通 Golden Eval 回归回放集并留档对比；安全严守入口鉴权/查询权限注入/提交前新鲜度重检三道铁闸，严禁为毫秒级流式中途撤权魔改 SDK 内部类或跨外部 HTTP 持 DB 锁；单期严控 3–5 切片并执行 `fast/slow` 分层 CI。
