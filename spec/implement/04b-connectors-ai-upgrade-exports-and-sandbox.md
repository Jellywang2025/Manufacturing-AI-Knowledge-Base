# Spec-04b：多源接入、AI 可信升级、多格式导出与一键沙箱引擎

- 名称：`connectors-ai-upgrade-exports-and-sandbox`
- 版本：`0.0.4b`
- 状态 `implement`
- 确认记录：2026-12-15 老板确认 7 张专题桌 33 项决议与 [PRD-v2](../../docs/PRD-v2.md)；2026-12-18 老板确认架构排雷细节（纯 Python Office、`FastEmbed` 单点 `worker`、`WeasyPrint` 双路径、飞书多维表格防回环指纹与关系库 SQLAlchemy 多方言）；2026-12-19 基于 `Spec-04a` 实落地代码完成前置排雷与零妥协提速升级，老板确认冻结为 **5 切片 2 波并行** 并移入 `spec/implement/`。

## 目标和范围

承接 `Spec-04a`（`0.0.4a`）的 PostgreSQL 独立 `ws_raw_<id>` 原始层、四容器独立 `worker` 与零环依赖底座，完成多源 ERP/飞书多维表格接入、全办公格式解析与中文水印修复、离线单点 `FastEmbed` 混合检索与流式多轮零假引用问答、首批 Golden Eval、统一多格式报告/整改单导出、MCP 传输瘦身、全站 8 类历史后端 API 与一键「华兴精密机械」实景沙箱灌数引擎，并顺手收口 `0.0.4a` 复盘识别的 3 项底座小债，为 `Spec-05` 前端焕新提供 100% 就绪的后端契约。

