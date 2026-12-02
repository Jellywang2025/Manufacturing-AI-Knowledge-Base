# Spec-01：共性底座骨架、FDE 入企里程碑核对表与 OTC 落仓体检

- 名称：`core-fde-checklist-and-otc-ingestion`
- 版本：`0.0.1`
- 状态 `archived`
- 确认记录：老板于 2026-12-02 确认业务蓝图、精密工业白 v3 视觉规范、3 容器轻量化架构、借力官方模板/芋道基础设施方案、三维统一权限模型与 4 项非功能边界，正式约定版本号 `Spec-01 = 0.0.1` 并批准移入 `spec/implement/` 投入实现（同时授予 `0.0.1` 交付阶段全流程临时批准，由独立「0.0.1 父会话统筹」派发子会话完成全量实现）。

## 目标和范围

为 FDE（前线部署工程师）交付「制造业 AI 知识中心」可一键启停的 **3 容器最小共性底座**，跑通“首次部署引导 → 建企业工作空间与组织权限 → 仅 FDE 可见的里程碑核对表留痕 → 导出 OTC 最小取数清单 → 关系库只读/Excel 双轨落仓至工作空间独立 DuckDB 与 MinIO → 六维自动体检与白话核对单 → Data Gap 登记与极简补录回传”的前道治理完整闭环。

- **本轮覆盖（版本 `0.0.1`）**：
  1. **3 容器工程与一键运维骨架**：Monorepo（`backend/` + `frontend/` + `deploy/`），Docker Compose 一键拉起 `app` + `postgres (pgvector)` + `minio`（仅 `app` 暴露 HTTP 端口），附带 `.env.example` 与 `backup.sh / restore.sh` 一键全量备份恢复脚本。
  2. **类芋道基础设施与三维权限骨架**：落地 `sys_workspace`、`sys_dept`（含 `ancestors` 祖级路径）、`sys_user`、`sys_role`（含 5 档 `DataScope` 元数据）、`sys_permission`、`sys_dict_*`、`sys_config`、`sys_mcp_token`（Scoped Token 管理与吊销）、`sys_audit_log`；默认关闭公开注册并经 `.env` 引导首位 FDE 超管；建立唯一服务端 `PermissionContext` 鉴权框架。
  3. **双源加密系统设置与模型网关基础**：支持 `.env` 默认读取并在「系统设置」后台加密覆盖大模型配置（Fernet 加密存库、接口脱敏展示、一键连通测试，CI 走确定性模拟响应）。
  4. **FDE 入企治理里程碑核对表（精密工业白 v3 响应式界面）**：仅 `is_fde_admin=true` 可见；新建工作空间自动克隆标准 OTC 里程碑模板；支持核对项 CRUD、内置操作指引、打勾自动留痕（完成人/时间）、过程备注与过程附件上传/下载/删除（物理存入 MinIO `fde-archive/{ws_id}/`），并与企业普通角色接口硬隔离。
  5. **OTC 最小取数清单与双轨落仓**：按岗位（销售/生产/仓库/财务）生成并导出 OTC 最小取数清单；支持上传 Excel/CSV 包（原始文件存 MinIO `raw-uploads/{ws_id}/`）或配置只读关系库连接（凭据 Fernet 加密，只读校验），数据落入 `data/duckdb/{workspace_id}.duckdb` 原始层并强制附加 `source_system`、`raw_doc_no`、`ingest_batch_id`、`ingested_at`。
  6. **六维自动体检、白话核对单与 Data Gap 闭环**：基于内置脱敏 OTC 夹具与真实入仓数据自动执行六维体检（完整性/一致性/及时性/准确性/唯一性/关联对齐率），抽样生成经办人可读的「白话核对单」（支持导出与回填确认）；支持登记 Data Gap（含降级说明）、导出最小列数 Excel 补录模板并回传落仓。
- **延后处理**：
  - 可视化对象-表映射（React Flow + YAML）、口径裁决卡、企业文档知识空间四态 ACL、4 步分层 OCR 扫描件解析与合同对象挂接 → 见 `Spec-02`（`0.0.2`）。
  - OTC 经营指标字典、SQLGlot DataScope 查数护栏、场景分析指导书、MCP 发布就绪红绿灯与对外 MCP Server 工具执行 → 见 `Spec-03`（`0.0.3`）。
  - 毛利成本、BOM 缺料、设备维修等扩展行业模板与 AD/LDAP/飞书 SSO → 见 V2。

引用术语与决策：[GLOSSARY.md](../../GLOSSARY.md)、[ADR-0001](../../docs/adr/0001-fde-common-core-with-template-and-customization.md)、[ADR-0002](../../docs/adr/0002-local-warehouse-ingestion-and-outbound-mcp.md)、[ADR-0003](../../docs/adr/0003-fde-process-archive-isolation-and-document-acl.md)、[ADR-0004](../../docs/adr/0004-three-container-stack-and-yudao-inspired-rbac.md)、[ADR-0005](../../docs/adr/0005-unified-three-dimensional-permission-and-tiered-ocr.md)、[视觉与交互设计规范](../../docs/visual-design-spec.md)、[技术架构与部署规范](../../docs/tech-architecture.md)。

