# Spec-06a：可复用本体内核（`ontology_core`）、通用多指标裁决与交付承诺/多主体

- 名称：`ontology-core-multi-metric-and-commitments`
- 版本：`0.0.6a`
- 状态 `archived`
- 确认记录：2026-12-15 老板确认桌 2（`D2.1/D2.5`）、专家会诊（`EX-A2/EX-A4`）与 [PRD-v2](../../docs/PRD-v2.md)；2026-12-18 老板拍板将原 `Spec-06` 拆分为 `06a`（数据与语义内核）+ `06b`（规则/指导书 + Harness + 双实例 HITL + 三平台 IM 同步直批）以降低单期耦合与加速交付。
- 2026-12-29 老板批准归档 0.0.5 并冻结 Spec-06a（0.0.6a）进入实施。

## 目标和范围

基于 `Spec-04a` 已清零循环依赖的 PostgreSQL raw schema 与 `Spec-05` 已一步到位落地的三中心 `ProLayout` 前端骨架，专注于数据中心与业务履约的核心语义建模升级：在仓库内剥离强边界可复用的 `ontology_core` 子包，落地 5 大通用能力接口、声明式通用多指标裁决中心、单对象极轻量表单，并在 `otc_domain_pack` 中补齐「对外交付承诺」四日隔离与「签约客户 / 付款主体（第三方代付拆单防重）/ 联系人」多主体建模。

- **本轮覆盖（版本 `0.0.6a` · 3 个内聚切片）**：
  1. **`ontology_core` 仓库内强边界独立子包剥离（`D2.1`）**：
     - 将 `backend/app/modules/ontology/` 按 4 层边界重构为仓库内强边界独立子包 `ontology_core`（通过 `DataCatalogPort` / `IdentityDirectoryPort` 反转依赖，零反向 import `ingestion`/`system`/PG raw 具体表、对外暴露唯一公开 `OntologyQueryFacade`，具备独立单测包）+ 插件化 `otc_domain_pack`（行业包）+ 宿主适配层；
     - 彻底屏蔽 `raw_*` 等底层技术映射对象，确保业务员与智能体第一眼看到的是有效业务单据。
  2. **5 大通用能力接口、通用多指标裁决中心与极轻量单对象表单（`ENHANCE FR-05/06`、`EX-A4`）**：
     - 遵循 Palantir 九检四原则在 `ontology_core` 抽象 5 大通用能力接口：`Reconcilable`（可核对）、`Supplementable`（可补录）、`RulableMetric`（可裁决指标）、`EvidenceLinkable`（可挂接原文）、`CommitmentTrackable`（可追踪承诺）；支持 FDE 可视化新增/编辑自定义业务对象与关系，画布引入 `dagre/elkjs` 自动排布；
     - 彻底拔掉 `delivered_quantity` 硬编码，落地声明式 `MetricSpec` 通用多指标裁决中心（支持交付数量、签约额、净回款额、逾期金额、准交率等任意指标，支持同屏并列合法双曲线如签约额 vs 净到账）；
     - 围绕已定义业务对象支持 FDE 可视化生成「极轻量表单页」，严格封顶为：**单对象平铺表单 + 必填/数值/日期/枚举基础校验 + 完整继承所属对象数据权限**（严禁演化为多级主子表复杂审批低代码平台）。
  3. **对外交付承诺一等对象与多主体分拆建模（`NEW FR-14`、`D2.5`、`EX-A2`、`PR-05`）**：
     - 独立建模「对外交付承诺」，严格隔离「供应商确认交期 / 工厂预计完工日 / 物流在途日 / 客户收货承诺日」四日；支持销售/计划专员登记客户主动改期为「协商变更（保留原承诺日对比，不判我方违约）」及部分发货分段进度展示；
     - 在 `otc_domain_pack` 中拆清「签约客户（合同责任方）」「联系人/经办人（有时效，离职不改历史合同主体）」「付款主体（支持第三方代付）」；财务专员处理第三方代付时，支持一笔银行流水凭依据拆单认领至多张合同、分摊合计不超实到金额、按唯一流水号硬防重复核销；预留「一单多品订单行」扩展对象位；同步在「华兴精密机械」一键沙箱中补齐该交付承诺与第三方代付数据。
- **延后处理**：
  - 知识中心规则库（M3）/指导书库（M4）、独立 Harness、双实例 STOP 提案卡与飞书/钉钉/企微三平台组织同步及聊天窗直批 → 见 [Spec-06b](../archived/06b-rules-harness-hitl-and-im-sso.md)（`0.0.6b`）；
  - 外部主流系统受控动作、透明三步举一反三、订单毛利副场景与迁厂包 → 见 [Spec-07](../implement/07-external-actions-free-exploration-and-margin-pack.md)（`0.0.7`）。