- **本轮覆盖（版本 `0.0.4b` · 5 个高内聚切片，2 波并行交付）**：
  1. **S1（AC-01 · 第 1 波）多源 ERP + `dlt` 飞书多维表格接入、智能上传、PG 体检下推、整改单量化计算与 `duckdb` 主依赖清理（`D3.2`、`ENHANCE FR-03/04`、`EX-B4`）**：
     - 关系库只读接入采用 **SQLAlchemy 2.0 多方言**（SQL Server `pymssql` / MySQL `pymysql` / Oracle `oracledb` thin 模式免 Instant Client / PostgreSQL / SQLite）+ 复用 `sqlglot` AST 只读守门（彻底删除 `connectors_db.py` 150 行手搓正则词法分析器）；支持数据源编辑、删除、测连通、通过 `Spec-04a` 统一 PG 队列定时增量同步与批次重跑追溯；
     - REST/SaaS 数据源采用 **`dlt` 最小核心包**（严禁安装 `dlt[all]`）并内置首批 **字节飞书多维表格（`feishu_bitable`）** 只读连接器（按修改时间增量拉取、主键去重、新增列平滑 Schema 演化、来源水印指纹过滤防 `Spec-07` 双向回环）；**落仓侧强制通过 `@dlt.destination` 桥接调用 `RawWorkspace.land_records()`**（严禁绕过 `RawWorkspace` 私有物理分表直写 `ws_raw_<id>`）；
     - 文件上传新增 Excel/CSV 工作表名与首行列名自动嗅探预览接口；10 万行文件落仓 ≤ 30 秒；
     - 体检引擎由 Python `fetchall()` 全表拉内存改为 **PostgreSQL SQL 规则下推**（基于 `RawWorkspace` 物理布局表统一封装的 UNION ALL 视图/查询接口）；为 `ingestion_data_gap` 补齐 `target_table` / `target_field` 绑定列，使 `custom` 类型 Data Gap 补录纳入自动复检；交付 **「源头整改建议单」量化计算服务**（准确量化各缺口导致的不可判订单数与风险金额，供 S4 统一导出 PDF/Word）；
     - **顺手收口底座小债**：将 `duckdb` 从 `backend/pyproject.toml` 主依赖移至可选 `[project.optional-dependencies].legacy-migration`（保留 `migrate_legacy_raw.py` 离线迁移脚本按需安装可用），并解耦 `connectors_db.py` 源库白名单与 `deploy/scripts/backup_restore.py` 对 `DUCKDB_DATA_DIR` 的硬依赖。
  2. **S2（AC-02 · 第 1 波）纯 Python Office 解析、中文水印预览、文档全生命周期、分层 OCR 与 OCR Golden Eval（`D3.3`、`D4.4/4.5`、`EX-B3`、`ENHANCE FR-07/08`）**：
     - 普通办公文档（`.docx` / `.xlsx` / `.pptx` / `.md` / `.txt`）采用轻量纯 Python（`python-docx` + `openpyxl` + `python-pptx`，增量 `<3MB`、标准镜像开箱即用）统一纳入四态显式 ACL 与未知状态排除；将 `kb_document.media_type` 扩宽至 `String(128)` 以容纳标准 Office MIME 类型；补齐文档删除、换版、改有效状态与筛选分页；复杂 PDF/扫描件继续走独立离线 `Docling` + `RapidOCR`；
     - **防下载中文水印预览**：加载容器内置 `fonts-wqy-microhei`，清晰烧录员工中文姓名、工号与查阅时间；纯 Python Office 的防下载预览采用**服务端渲染带中文水印 PNG 页面**，与 PDF `/preview` 协议保持一致（严禁引入 LibreOffice/Chromium）；
     - OCR 死守「金额 / 合同号 / 关键日期」0 误放行，非关键描述字段按置信度阈值放宽自动放行（评测集 ≥ 70%），在 `kb_recognition_job` 开放页级识别进度查询（`current_page / total_pages`）；
     - 落地首批 **OCR 多版式合同 Golden Eval 回归评测集与自动化脚本**（标注 `@pytest.mark.slow`）。
  3. **S3（AC-03 · 第 1 波 · 唯一保留独立 `ultra` 红灯）单点 `FastEmbed` 混合检索、流式多轮零假引用问答、`openai` SDK、RAG Golden Eval 与 2 项安全小债收口（`D3.4`、`D4.2/4.3/4.5`、`EX-B3/B4`、`ENHANCE FR-09`）**：
     - **`worker` 单点常驻 `FastEmbed` 架构**：在 `worker` 主进程常驻内网轻量 HTTP 服务（默认 `:8001/internal/embed`，带内网共享密钥鉴权，离线预置纯 CPU 中文 `bge-small-zh-v1.5`）；`app` 与 `index_recognition` 子进程一律走内网 HTTP 调用（严禁 `app` 或子进程二次加载 ONNXRuntime 炸穿内存）；改造 `worker.py` 主循环，使轻量 HTTP Embedding 服务与重型 OCR 槽隔离不阻塞；`deploy/docker-compose.light.yml`（8G 轻量档）明确默认关闭本地 `FastEmbed` 并走外置 Embedding 配置；
     - **混合召回与 HNSW 索引**：为 `kb_qa_embedding` 建立 **512 维部分表达式 HNSW 索引**（PostgreSQL `WHERE dimensions = 512`）+ `tsvector`/`pg_trgm` 混合检索；改造 `qa_material.py` 中的 `MATERIALIZED` CTE 避免阻断 pgvector 索引扫描；切块与向量入库全部在 `worker` 异步完成（消灭提问路径跨外部 HTTP 持 DB 锁）；
     - **多轮 SSE 流式零假引用问答与合同台账**：新增 `POST /spaces/{id}/questions/stream`（SSE 流式输出 + 多轮追问上下文），同时完整保留既有 `POST /questions` 同步接口向后兼容；至少 99% 的正常请求本地检索 ≤ 500 毫秒，单笔预算 2 秒；低于最小相似度阈值诚实拒答且 `Citation = 0`；仅落库正文显式标注 `[1][2]` 的授权切片彻底消灭假引用；`LLM_MOCK_MODE=true` 改造为基于授权切片的确定性本地演示问答（消灭 503）；合同台账开放默认分页列表与多维检索；
     - **官方 `openai` SDK 与可观测性**：LLM 网关替换为官方 **`openai` Python SDK** + `tenacity` 重试 + 兼容降级结构化校验（按模型能力自动切换 `json_schema` / `json_object` + Pydantic 校验）；强制落盘 `prompt_version`、`model_name`、`latency_ms`、Token `usage` 与标准错误码；
     - **首批 RAG Golden Eval（≥ 50 题，`@pytest.mark.slow`）**：覆盖授权命中、越权探测、多轮追问、超范围拒答，硬通过线：越权 = 0%、忠实度 ≥ 95%、拒答 ≥ 95%、Top-10 ≥ 85%；
     - **明文授权改写过重白盒测试**：按 `AGENTS.md` 铁律 6 授权将 `test_knowledge_qa_lifecycle.py` 等依赖 `httpx` 逐帧白盒钩子的旧测试改写为覆盖「入口鉴权 / 查询权限注入 / 提交前新鲜度重检」三道铁闸的黑盒安全契约测试；
     - **顺手收口 2 项安全小债**：① 修正 `POST /auth/logout` 仅吊销当前 Web 会话 JWT、保留用户已配企业 MCP Token，仅「离职停用 / 改密 / 强踢 / 手动吊销令牌」才 1 秒全撤 MCP Token（同步更新对应测试断言）；② `LoginGuard` 支持可信反向代理 `X-Forwarded-For` 白名单配置，避免企业前置 Nginx 时全厂共享单 IP 触发 429 误锁。
  4. **S4（AC-04 · 第 2 波，依赖 S1 + S3）统一多格式文档导出（分析报告 + 源头整改单）、撤回分享与 MCP 传输瘦身（`ENHANCE FR-04/11/12`）**：
     - 统一建设 `backend/app/infra/document_export.py`（`WeasyPrint` + `python-docx` + `openpyxl`），**一次性更新 Dockerfile 与 `.github/workflows/ci.yml` 的最小 `WeasyPrint` Debian apt 运行依赖**（Windows 无 GTK3 环境返回清晰降级/缺失诊断，绝不隐式崩溃）；
     - 基于统一基础设施同时交付：**① 分析报告 4 格式导出**（`WeasyPrint` PDF 含中文字体，支持前端传 ECharts `getDataURL()` 静态图与纯 API 后端轻量 SVG 图表双路径，严禁引入 Chromium；`python-docx` Word；`openpyxl` Excel；Markdown）与 **② 源头整改建议单 PDF/Word 导出**（消费 S1 量化计算服务）；
     - 补齐分析报告删除、查询已分享名单与一键撤回分享接口（撤回后原被分享人立即返 `403`）；
     - 将 `mcp_server/transport.py` 向官方 `mcp` SDK 原生能力收敛瘦身（剔除脆弱私有内部类魔改），**明文授权将 `test_mcp_enterprise_lifecycle.py` 等对 `ProtocolOutbox` 私有类的 monkeypatch 改写为黑盒三道铁闸安全契约测试**；FDE 治理草案接口开放全状态历史（待审批 / 已批准 / 已驳回）筛选分页。
  5. **S5（AC-05 · 第 2 波，依赖 S1 + S2 + S3）全站 8 类历史 API、驾驶舱 KPI 支撑与「华兴精密机械」一键沙箱引擎（`ENHANCE FR-02/10`、`D5.1/5.2`、`NEW FR-18` 后端、`PR-05`、`EX-B4`）**：
     - 补齐并统一全站 **8 类历史列表与全局「变更与追溯总览」分页筛选接口**（10 万行级 ≤ 1.0 秒；既有列表端点保持原响应结构兼容并通过 `X-Total-Count` 头返回总数，新增总览端点统一返回 `{items, total, limit, offset}`），同时补齐首页驾驶舱 4 张经营风险 KPI 汇总后端接口，供 `Spec-05` 前端直接消费；
     - 交付后端一键创建 **「华兴精密机械有限公司」** 动态相对日期实景演示工作空间引擎（按真实四层岗位分工预置 FDE / 财务专员 / 销售专员 / 商务专员 / 财务总监 / 销售总监 / 老板 7 账号 + 6 条 OTC 故事线，普通企业账号调用返 `403`，供 FDE 超管弹窗与 CLI 同源调用），同步升级 `backend/tests/fixtures/otc/otc-workbook.xlsx` 与生成脚本 `generate.py`，并构建跨模块端到端沙箱回归用例（标注 `@pytest.mark.slow`）。
