# 项目文档

- [领域术语表](../GLOSSARY.md)统一本项目的业务与治理语言。
- [V2 完整产品需求文档（三中心 + 开放式 HITL）](PRD-v2.md)按 `awesome-copilot@prd` 五章标准定义 V2 三中心融合、`[ENHANCE FR-01~12]` + `[NEW FR-13~18]` 验收标准、4 套 AI 评测门槛、风险缓解与 `Spec-04~07` 路线图。
- [V2 全量决议 × Spec 追踪勾销总账](review/02-v2-traceability-ledger.md)将 7 桌 33 项决议、专家会诊 8 项合约与 `PRD-v2` 18 项模块 100% 绑定至 `Spec-04 ~ 07`（0 悬空）。
- [V1 现状沉淀 PRD](PRD.md)基于 `Spec-01~03` 与真实代码反向核查形成的事实基线需求文档（`FR-01` ~ `FR-12`）。
- [V1 复盘与演进总控地图](review/00-review-index.md)记录 2026-12-15 全部 7 张专题桌已锁定决议及 [V1 事实账本](review/01-v1-fact-audit.md)。
- [强制开源组件锁定清单（Tech Lock）](tech-lock.md)锁定禁止手搓的开源白名单、轻量化负面清单与严禁外包的自研护城河。
- [V1 产品需求与规划蓝图](product-blueprint-v1.md)记录截至 2026-12-02 已确认的 FDE 产品定位、硬工具与软治理设计、OTC 规则、文档权限与分期路线图。
- [视觉与交互设计规范](visual-design-spec.md)锁定「精密工业白」配色 Token、严格三级字重纪律、双视角导航、三档响应式断点及 5 大招牌页规范。
- [技术架构与部署规范](tech-architecture.md)锁定单机轻量化架构、双形态网络拓扑、类芋道基础设施模型、三维统一权限与分层 OCR 流水线（`Spec-04` 起叠加 [ADR-0006](adr/0006-ontology-core-harness-and-event-driven-hitl.md) 与 [ADR-0007](adr/0007-four-container-worker-tech-lock-and-eval-governance.md) 演进）。
- 架构与范围决策（ADR）：
  - [ADR-0001：共性底座 + 行业模板 + 单厂定制](adr/0001-fde-common-core-with-template-and-customization.md)
  - [ADR-0002：先落仓归集治理再向外暴露受控 MCP](adr/0002-local-warehouse-ingestion-and-outbound-mcp.md)
  - [ADR-0003：FDE 过程档案隔离与企业文档双层显式权限](adr/0003-fde-process-archive-isolation-and-document-acl.md)
  - [ADR-0004：3 容器轻量化技术栈与借力官方模板/芋道基础设施](adr/0004-three-container-stack-and-yudao-inspired-rbac.md)
  - [ADR-0005：统一三维权限治理（UI/MCP 同源鉴权）与分层 OCR 流水线](adr/0005-unified-three-dimensional-permission-and-tiered-ocr.md)
  - [ADR-0006：可复用本体内核（`ontology_core`）、独立 Harness 控制层与事件驱动 HITL 架构](adr/0006-ontology-core-harness-and-event-driven-hitl.md)
  - [ADR-0007：4 容器独立 Worker 拓扑、开源组件锁定（Tech Lock）、可信 AI 评测与安全运维闭环](adr/0007-four-container-worker-tech-lock-and-eval-governance.md)
- [GitHub 工单约定](agents/issue-tracker.md)说明工单、依赖和提交证据的入口。
- [分诊标签](agents/triage-labels.md)统一 Issue 的处理状态。
- [领域文档约定](agents/domain.md)说明术语与架构决策的维护位置。
- [Orca 编排规范](agents/orchestration.md)说明多会话编排 7 类会话路由、双选择题派发、权威上下文、审批红线与失败四分类。

接口说明和需要长期查阅的验收报告随首个对应切片在本目录新增，并链接至相关 Spec 或 PR。日常 PR 留简明的验收结论与 CI 结果。形成关键架构取舍时，在 `docs/adr/` 记录决定和理由。

代码差异通过 [Open Code Review](agents/open-code-review.md) 审查。
