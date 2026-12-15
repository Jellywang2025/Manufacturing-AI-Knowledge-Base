# V1 事实账本：历史诉求逐项源码核对与夹具盘点

> **文档性质**：纯事实核查依据（只读审计 `main` 分支 `d868021` 真实代码），供 7 张专题桌随时反查，不混入主观设计方案。

---

## 一、历史文档与代码一致性核查（发现 5 处文档漂移）

| 资产路径 | 原始承诺 / 记载 | 仓库真实状态 | 偏差定性 |
| :--- | :--- | :--- | :--- |
| `README.md:3` | 「6 类子会话路由」「OCR DeepSeek Flash 审查」 | `AGENTS.md` 已升级为 7 类与零 DeepSeek 规则 | 文档滞后 |
| `docs/README.md` | 项目文档总索引 | 未收录现状基线 `docs/PRD.md` | 索引缺失 |
| `docs/product-blueprint-v1.md:51,95` | L95 指向 `../spec/planned/01-...`；L51 承诺「自动生成源头整改建议单」 | L95 为断链（文件已归档至 `spec/archived/`）；全仓检索“整改”实现为 **0 命中** | 断链 + 承诺未落地 |
| `docs/tech-architecture.md:16,52` & `spec/archived/01:42` | 前端锁定 `shadcn/ui` 组件体系 | `frontend/package.json:13-20` 未安装 `shadcn/ui` 或 Radix UI，实际手写 62 行 `frontend/src/components/ui.tsx` | 选型偏离 |
| `docs/PRD.md` | 反向核查的现状基线 PRD（整体非常诚实） | 未揭示「仓内唯一 Excel 夹具缺列导致 Spec-02/03 卡死」及「黄金全链路案例锁死在 pytest」两大断点 | 关键实证遗漏 |

---

## 二、3 版归档 Spec 与 `FR-01` ~ `FR-12` 源码逐项核对表

> 核对范围：`spec/archived/01-core-fde-checklist-and-otc-ingestion.md`（0.0.1）、`02-ontology-mapping-ruling-and-document-acl.md`（0.0.2）、`03-otc-analysis-playbook-and-mcp-server.md`（0.0.3）与 `docs/PRD.md`。