- **延后处理**：
  - 前端 `Ant Design 5 + ProLayout` 三中心壳层、站内统一对话基础壳、驾驶舱与 8 类历史前端页面 → 见 [Spec-05](../planned/05-frontend-antd-history-panorama-and-demo-sandbox.md)（`0.0.5`）；
  - `ontology_core` 独立子包、通用多指标裁决、交付承诺与多主体 → 见 [Spec-06a](../planned/06a-ontology-core-multi-metric-and-commitments.md)（`0.0.6a`）。

引用术语与决策：[GLOSSARY.md](../../GLOSSARY.md)、[PRD-v2](../../docs/PRD-v2.md)、[65 项追踪总账](../../docs/review/02-v2-traceability-ledger.md)、[ADR-0007](../../docs/adr/0007-four-container-worker-tech-lock-and-eval-governance.md)、[Tech Lock](../../docs/tech-lock.md)。

## 业务行为和验收

| 验收编号 | 关键用例与前置状态 | 公开入口与输入 | 可观察的预期结果 | 验证方式 |
| :--- | :--- | :--- | :--- | :--- |
| AC-01 | 多源 ERP + `dlt` 飞书多维表接入、智能上传、PG SQL 体检下推、整改单量化与 `duckdb` 脱耦：构造 SQLite/PG 与模拟 MSSQL/MySQL/Oracle/飞书多维表（含中途新增列与自写指纹行）+ 含标准缺口与 `custom` 缺口的数据 | 新增/编辑/测试/同步数据源并尝试注入写 SQL；上传 Excel 嗅探 Sheet 与表头；运行 PG SQL 下推体检、绑定目标列并补录 `custom` 缺口；调用源头整改建议单量化服务；检查 `pyproject.toml` 与备份脚本零 `duckdb` 主依赖 | 非只读 SQL 经 `sqlglot` AST 100% 拦截；飞书多维表经 `@dlt.destination` → `RawWorkspace.land_records()` 平滑演化落入 `ws_raw_<ws_id>` 且正确过滤自写指纹行；10 万行 Excel 落仓 ≤ 30s；`custom` 缺口补录触发自动复检；整改单准确量化缺口订单数与风险金额；`duckdb` 已移入可选 extra 且无 `DUCKDB_DATA_DIR` 硬耦合 | 后端契约测试 + 多源/PG 集成测试 |
| AC-02 | 纯 Python Office、中文水印预览、文档全生命周期、分层 OCR 与 OCR Golden Eval：上传 `.docx/.xlsx/.pptx/.md/.txt` 与红章扫描合同，配置四态 ACL 与防下载标记 | 以中文姓名员工预览防下载 PDF 与 Office 文档；执行文档换版/改状态/删除/筛选分页；查询 OCR 页级进度（`current_page / total_pages`）与关键/非关键放行结果；运行 OCR Golden Eval | 全办公格式在标准主镜像原生解析（`media_type` 完整入库无截断）并穿透四态 ACL；防下载预览清晰渲染员工中文姓名+工号+时间（像素非空/中文可读）；金额/合同号/日期误放行 = 0、非关键字段自动放行 ≥ 70%；OCR Golden Eval 自动化通过 | 后端契约测试 + 水印像素校验 + OCR Golden Eval（`slow`） |
| AC-03 | 单点 `FastEmbed` 混合检索、流式多轮零假引用问答、`openai` SDK、RAG Golden Eval 与安全小债（**AI 防越权红线，唯一保留独立 `ultra` 红灯**）：断网/无外部 Embedding 环境下部署 `app → worker:/internal/embed` 并导入多空间权限文档 | 发起多轮流式 SSE（`/questions/stream`）与同步兼容（`/questions`）提问（含无关问题与跨权探测）；开启 `LLM_MOCK_MODE=true` 提问；分页多维检索合同台账；运行 RAG Golden Eval（≥50 题）；验证 `POST /auth/logout` 保留个人 MCP Token 而停用/改密/强踢/吊销 1 秒全撤；验证 `LoginGuard` 可信反代 IP 识别 | `app` 与子进程零二次加载 ONNXRuntime，512 维部分 HNSW 与 PG 混合检索按下文 AC-03 细则验收，不跨外部 HTTP 持 DB 锁；`light` 档默认关闭本地 `FastEmbed`；无关问题拒答且 `Citation = 0`；仅落库正文显式 `[1][2]` 引用切片；Mock 模式返回带真实原文锚点答复（零 503）；AI 调用全量落盘观测字段；RAG 越权=0%、忠实度 ≥95%、拒答 ≥95%、Top-10 ≥85%；网页登出不误伤企业 MCP Token 且停用/强踢即时生效；反代多客户 IP 不误触发全厂 429 | 独立 `ultra` 红灯安全测试 + RAG Golden Eval（`slow`）+ 四容器联调 |
| AC-04 | 统一多格式报告/整改单导出、撤回分享与 MCP 传输瘦身：保存含机密合同的分析报告（履约分析 + 回款归因双实例）并分享；准备 S1 量化整改单数据；以企业受限 MCP Token 调用协议端点 | 导出分析报告为 PDF（前端传图 + 纯后端 SVG 双路径）/Word/Excel/Markdown，并导出源头整改建议单 PDF/Word；查已分享名单并撤回后以被撤回人复查；查 FDE 全状态草案历史分页；执行 MCP 黑盒契约调用 | 4 种报告格式与 2 种整改单格式文件非空、中文与图表完整且零 Chromium 依赖；撤回分享后原对象立返 `403`；`transport.py` 去除私有内部类魔改且 MCP 权限与红绿灯黑盒契约 100% 通过；FDE 草案全状态历史筛选分页正确 | 后端契约测试 + WeasyPrint PDF 校验（`slow`）+ MCP 协议黑盒测试 |
| AC-05 | 全站 8 类历史分页 API、驾驶舱 KPI 支撑与一键「华兴精密机械」实景沙箱引擎：构造 10 万行级历史数据并分别以普通企业账号、FDE 超管及 CLI 调用建沙箱接口 | 查询 8 类历史列表与全局「变更与追溯总览」分页筛选及驾驶舱 KPI 汇总；普通账号与 FDE 超管调用一键建沙箱接口；手工导入升级版 `otc-workbook.xlsx` 跑通数据→体检→映射→裁决→问答→导出闭环 | 8 类历史（含 `X-Total-Count` 向后兼容）与全局总览（`{items, total, limit, offset}`）10 万行级查询 ≤ 1.0s；普通账号建沙箱返 `403`，FDE 超管与 CLI 同源一键生成含四层 7 角色 + 6 条 OTC 故事线 + 动态相对日期的「华兴精密机械」完整空间，且升级版 `otc-workbook.xlsx` 全链路实测通过 | 后端契约测试 + 10 万行分页性能 + 黄金沙箱端到端回归（`slow`） |