引用术语与决策：[PRD-v2](../../docs/PRD-v2.md)、[ADR-0006](../../docs/adr/0006-ontology-core-harness-and-event-driven-hitl.md)、[Tech Lock](../../docs/tech-lock.md)、[65 项追踪总账](../../docs/review/02-v2-traceability-ledger.md)。

## 业务行为和验收

| 验收编号 | 关键用例与前置状态 | 公开入口与输入 | 可观察的预期结果 | 验证方式 |
| :--- | :--- | :--- | :--- | :--- |
| AC-01 | `ontology_core` 独立子包解耦与零反向依赖：静态依赖图检查 + 独立运行 `ontology_core` 单元测试 | 运行依赖守门脚本与 `ontology_core` 独立单测套件；登录前端核查三中心业务视图 | `ontology_core` 零反向依赖 `ingestion`/`system`/PG raw 具体实现，所有下游 100% 经 `OntologyQueryFacade` 访问；全仓模块循环依赖 = 0；企业业务视图不暴露 `raw_*` 技术表 | 依赖图自动化检查 + 子包独立单测 + 前端核查 |
| AC-02 | 5 大能力接口、通用多指标裁决与极轻量单对象表单：在 OTC 之外新增 1 个自定义测试业务对象并挂载 `Supplementable` 与 `RulableMetric` | FDE 可视化新增自定义对象与关系；分别建立「交付数量（件）」与「签约额 vs 净回款额（元）」两张异构裁决卡；围绕对象生成极轻量补录表单并以不同 `DataScope` 账号填写 | 画布自动排布且自由拖拽；两张异构裁决卡各自独立生效与历史重算，支持同屏双曲线对比；轻表单仅限单对象平铺与基础校验、100% 继承对象权限防越权 | 后端契约测试 + 前端测试 |
| AC-03 | 对外交付承诺四日隔离、协商改期与第三方代付拆单防重（**财务防重核销红线，保留独立 `ultra` 红灯**）：构造 1 张框架合同分批交付（含客户书面改期与部分发货）+ 1 笔 50 万关联公司代付流水冲两张合同（30 万+20 万） | 销售专员记录客户协商改期、录入部分发货；财务专员执行代付拆单认领并尝试超额分摊及用同一流水号二次重复导入认领 | 四日分列不混用；协商改期保留原承诺日对比且不判我方延期；部分发货按分段进度展示；50 万拆单 30 万+20 万合计核平、超额分配报错拦截、同一流水号重复核销 100% 硬拦截 | 独立红灯契约测试 + 前端 E2E 测试 |

### 性能验收口径

在单机 16 GiB 推荐档运行生产构建、常驻四容器、真实 PostgreSQL 和安装版 Chrome，使用同一华兴演示空间及下表固定负载。各组先做 5 次预热，再采正式样本。冷启动、首次建连和分包首载如实单列，常驻态指标按下表判定。以最近秩法逐组计算 P95/P99，并报告单笔最大值和首次失败。业务操作从触发到界面呈现结果计时，含请求、锁等待和渲染。使用独立样本或恢复初始数据，缓存命中、失败和重试须记录，样本不得因超时被剔除。

| AC 编号 | 运行态、计时边界与负载 | 样本量 | P95 上限 | P99 上限 | 单笔硬上限 |
| --- | --- | --- | --- | --- | --- |
| AC-02 画布排布 | 常驻态，单会话，100 个对象节点、200 条关系，从点击自动排布到全部节点在新位置可交互 | 100 次 | 1.0 秒 | 1.5 秒 | 2.0 秒 |
| AC-02 多指标查询 | 常驻态，单会话，同空间 10 万行事实，交付数量与签约额/净回款双曲线分别从发起查询到图表完成渲染 | 每类 100 次 | 3.0 秒 | 4.0 秒 | 5.0 秒 |
| AC-03 代付拆单核销 | 常驻态，单会话，按 50 万流水分到两张合同，从提交到显示核平回执，包含持久化提交和回读 | 100 笔独立流水 | 1.0 秒 | 1.5 秒 | 2.0 秒 |
| AC-03 同流水并发核销 | 常驻态，两个授权会话同时认领同一流水，每个会话独立计时并记录拒绝回执和锁等待。每组恰有一笔成功，账面只有一组分摊 | 100 组，每组 2 笔 | 2.0 秒 | 3.0 秒 | 5.0 秒 |

并发组两个会话分别汇总分位数，成功和预期冲突各自留存笔数。所有组都必须满足原 AC 的权限、金额及防重断言。AC-01 的静态依赖和独立单测按正确性验收。