| 编号 | 模块 | 实核状态 | 真实代码依据 | 缺口 / 硬编码 / 前后端脱节实证 |
| :--- | :--- | :---: | :--- | :--- |
| **FR-01** | 底座引导、工作空间、组织权限、审计与双源设置 | **部分完成** | `backend/app/modules/system/{models.py,service.py,router.py}`、`backend/app/core/{policy.py,security.py,crypto.py}`、`frontend/src/features/system/*` | 1. `sys_dict_type`/`sys_dict_data`（`system/models.py:99-118`）全仓 **0 处业务读写**（僵尸表）；<br>2. `User` 表无 `is_active`/`deleted_at`，部门与用户仅有 `GET/POST`，无编辑/停用/删除/调角色/重置密码/踢下线；<br>3. 无 `POST /auth/logout`，退出仅清 `sessionStorage`；登录接口无限流锁定；<br>4. 后端有 `POST /auth/change-password`（`system/router.py:90`），前端登录后无入口；<br>5. 审计日志无 IP/`request_id`/变更前后 diff/筛选分页，`TokensAndAudit.tsx:92-98` 仅汉化了 Spec-01 的 13 个动作。 |
| **FR-02** | FDE 里程碑核对表与内部过程档案隔离 | **已完成** | `backend/app/modules/fde_checklist/*`、`knowledge/attachment_transfer.py`、`frontend/src/features/fde-checklist/*` | 5 阶段 10 项模板、企业角色 403 硬隔离、MinIO `fde-archive/` 隔离与显式转存重设 ACL 全闭环。轻微不足：无核对项拖拽排序、聚合档案页无搜索筛选。 |
| **FR-03** | OTC 最小取数清单与双轨数据落仓 | **部分完成** | `backend/app/modules/ingestion/{cde_catalog.py,connectors_db.py,loader_raw.py,router_load.py}`、`frontend/src/features/ingestion/extract-and-load/*` | 1. `connectors_db.py:246-265` 仅支持 `postgresql` 与限定目录 `sqlite`，不支持 MSSQL/MySQL/Oracle/国产库；<br>2. 已引入 `sqlglot>=27` 却手搓 150 行正则 SQL 词法分析器；<br>3. 数据源无编辑/删除/测连通/定时增量同步；上传页无法预读 Sheet 和列名，全靠手工填。 |
| **FR-04** | 六维体检、白话核对单与 Data Gap 补录 | **部分完成** | `backend/app/modules/ingestion/{quality_engine.py,reconciliation_service.py,data_gap_service.py,router_quality.py}` | 1. 蓝图承诺的「源头整改建议单」全仓 **0 实现**；<br>2. `quality_engine.py:94-387` 将 DuckDB 整表 `fetchall()` 拉入 Python 内存逐行校验；<br>3. 后端已做 `GET /quality/checks` 历史接口（`router_quality.py:145`），前端未接；<br>4. `data_gap_service.py:320` 仅 2 类标准缺口参与自动复检，`custom` 不复检；锁为进程内 `threading.Lock`。 |
| **FR-05** | OTC 对象-表映射与版本化 YAML | **部分完成** | `backend/app/modules/ontology/mapping_*.py`、`router_mapping.py`、`frontend/src/features/ontology/mapping/*` | 硬编码 9 个 OTC 对象与 4 条路径（144 处源码命中），不可新增自定义对象；画布 `nodesDraggable={false}`；无 YAML Diff/导出/历史版一键恢复草稿。 |
| **FR-06** | 轻量口径裁决卡与历史重算 | **部分完成** | `backend/app/modules/ontology/ruling_*.py`、`router_ruling.py`、`frontend/src/features/ontology/rulings/*` | 前后端写死单一指标 `delivered_quantity`（`shipped_quantity` vs `signed_quantity`，单位 `"件"`）；`RulingHistory.tsx:72` 用 `effective_on` 做 React `key` 在同日修订时冲突。 |
| **FR-07** | 企业文档知识空间、四态 ACL 与防下载水印 | **部分完成** | `backend/app/modules/knowledge/{models.py,permissions.py,preview.py,router.py}`、`frontend/src/features/knowledge/library/*` | 1. `preview.py:12-13` 仅支持 PDF/JPG/PNG/TIFF，不支持 `.docx/.xlsx/.md/.txt`；<br>2. `deploy/Dockerfile:19` 已安装 `fonts-wqy-microhei`，但 `preview.py:74-79` 使用默认英文字体并跳过非 ASCII 中文用户名；<br>3. 无文档删除/版本替换/改状态接口；无搜索分页；`library.css:29` 引用未定义 `var(--accent-soft)`。 |
| **FR-08** | 4 步分层 OCR 与「左图右文」复核校准 | **部分完成** | `backend/app/modules/knowledge/{recognition.py,recognition_queue.py,ocr_process.py,review_*.py}`、`frontend/src/features/knowledge/review/*` | 1. `ocr_process.py:6,140` 依赖 Unix `resource`（Windows 不可跑）；`LD_LIBRARY_PATH` 硬编码 `x86_64-linux-gnu`（ARM64 失效）；<br>2. 全局单锁串行，250 页上限超时 6.3 小时阻塞全系统；无 `max_retries`，重启捞起 `PROCESSING` 致无限 OOM 死循环；子进程 stderr 被丢进 `DEVNULL`；<br>3. 后端已返回 `pages`/`tables` 前端未渲染；无页级进度条；POC 17 项仅 1 项自动放行；`review.css:7` 引用未定义 `--accent-soft`。 |
| **FR-09** | 知识空间问答、原文锚点与合同台账挂接 | **部分完成** | `backend/app/modules/knowledge/{qa_*.py,contract_router.py}`、`frontend/src/features/knowledge/{chat,contracts}/*` | 1. 强依赖外部 Embedding，无本地模型/BM25 兜底，`0011_knowledge_qa.py` 未建 pgvector HNSW 索引；`LLM_MOCK_MODE=true` 反致 `503`；<br>2. 无相似度阈值截断且 8 条检索切片全写入 `Citation`（假引用）；<br>3. 提问同步重算全空间切片并跨 HTTP 持 PG `FOR SHARE` 锁；单轮非流式；<br>4. 合同台账 `contract_router.py:552` 必填精确合同号、无默认列表；`knowledge-chat.css:38` 引用未定义 `--accent-soft`。 |
| **FR-10** | 经营预警概览、订单 4 标签与回款在线补录 | **已完成** | `backend/app/modules/analytics/{overview_service.py,supplement_service.py,router_overview.py}`、`frontend/src/features/analytics/overview/OverviewPage.tsx` | 业务风控规则扎实；缺顶部汇总 KPI 卡、搜索/筛选/排序/分页、跨页跳转至场景分析或合同台账。 |
| **FR-11** | OTC 场景分析、SQLGlot 护栏与分析报告库 | **部分完成** | `backend/app/modules/analytics/{sql_guard.py,warehouse.py,playbook_*.py,report_service.py,router_playbook.py}`、`frontend/src/features/analytics/{playbook,reports}/*` | 1. 导出硬编码仅支持 `json`；<br>2. 仅 2 预设场景、无自然语言追问；LLM 锁死在 3 句固定话术挑索引且未传 `response_format`；<br>3. `sql_guard.py:30-35` 用字面量 `IN (...)` 非参数绑定；<br>4. 报告库无删除、无查已分享名单与撤回分享；缺独立前端离线单测。 |
| **FR-12** | 双面物理隔离 MCP Server 与红绿灯发布门禁 | **已完成** | `backend/app/modules/mcp_server/*`、`frontend/src/features/mcp-services/*` | 企业 5 只读工具 + FDE 15 工具（9 直办 + 6 网页审批草案）+ 红黄绿门禁闭环完整。不足：`transport.py` 手搓 1,100 行强耦合 `mcp` 内部私有类；活跃 SSE 存单进程内存；草案仅查 `PENDING`；缺 Streamable HTTP / Resources / Prompts。 |