### AC-03 问答验收细则（2026-12-21 确认）

- **功能与安全**。授权且资料已就绪时，同步请求须返回 201，流式请求须返回 200 并正常完成。核对答案、原文、引用位置和历史。保留原 122 项按模块隔离的检查，另验刚上传资料的冷首问。索引未就绪时提示用户，沿用有界自动等待。不可用时明确报错，不能伪装成无依据拒答。
- **检索耗时**。使用常驻四容器和真实 PostgreSQL，在同一轮预登记样本中逐笔计入正常授权请求，含冷首问、同步和流式。满足本地检索耗时 ≤ 500 毫秒的笔数乘 100 须不小于总笔数乘 99。每笔共享 2 秒本地检索预算，达到上限立即终止后续检索和生成。沿用原计时边界，单列实际等待异步索引及外置向量服务的时间。索引探测、授权、进程停顿、本地向量、排序及内部重试开销均计入。另报端到端耗时和首字时间。
- **一次提问只生成一份结果**。仅对能确定没有提交、没有外发或输出的短暂资源争用，允许服务端自动重试一次，重新核验实时权限，预算不重置。权限不足或撤销、资料或配置变化、结果未知、已经开始输出及预算用尽均禁止重试。不允许客户端或测试脚本重发来覆盖失败。
- **通过条件**。正常请求最终成功率须为 100%。保留首个失败和所有尝试，单列首次成功率、重试次数、超 500 毫秒笔数、最大值及最终成功率。任一非预期 409、超预算、漏记或安全与引用断言失败均阻断。故障注入、预期拒绝单独验收。异常回执须能区分索引未就绪、资源争用、检索超时和资料变化，仅记录脱敏类别、阶段与耗时等必要信息。