## 页面与交互原型要点（开发转化视觉 1:1 基准）

本版直接挂载于 `Spec-05` 已建好的三中心 `ProLayout` 声明式 Registry（零壳层重构），对齐 [视觉与交互设计规范 v2.0 第 6 节](../../docs/visual-design-spec.md#6-v2-全景视觉基准原型映射开发转化视觉-11-依据)：
1. **业务中心 · 对外交付承诺与第三方代付认领（`1-3`，专员日常主力页）**：5 列防挤压 `ProTable` 严格隔离四日（供应商确认 / 预计完工 / 物流在途 / 客户承诺），标示客户协商变更对照；右侧 `720px Drawer` 供财务专员处理第三方代付拆单认领与唯一流水校验。
2. **数据中心 · 开放本体与极轻量表单（`3-3`）+ 多指标口径裁决中心（`3-4`）**：FDE 拖拽自动排布开放本体画布并配单对象平铺轻表单；财务总监在 `3-4` 同屏对照签约额与净到账双曲线并签字生效。

## 约束与兼容

- **强制复用校验（Tech Lock）**：画布自动排布用 `dagre/elkjs`、版本 Diff 用 `react-diff-viewer-continued`、前端全量复用 `Spec-05` `ProLayout`/`ProTable`/`DrawerForm`；严禁在 `ontology_core` 中反向 import 任何宿主业务模块。
- **反硬编码双实例声明**：① 多指标裁决以「交付数量（件）+ 签约额/净回款额（元）」双异构指标验收；② 本体能力接口以「OTC 对象 + 1 个自定义测试对象」双实例验收。
- **全局 DoD 自检**：自定义对象、多指标裁决、交付承诺与代付认领均须具备完整 CRUD/停用/筛选分页并接入全站历史追溯总览。
- **阶段 1 有界 POC（开工前复核）**。前置隔离原型已验证 `ontology_core` 的 `DataCatalogPort` / `IdentityDirectoryPort` 协议方向与静态依赖守门方案，结论为有条件可行。父会话须在 0.0.5 合入基线上复核两宿主端口的注入、下游唯一门面、禁止反向依赖和零循环依赖的静态正反例，并留存候选 SHA、命令、退出码和边界。POC 代码隔离在独立 worktree，禁止直接合入产品分支。
- **已被否决的备选方案及原因**：否决现在就强拆独立 Git 仓库/私有 PyPI（仓内强边界子包联调成本最低）；否决将轻表单演化为多级主子表重型低代码平台。

## 切片与证据

本版由独立顶层工作树「`0.0.6a 父会话统筹`」交付。按[协作约定](../governance/working-agreement.md)记录 0 号环境门禁 `PASS`、阶段 1 复核和共享契约冻结回执后，进入编码派发。

| 切片 | 依赖与交付边界 | 文件所有权 |
| --- | --- | --- |
| S1 / AC-01 | 先剥离 `ontology_core`、接入宿主适配器，迁移既有消费方至 `OntologyQueryFacade`。交接端口、公共类型和守卫，保持既有公开行为。 | 核心门面与端口、宿主基础装配、既有调用方迁移、静态依赖门禁及镜像导入验证。 |
| S2 / AC-02 | 基于 S1 的公共契约实现 5 大能力接口、`MetricSpec` 多指标裁决、画布与极轻量单对象表单。用独立样本验证双异构指标。 | 能力和指标实现、裁决与对象配置服务、前端 `frontend/src/features/ontology/` 下的映射、裁决及轻表单。 |
| S3 / AC-03 | 基于同一 S1 契约交付四日隔离、客户协商改期、分段进度、多主体及第三方代付拆单。编码前由独立 `Codex gpt-6.2-sol ultra` 固化财务红灯 SHA，按 `RED_READY` 交接，包含并发争抢、重复流水和超额后整笔失败且零部分入账。 | `otc_domain_pack` 下的承诺与代付业务、专属路由、持久化模型、前端业务页及华兴业务种子。独立测试官拥有红灯契约。 |

- **依赖与合并顺序**。S1 合入本地集成分支并锁定公共契约后，S2 与 S3 可以并行。S3 红灯可先准备，基于冻结契约取得 `RED_READY` 后再派发编码。集成按 `S1 → S2 → S3` 依次合入，最后由父会话统一装配共享入口并跑同案验证。
- **公共契约与共享文件**。S1 将 `DataCatalogPort`、`IdentityDirectoryPort`、`OntologyQueryFacade`、能力注册与 `MetricSpec` 的共享类型、路由与历史投影签名随固定 SHA 交接。复用入口鉴权、查询注入 `PermissionContext`、敏感写提交前新鲜度复查及锁内状态重检。S3 在数据库事务内锁定同一流水、校验分配总额并依唯一流水约束防重。父会话独占 `backend/app/main.py`、`backend/app/modules/history/router.py`、`backend/app/modules/sandbox/service.py`、`frontend/src/features/history/catalog.ts`、`frontend/src/routes/{registry.ts,data.tsx,business.tsx}` 等共享接线文件。S2/S3 提供各自的路由、历史投影与沙箱入口供父会话接入。共享签名变化由父会话先冻结再同步两票。
- **Alembic 线性预留**。当前基线唯一 head 为 `0026_history_panorama_indexes`。S1 按原表原键剥离，预留为零迁移。S2 独占 `0027_ontology_metrics_and_objects`，前驱为 `0026_history_panorama_indexes`。S3 独占 `0028_otc_commitments_and_claims`，前驱为 S2 的 `0027_ontology_metrics_and_objects`。开工前父会话用实际集成基线复核 `alembic heads` 并冻结 revision 和 `down_revision`。如前驱发生变化、S1 确需迁移或 S2 预留未使用，先按合并顺序重排并交接再派发。集成保持单头，禁止并行分叉后补 merge migration。

### 0.0.6a 交付与验收归档

[PR #53](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/pull/53) 已以 [`fc6fdf5cbb1443cc8298f5cf4ddf63cdcc2c54e9`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/fc6fdf5cbb1443cc8298f5cf4ddf63cdcc2c54e9) 合入 `main`。[Milestone `0.0.6a`（#7）](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/milestone/7) 和切片工单 [#50](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/issues/50)、[#51](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/issues/51)、[#52](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/issues/52) 均已关闭。归档同步回填[追踪总账](../../docs/review/02-v2-traceability-ledger.md)的本期技术交付。

- `Codex ultra` 版本级跨模块独立终审在候选 `6a6f67417b9ac980ad55ea260af116d9bc259100` 得出 **PASS（0 P0 / 0 P1 / 0 P2）**。合入前另有一行测试断言提交 [`70e8db47dd5555956c361fe62af4a945633831a5`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/70e8db47dd5555956c361fe62af4a945633831a5)，核对 MCP 口径裁决修复链接保留当前工作空间。
- PR 检查共 18 项，门禁通过。GitHub 汇总为 **16 项成功、2 项条件跳过**，其中[全量 Linux CI](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/actions/runs/52515260516) **8/8 成功**，含 `backend-slow`。合入后的 [`main` CI](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/actions/runs/52520163486) 与 [Governance](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/actions/runs/52520163559) 工作流均成功。
- AC-01 通过本体核心独立运行、唯一门面与零反向依赖守门，三中心业务视图和 MCP 消费路径按本期契约核验。
- AC-02 与 AC-03 性能证据沿用 PR #53 留存的同一华兴空间、生产四容器与安装版 Chrome 正式样本。每组另有 5 次预热，分位数按最近秩法计算。AC-03 正式达标样本取自消除后端 `Facts` 实例缓存内存自环的候选，定向诊断中未再观测到第二代垃圾回收导致的停顿。此前未达标候选、脚本中断与复验过程保留于 PR 正文。

| 验收项 | 正式样本 | P95（ms） | P99（ms） | 最大值（ms） |
| --- | --- | ---: | ---: | ---: |
| AC-02 自动排布（100 节点、200 关系） | 100 次 | 276.3 | 308.1 | 550.4 |
| AC-02 交付数量（10 万行） | 100 次 | 1872.2 | 1979.3 | 1981.3 |
| AC-02 签约额及净回款双曲线（合计 10 万行） | 100 次 | 2025.9 | 2233.8 | 4029.8 |
| AC-03 单会话代付拆单 | 100 笔 | 475.6 | 618.3 | 854.0 |
| AC-03 双会话同流水认领（A） | 100 组中的 A 会话 | 609.2 | 726.0 | 1041.4 |
| AC-03 双会话同流水认领（B） | 100 组中的 B 会话 | 667.0 | 719.3 | 1105.4 |

- AC-03 双会话 100 组均实抓 PostgreSQL 行锁等待，每组 HTTP `201` / `409` 各一，只有一组 30 万元与 20 万元分摊，合计唯一核平 50 万元。同案覆盖四日隔离、协商改期、分段签收、岗位权限和超额零入账。
- 检索增强问答（RAG）60 题黄金评测采用确定性外部响应回放，越权 **0/60**、引用忠实 **44/44**、拒答 **16/16**。
- 老板亲手目视走查待后续安排。未变更的 OCR 黄金集本版未重跑。