---

## 三、种子数据、测试夹具与示例资产全量盘点

| 资产 | 精确路径 | 数据规模与覆盖场景 | 真实局限（为何无法支撑演示体验） |
| :--- | :--- | :--- | :--- |
| 启动初始化 | `backend/app/modules/system/service.py:54-75` | 1 个须改密的 `fde_admin` + 32 权限点 | **零工作空间、零角色、零员工、零业务数据、零文档、零报告** |
| 独立 Seed 脚本 | **不存在** | 无 | 仓库无任何一键初始化演示工厂的 CLI / 脚本 |
| 最小取数模板 | `backend/app/modules/ingestion/cde_catalog.py:41-205` | 4 岗位 9 表 × 3 行样例（共 27 行） | 仅展示导出，不入库；停留在 Spec-01，缺 `signed_quantity` 与权限列 |
| 静态 OTC 夹具包 | `backend/tests/fixtures/otc/{generate.py,otc-workbook.xlsx,otc-source.sqlite3}` | 9 表共 29 行（框架/直接合同、合产、缺签收、重复单、红字发票） | **导入即半路卡死**：`shipments` 缺 `signed_quantity` → 建不了裁决卡 → 场景分析报 409、MCP 永久红灯；缺 `owner_user_id`/`department_id` 和账期列 → 非 ALL 角色看到 0 行、回款全掉进待补 |
| OCR 混合 PDF 样本 | `backend/tests/fixtures/document_review/mixed-delivery.pdf` (67.8 KB) | 电子页、清晰扫描页、红章遮挡页、跨页参数表 | 仅服务 pytest，无界面一键体验入口 |
| CJK 字体烟测 PDF | `deploy/tests/nonembedded-cjk.pdf` (1.8 KB) | 单页 4 行中文 | 仅用于 CI 容器 PDFium 字体检测 |
| **全链路「青禾/海川」黄金合成案例** | `backend/tests/test_e2e_0_0_3.py:460-799`、`test_analytics_overview_contract.py:150-310` | **最丰富**：6 角色、3 级部门、8 合同（逾期/临期/待补/冲突/结清）、16 订单（4 标签+未生效函件+合产待分配）、双口径、公私合同 PDF、报告分享、红黄绿 MCP 与动态日期 | **锁死在 pytest 临时目录里**，测完即销毁，老板无法启动预览 |

---

## 四、代码级架构规模快照

- **后端**：79 个业务 `.py` 文件、19,727 LOC（`knowledge` 6,601 / `analytics` 4,197 / `mcp_server` 2,811 / `ingestion` 2,490 / `ontology` 2,050 / `system` 791 / `fde_checklist` 787），另含 4 个 `core/`、5 个 `infra/`、17 个 Alembic 迁移（已出现 3 个多头分支合并节点）。
- **前端**：81 个非测试文件、8,054 LOC；仅 6 个运行依赖，却手写 14 个独立 `.css` 文件（>1,230 行）与 14 处原生 `<table>`。
- **测试**：后端 851 主用例（默认 830 通过 / 21 按环境条件跳过）；前端 19 个离线 Vitest 套件 + 2 个条件联测套件。