## 跨切片契约冻结与 Alembic 线性迁移规划（开工前锁定）

为杜绝并行切片迁移号撞车（双头）与接口分歧，本版本在开工前冻结以下跨切片契约：

1. **唯一 Alembic 迁移号预留清单（基线头 `0021_worker_queue`）**：
   - **S1（AC-01）**：`0022_connectors_dlt_and_gap_target`（扩展 `ingestion_datasource` 游标/连接器配置、`ingestion_data_gap` 新增 `target_table` / `target_field`）；
   - **S2（AC-02）**：`0023_kb_office_lifecycle_and_ocr_progress`（`kb_document.media_type` 扩至 `String(128)` + 文档换版/逻辑删除列、`kb_recognition_job` 补 `current_page` / `total_pages` 与分层放行统计列）；
   - **S3（AC-03）**：`0024_qa_fastembed_hnsw_and_ai_telemetry`（`kb_qa_embedding` 512 维部分表达式 HNSW 索引与全文索引、多轮问答会话列/表、AI 观测落盘字段）；
   - **S4（AC-04 · 第 2 波）**：仅在确需新列/索引时使用 `0025_reports_exports_and_share_revoke`；否则零迁移；
   - **S5（AC-05 · 第 2 波）**：仅在确需补充历史分页复合索引时使用 `0026_history_panorama_indexes`（或顺延）；否则零迁移。
   - **并转串规则**：第 1 波 S1/S2/S3 在各自独立 worktree 开发时可先基于 `0021_worker_queue` 本地跑通迁移；父会话按 `S1 → S2 → S3` 顺序合入 `feat/spec-0.0.4b` 时，顺手将 `0023.down_revision` 指向 `0022_connectors_dlt_and_gap_target`、`0024.down_revision` 指向 `0023_kb_office_lifecycle_and_ocr_progress`，形成严格单头线性迁移链后再派生第 2 波 S4/S5，**严禁生成 `merge` 迁移补丁**。