## 业务行为和验收

| 验收编号 | 关键用例与前置状态 | 公开入口与输入 | 可观察的预期结果 | 验证方式 |
| :--- | :--- | :--- | :--- | :--- |
| AC-01 | 首次引导、关闭注册与多工作空间强隔离：空库首次启动，存在工厂 A 与工厂 B 两个工作空间 | 启动服务并尝试调用注册入口；用 `.env` 引导超管登录；在 A、B 分别写入里程碑、落仓数据与附件后互相跨空间探测 | 公开注册返回 `403`；超管可登录并提示改密；A、B 的 PG 查询、独立 `.duckdb` 文件与 MinIO 前缀严格隔离，跨 `workspace_id` 请求均返回 `403/404` | 后端契约测试（Pytest） |
| AC-02 | 类芋道组织权限、5 档 `DataScope` 元数据与 `Scoped MCP Token` 管理 | FDE 超管创建多级部门树（自动维护 `ancestors`）、角色（配置 5 档 `DataScope` 与操作权限点）、企业用户及 Scoped MCP Token，随后吊销该 Token | 部门树含下级展开准确；操作权限未授予的接口返回 `403`；Token 仅签发时返回一次明文、库内仅存哈希、吊销后立即失效；关键操作均落 `sys_audit_log` | 后端契约测试 + 前端复检 |
| AC-03 | FDE 视角隔离与里程碑核对表 CRUD / 过程留痕：同一工作空间含 FDE 超管与企业普通角色 | 两类角色登录 Web 工作台并访问 `/api/v1/fde/checklists/*` 与过程附件接口；FDE 对模板项执行增/改/跳过/删、打勾、写备注、传/删附件 | 企业角色导航完全不渲染 FDE 菜单且后端直返 `403`；FDE 核对打勾自动记录操作人与时间戳，备注与 MinIO `fde-archive/` 附件持久化可增删改查，无匿名直链 | 契约自动化测试 + 无头浏览器三档响应式复检 |
| AC-04 | 双源加密模型配置与凭据零明文泄露：`.env` 预设默认配置，后台修改 API Key 或源库只读密码 | 通过「系统设置」保存模型配置与只读源库连接，触发模拟连通测试并读取配置接口与日志 | 库内存储为 Fernet 密文；读取接口仅返末 4 位脱敏掩码；异常报错与审计日志均不出现明文凭据；后台配置可覆盖 `.env` 默认值 | 后端契约测试 |
| AC-05 | OTC 最小取数清单与双轨落仓：内置标准化脱敏 OTC 夹具（Excel 多 Sheet + 模拟只读源库） | 导出按岗位最小取数清单；上传 Excel 包与触发只读库同步，并尝试传入非只读写入语句探测 | 原始包写入 MinIO `raw-uploads/{ws_id}/`；数据落入 `{ws_id}.duckdb` 原始层且保留 `source_system`/`raw_doc_no`/`ingest_batch_id`/`ingested_at`；写入语句被强制拦截 | 后端契约测试 |
| AC-06 | 六维自动体检与白话核对单：导入故意构造空值、负金额、重复单号、未对齐合同号的脱敏 OTC 夹具 | 触发质量体检接口/页面按钮并导出白话核对单（CSV/XLSX） | 输出六维合格率与明细定位；按异常类型抽样生成业务经办人可读的选择题式白话核对单而非裸技术堆栈 | 后端契约测试 + 前端复检 |
| AC-07 | Data Gap 台账与极简补录回传：存在“缺少客户签收日”或“合产分货记录缺失” | 登记 Data Gap 与降级策略，导出最小列数 Excel 补录模板，填入补录行后回传 | 缺口台账持久化并展示受影响范围；回传补录数据成功写入工作空间 DuckDB 补录表并刷新对应体检对齐率 | 后端契约测试 + 前端复检 |
| AC-08 | 精密工业白 v3 视觉规范与 3 容器一键启停/备份恢复 | 在 `1440px`、`960px`、`760px` 三档视口渲染 FDE 核对表与落仓体检页；在测试环境运行 Compose 配置校验与 `backup.sh / restore.sh` 演练 | 三档视口均无横向溢出（`scrollWidth <= innerWidth`）、严格遵循三级字重与零开发/Mock 杂质红线；备份包完整覆盖 PG + DuckDB + MinIO 且可恢复校验通过 | 前端 Vitest + 无头浏览器检查 + 脚本实测 |

## 约束与兼容

