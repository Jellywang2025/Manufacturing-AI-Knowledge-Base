# 项目文档

- [领域术语表](../GLOSSARY.md)统一本项目的业务与治理语言。
- [V1 产品需求与规划蓝图](product-blueprint-v1.md)记录截至 2026-12-02 已确认的 FDE 产品定位、硬工具与软治理设计、OTC 规则、文档权限与分期路线图。
- [视觉与交互设计规范](visual-design-spec.md)锁定「精密工业白」配色 Token、严格三级字重纪律、双视角导航、三档响应式断点及 5 大招牌页规范。
- [技术架构与部署规范](tech-architecture.md)锁定 3 容器轻量化架构（`app` / `postgres` / `minio`）、双形态网络拓扑、类芋道基础设施模型、三维统一权限与分层 OCR 流水线。
- 架构与范围决策（ADR）：
  - [ADR-0001：共性底座 + 行业模板 + 单厂定制](adr/0001-fde-common-core-with-template-and-customization.md)
  - [ADR-0002：先落仓归集治理再向外暴露受控 MCP](adr/0002-local-warehouse-ingestion-and-outbound-mcp.md)
  - [ADR-0003：FDE 过程档案隔离与企业文档双层显式权限](adr/0003-fde-process-archive-isolation-and-document-acl.md)
  - [ADR-0004：3 容器轻量化技术栈与借力官方模板/芋道基础设施](adr/0004-three-container-stack-and-yudao-inspired-rbac.md)
  - [ADR-0005：统一三维权限治理（UI/MCP 同源鉴权）与分层 OCR 流水线](adr/0005-unified-three-dimensional-permission-and-tiered-ocr.md)
- [GitHub 工单约定](agents/issue-tracker.md)说明工单、依赖和提交证据的入口。
- [分诊标签](agents/triage-labels.md)统一 Issue 的处理状态。
- [领域文档约定](agents/domain.md)说明术语与架构决策的维护位置。
- [Orca 编排规范](agents/orchestration.md)说明 Antigravity 父会话编排 6 类独立 worktree 子会话的规则、模型路由与审批红线。

接口说明和需要长期查阅的验收报告随首个对应切片在本目录新增，并链接至相关 Spec 或 PR。日常 PR 留简明的验收结论与 CI 结果。形成关键架构取舍时，在 `docs/adr/` 记录决定和理由。

代码差异通过 [Open Code Review](agents/open-code-review.md) 审查。