2. **跨切片共享接口签名冻结**：
   - S1 导出纯领域计算函数 `build_remediation_order_payload(db, workspace_id, check_id=None) -> RemediationOrderPayload`（返回不可判订单数、风险金额与逐项缺口明细），S4 直接消费并渲染 PDF/Word，零循环依赖；
   - S3 暴露 `worker` 内网接口 `POST http://<worker>:8001/internal/embed`（请求头 `X-Internal-Token`，请求体 `{"texts": list[str]}`，响应 `{"model": str, "dimensions": int, "vectors": list[list[float]]}`）；
   - S5 全局历史总览统一分页契约 `GET /api/v1/workspaces/{workspace_id}/history?category=...&status=...&from=...&to=...&limit=20&offset=0` 返回 `{"items": [...], "total": int, "limit": int, "offset": int}`；既有 8 类模块独立列表接口保留原响应体兼容并补充 `X-Total-Count` 响应头。

## 页面与交互原型要点（本版后端支撑项）

本版所有多源配置、Sheet 嗅探、源头整改单量化与导出、中文水印预览、流式多轮问答、多格式报告导出、8 类历史分页、驾驶舱 KPI 汇总与一键「华兴精密机械」创建接口契约均与 `Spec-05` 前端原型字段 1:1 对齐。