- **视觉与交互约束（已冻结）**：严格执行 [视觉与交互设计规范](../../docs/visual-design-spec.md)（精密工业白配色 Token、三级字重纪律、4+1 双视角导航、三档响应式断点 `>=1180 / 860–1179 / <860px`、页面零版本号/Mock/开发向文案杂质）。
- **技术与目录约束（已冻结）**：严格执行 [技术架构与部署规范](../../docs/tech-architecture.md) 与 [ADR-0004](../../docs/adr/0004-three-container-stack-and-yudao-inspired-rbac.md)（Python 3.12 + FastAPI + PG16/pgvector + DuckDB + MinIO + React/TS/Vite/Tailwind/shadcn/ui，无 Redis/Celery）。
- **静态检查与自动化测试入口**：
  - 后端：`uv run ruff check .`、`uv run pyright`、`uv run pytest`（所有测试必须支持纯脱敏夹具 + 确定性模拟响应，零外部网络与 API 费用）。
  - 前端：`pnpm lint`、`pnpm typecheck`、`pnpm test`、`pnpm build`。
  - 治理：`bash scripts/check-governance.sh`。
- **设计期 POC 结论**：`Spec-01 (0.0.1)` 不涉及外部高风险扫描件 OCR 或真实大模型调用（已隔离至 `Spec-02 / 0.0.2` 前置有界 OCR POC），无需阻塞首轮开工。
- **已被否决的备选方案及原因**：
  - 否决直接整套 fork 二开 `RuoYi-FastAPI` / `fastapi-best-architecture`（强绑 Redis/Celery/Vue3，见 ADR-0004）。
  - 否决 2 容器无 MinIO 方案（后期大文件迁移技术债过高，见 ADR-0004）。
  - 否决重型甘特图/工时型项目管理及 FDE 过程档案与企业文档混存（见 ADR-0003）。
  - 否决公开自助注册与全局万能 API Key（见 ADR-0004、ADR-0005）。

## 切片与证据

版本 `0.0.1` 全部 5 张切片工单（GitHub Milestone `0.0.1`）已由独立父编排会话「0.0.1 父会话统筹」完成 8 阶段编排交付，经 `Codex ultra`（`gpt-6.2-sol`）逐票独立验收与跨模块整体意图终审 **`PASS`**（最终代码终审候选 SHA `60e0e375ecca210e5c262c4c9995d2dded86e37c`）：

| 切片工单 | 验收编号 | 红灯交接 SHA | 集成/验收 SHA | `Codex ultra` 独立验收 |
| :--- | :--- | :--- | :--- | :--- |
| `#2` `[0.0.1][S1]` 3 容器底座、类芋道组织权限、工作空间隔离与双源加密设置 | `AC-01`, `AC-02`, `AC-04`, Compose | `1913b06cfa52467720d03f2ceebf3a3c987ddc05` | `087000c6a475c1381fc39c5c922909ea52baa1aa` | `PASS` |
| `#3` `[0.0.1][S2]` FDE 入企治理里程碑核对表 | `AC-03` | `30b31c4bda8a49679bffa3a527da3ed789010a42` | `b5b8c11afac117276e558bdce120818d3a43f027` | `PASS` |
| `#4` `[0.0.1][S3]` OTC 最小取数清单、脱敏夹具包与双轨落仓 | `AC-05` | `3067d46cbea6e9a10f39612835fb831691c616c7` | `ee9fd48573abeb7b0f1579e9e93af0c6837c8433` | `PASS` |
| `#5` `[0.0.1][S4]` 六维自动质量体检、白话核对单与 Data Gap 补录闭环 | `AC-06`, `AC-07` | `b88c3cb36243402d34411182c9943a48245cabf4` | `b994760a3b1212f406ded9dc4a17c7611d064e70` → `60e0e375ecca210e5c262c4c9995d2dded86e37c` | `PASS` |
| `#6` `[0.0.1][S5]` 精密工业白 v3 三档实测、一键备份恢复与全栈验收 | `AC-08`, E2E | 全量收口集成 | `60e0e375ecca210e5c262c4c9995d2dded86e37c` | `PASS`（兼跨模块终审 `PASS`） |

- 全量本地门禁通过：后端 `ruff` / `pyright` / `pytest`（140/140）/ Alembic `0001 → 0004` 离线 SQL；前端 `lint` / `typecheck` / `test`（33/33）/ `build`；Chrome `1440 / 960 / 760px` 三档零横向溢出、三级字重与零开发文案实测；`backup.sh / restore.sh` 正常恢复、校验和篡改拒恢、NTFS 只读对象清理及隔离 PG15 故障注入回滚实测；`docker compose config` 与 `scripts/check-governance.sh` 全绿。
- 单一集成 PR 合入 `main` 后本规格正式归档于 `spec/archived/01-core-fde-checklist-and-otc-ingestion.md`。
