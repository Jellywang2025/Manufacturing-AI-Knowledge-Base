# Spec-03：OTC 经营分析工作台、场景指导书与受控 MCP 出口

- 名称：`otc-analysis-playbook-and-mcp-server`
- 版本：`0.0.3-planned`
- 状态 `planned`
- 确认记录：老板于 2026-12-02 确认业务边界、精密工业白 v3 视觉规范、3 容器技术架构、三维统一权限（5 档 `DataScope` + 敏感指标域 + `Scoped MCP Token` 与 Web 同源鉴权）；前置依赖 `Spec-01 (0.0.1)`、`Spec-02 (0.0.2)`。

## 目标和范围

基于已落仓、已映射、已裁决口径且完成 OCR 挂接合同原文的 OTC 数据与文档底座，交付面向制造企业老板与各部门主管的「精密工业白 v3」经营分析工作台（问数 → 问因 → 问策），并通过「MCP 发布就绪红绿灯」对外暴露与 Web 共享同一套三维权限引擎的标准 MCP Server。

- **本轮覆盖**：
  1. **OTC 指标字典与 `SQLGlot` 双重护栏**：固化框架合同执行率、待发量、已发待签收量、合产未分配量、逾期应收与账龄等核心指标，强制绑定 `Spec-02` 已拍板口径版本；执行 DuckDB 查询前经 `SQLGlot` 拦截所有非只读语句与未授权表列，并按当前用户 5 档 `DataScope` 自动注入组织归属过滤及敏感指标域校验。
  2. **OTC 两类场景分析指导书（Playbook）**：产销履约与延期风险排查、合同执行与逾期回款四步归因（联动展示挂接的合同 PDF 原文及 OCR 坐标锚点）。
  3. **审计级结论与可信声明结构**：每份分析输出强制附带数据自洽校验、口径冲突告警、默认折叠但可展开的「假设与限制」声明、原始单号列表与原文锚点；合产未分配时诚实呈现工单总完工量与“分配待定”。
  4. **MCP 发布就绪红绿灯与标准 MCP Server**：实现红/黄/绿灯门禁；基于 Official Python MCP SDK（支持内网 HTTP/SSE 与本地 stdio）暴露受控查数、场景归因与企业文档检索工具；外部 Agent 必须持 `Scoped MCP Token` 调用，100% 穿透同一套 `PermissionContext`（同工作空间、同 5 档 `DataScope`、同单文件四态 ACL、同未知排除与 FDE 过程档案零可见）并全程落审计日志。
- **延后处理**：
  - 毛利成本与 BOM 缺料呆滞分析模板、设备维修知识空间模板、外部现代云系统 API/MCP 消费连接器 → 见 V2。
  - 审批后的受控业务回写 → 远期另议。

引用术语与决策：[GLOSSARY.md](../../GLOSSARY.md)、[ADR-0001](../../docs/adr/0001-fde-common-core-with-template-and-customization.md)、[ADR-0002](../../docs/adr/0002-local-warehouse-ingestion-and-outbound-mcp.md)、[ADR-0003](../../docs/adr/0003-fde-process-archive-isolation-and-document-acl.md)、[ADR-0004](../../docs/adr/0004-three-container-stack-and-yudao-inspired-rbac.md)、[ADR-0005](../../docs/adr/0005-unified-three-dimensional-permission-and-tiered-ocr.md)、[视觉与交互设计规范](../../docs/visual-design-spec.md)、[技术架构与部署规范](../../docs/tech-architecture.md)。

## 业务行为和验收

| 验收编号 | 关键用例与前置状态 | 公开入口与输入 | 可观察的预期结果 | 验证方式 |
| :--- | :--- | :--- | :--- | :--- |
| AC-01 | 产销履约按部门口径与 5 档 `DataScope` 查数：含框架合同分批订单、按单与合产工单（含未分配） | 董事长（ALL）、战区经理（DEPT_AND_CHILD）、一线业务员（SELF_ONLY）分别查询订单履约 | 按各自身份自动裁剪可见数据盘子；按已确认口径返回指标；未分配合产单诚实报“工单总完工量 + 分配待定”；附原始单号与假设限制 | 契约自动化测试 + 界面复检 |
| AC-02 | 逾期回款跨数文联动归因：某客户逾期未回款且扫描合同 PDF 约定“终验收后开尾款票” | 触发逾期回款场景指导书分析该客户 | 输出发货/开票/回款事实、自洽校验、结论建议与 ECharts 趋势图，并关联引用合同扫描件 OCR 锚点（无文档权者不透出合同条款） | 契约自动化测试 + 界面复检 |
| AC-03 | 数据缺口降级与口径冲突告警：存在已登记的“缺签收日”Data Gap | 执行交付/回款分析或外部 MCP 调用 | 按降级口径出数并在告警区与「假设与限制」醒目标示缺口与替代口径，不伪装完整数据 | 契约自动化测试 |
| AC-04 | MCP 发布就绪红绿灯门禁：构造红灯（主键断裂/未定口径）、黄灯（含缺口）、绿灯场景 | FDE 尝试发布 MCP 工具并由外部 MCP 客户端调用 | 红灯阻断发布并列出待办项；黄灯发布后每次返回强制携带告警与限制；绿灯正常返回带版本与出处的结果 | 契约自动化测试 |
| AC-05 | UI 与 MCP 同源三维权限隔离与只读边界：不同角色签发 `Scoped MCP Token`，探测越权数据、董事长机密合同、FDE 档案与写操作 | 外部 MCP 客户端携带不同 Token 发起查数、文档检索与写入探测，与 Web 端结果逐项比对 | Web 与 MCP 返回的数据范围及文档可见集合 100% 一致；未授权敏感指标与董事长机密合同零泄露；FDE 过程档案零返回；吊销 Token 立即失效；一切写操作被 `SQLGlot` 与服务端硬拒绝 | 契约自动化测试 |

## 约束与兼容

- **视觉与技术约束（已冻结）**：严格遵循 [视觉与交互设计规范](../../docs/visual-design-spec.md)（OTC 经营分析工作台三档响应式布局与 ECharts 图表规范）与 [技术架构与部署规范](../../docs/tech-architecture.md)（SQLGlot + Official Python MCP SDK + `Scoped MCP Token` + 双源加密模型网关）。
- **测试确定性约束**：CI 与契约测试全部使用脱敏 OTC 夹具与确定性模拟模型响应；真实大模型推理效果通过独立有界 POC 验证并留存记录。
- **已被否决的备选方案及原因**：
  - 否决裸大模型自由 Text2SQL 直连生产库（见 ADR-0002）。
  - 否决全局万能 API Key 与免鉴权 MCP 出口（见 ADR-0005）。
  - 否决首期自动回写 ERP/MES 业务单据（见 ADR-0001）。

## 切片与证据

当前处于 `planned` 阶段，待 `Spec-01`、`Spec-02` 验收收口后细化升格为 `implement`。