## 约束与兼容

- **强制复用校验（Tech Lock）**：严格执行 [Tech Lock](../../docs/tech-lock.md)——关系库用 SQLAlchemy 多方言（`pymssql` / `pymysql` / `oracledb` thin）+ `sqlglot`、飞书多维表用 `dlt` 最小包 + `@dlt.destination` 桥接 `RawWorkspace`；普通 Office 用 `python-docx` + `openpyxl` + `python-pptx`；扫描 PDF 用 `Docling` + `RapidOCR`；`FastEmbed` 单点常驻 `worker`；导出用 `WeasyPrint`（前端 `getDataURL()` 或后端纯 SVG，禁 Chromium）+ `python-docx` + `openpyxl`；网关用官方 `openai` SDK + `tenacity`；体检用 PG SQL 下推。
- **反硬编码双实例声明**：① 连接器以「关系库（PG/SQLite/MSSQL 适配）+ REST/SaaS（`feishu_bitable`）」双异构源验证；② Data Gap 自动复检以「标准缺口 + `custom` 缺口」双实例验证；③ 报告导出以「履约分析 + 回款归因」双报告验证 4 格式导出。
- **AI 与 Golden Eval 门禁**：落地并跑通 RAG（≥50 题）与 OCR 多版式合同样本首批 Golden Eval 基准，全部标注 `@pytest.mark.slow` 护住线上 180 秒分片快检红线。
- **零妥协提速边界**：严禁在测试中弱化生产级 Argon2 密码参数；180 秒快检硬门槛锚定 GitHub 线上分片 CI（当前 3 分片，可按需扩至 4 分片）；重型压测、WeasyPrint PDF、四容器联调、Golden Eval 与沙箱 E2E 全部归入 `slow` 套件。
- **阶段 1 极简有界 POC（1 路，仅证实 3 个外部假设，代码严禁合入）**：开工前由父会话派 1 路独立 worktree Codex POC 验证 ① `dlt` Custom Destination 桥接 `RawWorkspace.land_records()` 演化列写 `ws_raw_<id>` 及 `pymssql`/`pymysql`/`oracledb` thin 纯 wheel 安装兼容；② `worker` 主进程常驻 `:8001/internal/embed` 离线加载 `FastEmbed bge-small-zh-v1.5` 的延迟、内存峰值与重型 OCR 槽隔离表现；③ `WeasyPrint` 在 Debian `python:3.12-slim-bookworm` 的最小 apt 依赖清单与中文字体/SVG/PNG 渲染实测。
- **已被否决的备选方案及原因**：否决安装 `dlt[all]` 或 Oracle Instant Client；否决 `dlt` 绕过 `RawWorkspace` 裸写 `ws_raw_<id>`；否决在主镜像强绑 `Docling` 或 LibreOffice 跑普通 Office；否决 `app` 与 `worker` 双份加载 ONNXRuntime 炸穿内存；否决引入 Chromium 渲染 PDF 图表；否决为了跑分降级测试环境 Argon2 参数。

## 切片与证据

当前状态为 `implement`（已由老板确认冻结并排入 GitHub Milestone `0.0.4b`）。按 2 波并行拆分为 **5 张高内聚后端切片工单**（第 1 波：S1/AC-01、S2/AC-02、S3/AC-03；第 2 波：S4/AC-04、S5/AC-05；**仅 S3/AC-03 AI 防越权红线保留独立 `ultra` 红灯**，合齐后由全新干净 worktree 的 `Codex ultra` 统一跑 1 次版本级跨模块终审），由独立顶层工作树「`0.0.4b 父会话统筹`」交付并以单一集成 PR 合入 `main`，归档时同步勾销 [65 项追踪总账](../../docs/review/02-v2-traceability-ledger.md) 对应条目。
