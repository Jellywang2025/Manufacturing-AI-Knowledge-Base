# Spec-04b：多源接入、AI 可信升级、多格式导出与一键沙箱引擎

- 名称：`connectors-ai-upgrade-exports-and-sandbox`
- 版本：`0.0.4b`
- 状态 `planned`
- 确认记录：2026-12-15 老板确认 7 张专题桌 33 项决议与 [PRD-v2](../../docs/PRD-v2.md)；2026-12-18 老板确认架构排雷细节——纯 Python 轻库开放 Office 解析（`Docling` 专攻扫描 PDF）、`FastEmbed` 仅在 `worker` 单点常驻供 `app` 内网调用、`WeasyPrint` 明确前端传图/后端纯 SVG 图表策略、飞书多维表格防回环指纹与关系库 SQLAlchemy 多方言分层接入。

## 目标和范围

承接 `Spec-04a`（`0.0.4a`）的稳固 PostgreSQL raw schema 与统一 `worker` 底座，一次性完成多源 ERP/飞书多维表格接入、全办公格式解析与中文水印修复、离线单点 `FastEmbed` 混合检索与流式多轮零假引用问答、首批 Golden Eval、多格式报告/整改单导出、MCP 瘦身、一键「华兴精密机械」实景沙箱灌数引擎及全站 8 类历史后端 API，为 `Spec-05` 前端焕新提供 100% 就绪的接口支撑。

- **本轮覆盖（版本 `0.0.4b` · 3 个内聚切片）**：
  1. **多源 ERP + 飞书多维表格接入、智能上传、PG 体检下推与源头整改单（`D3.2`、`ENHANCE FR-03/04`、`EX-B4`）**：
     - 关系数据库只读接入采用 **SQLAlchemy 2.0 多方言**（SQL Server / MySQL / Oracle / PostgreSQL / SQLite）+ 复用 `sqlglot` AST 只读守门（彻底删除 `connectors_db.py` 150 行手搓正则 SQL 词法分析器）；支持数据源编辑、删除、测连通、通过 `Spec-04a` 统一 PG 队列定时增量同步与批次重跑追溯；
     - REST/SaaS 数据源接入采用 **`dlt` (data load tool)** 并内置首批 **字节飞书多维表格（`feishu_bitable`）** 只读连接器（支持按修改时间增量拉取、主键去重、新增列平滑 Schema 演化落入 `ws_raw_<ws_id>`，并预留「来源水印指纹过滤」防止 `Spec-07` 双向回流时产生无限自触发循环）；
     - 文件上传新增 Excel/CSV 工作表名与首行列名自动嗅探预览接口；10 万行文件落仓 ≤ 30 秒；
     - 体检引擎由 Python `fetchall()` 全表拉内存改为 **PostgreSQL SQL 规则下推**；`custom` 类型 Data Gap 补录纳入自动复检；补齐并导出 PDF/Word 版 **「源头整改建议单」**（量化缺口导致的不可判订单数与风险金额）。
  2. **纯 Python Office 解析、中文水印、分层 OCR、单点 `FastEmbed` 混合流式问答与首批 Golden Eval（`D3.3/3.4`、`D4.2/4.3/4.4/4.5`、`EX-B3`、`ENHANCE FR-07/08/09`）**：
     - 普通办公文档（`.docx` / `.xlsx` / `.pptx` / `.md` / `.txt`）采用轻量纯 Python（`python-docx` + `openpyxl` + `python-pptx`，增量 `<3MB`、标准镜像开箱即用）统一纳入四态显式 ACL 与未知状态排除，补齐文档删除、换版、改有效状态与筛选分页；复杂 PDF/扫描件继续使用独立离线 `Docling` + `RapidOCR`；
     - 修复防下载预览水印：加载容器内置 `fonts-wqy-microhei`，清晰烧录员工中文姓名、工号与查阅时间；
     - OCR 死守「金额 / 合同号 / 关键日期」0 误放行，非关键描述字段按置信度放宽自动放行（评测集 ≥ 70%），开放页级识别进度查询（`current_page / total_pages`）；
     - 引入 `FastEmbed`（纯 CPU 中文 `bge-small-zh-v1.5`，**仅在 `worker` 单点常驻**并暴露内网接口 `/internal/embed` 供 `app` 调用以省掉双份 ONNXRuntime 内存）+ PostgreSQL `tsvector`/`pg_trgm` 混合召回 + `pgvector` HNSW 索引；切块与向量入库全在 `worker` 异步完成（消灭提问路径跨外部 HTTP 持有 DB 行锁）；
     - 知识问答升级为多轮追问上下文 + SSE 流式输出（本地检索前置 ≤ 0.5 秒）；低于最小相似度阈值诚实拒答且 `Citation = 0`，仅落库正文显式标注 `[1][2]` 的授权切片彻底消灭假引用；`LLM_MOCK_MODE=true` 改造为基于授权切片的确定性本地演示问答（消灭 503）；合同台账开放默认分页列表与多维检索；
     - LLM 网关替换为官方 **`openai` Python SDK** + `tenacity` 重试 + 兼容降级结构化校验（按模型支持自动切换 `json_schema`/`json_object` + Pydantic 校验）；强制落盘 `prompt_version`、`model_name`、`latency_ms`、Token `usage` 与标准错误码；
     - 落地首批 **Golden Eval 回归评测集（RAG ≥ 50 题 + OCR 多版式合同样本）** 及硬通过线自动化校验脚本。
  3. **多格式报告导出、撤回分享、MCP 传输瘦身、一键沙箱引擎与全站 8 类历史 API（`ENHANCE FR-02/11/12`、`D5.1/5.2`、`NEW FR-18` 后端、`PR-05`）**：
     - 分析报告库新增 `WeasyPrint` PDF（含中文字体；前端导出时附带 ECharts `getDataURL()` 静态图，纯 API 后端导出嵌入轻量 SVG 统计图，严禁引入 Chromium）、`python-docx` Word、`openpyxl` Excel、Markdown 导出；补齐删除报告、查询已分享名单与一键撤回分享接口；
     - MCP 传输层向官方 `mcp` SDK 原生能力收敛瘦身（剔除脆弱私有内部类魔改）；FDE 治理草案接口开放全状态历史（待审批/已批准/已驳回）筛选分页；
     - 交付后端一键创建 **「华兴精密机械有限公司」** 动态相对日期实景演示工作空间引擎（按真实四层岗位分工预置 FDE/财务专员/销售专员/商务专员/财务总监/销售总监/老板账号，供 FDE 超管弹窗与 CLI 同源调用），同步升级 `backend/tests/fixtures/otc/otc-workbook.xlsx` 与生成脚本；
     - 补齐并统一全站 **8 类历史列表与全局「变更与追溯总览」分页筛选接口**（10 万行级 ≤ 1.0 秒），供 `Spec-05` 前端直接消费。
- **延后处理**：
  - 前端 `Ant Design 5 + ProLayout` 三中心壳层、站内统一对话基础壳、驾驶舱与 8 类历史前端页面 → 见 [Spec-05](05-frontend-antd-history-panorama-and-demo-sandbox.md)（`0.0.5`）；
  - `ontology_core` 独立子包、通用多指标裁决、交付承诺与多主体 → 见 [Spec-06a](06a-ontology-core-multi-metric-and-commitments.md)（`0.0.6a`）。

引用术语与决策：[GLOSSARY.md](../../GLOSSARY.md)、[PRD-v2](../../docs/PRD-v2.md)、[65 项追踪总账](../../docs/review/02-v2-traceability-ledger.md)、[ADR-0007](../../docs/adr/0007-four-container-worker-tech-lock-and-eval-governance.md)、[Tech Lock](../../docs/tech-lock.md)。

## 业务行为和验收

| 验收编号 | 关键用例与前置状态 | 公开入口与输入 | 可观察的预期结果 | 验证方式 |
| :--- | :--- | :--- | :--- | :--- |
| AC-01 | 多源 ERP + `dlt` 飞书多维表接入、智能上传、PG SQL 体检下推与源头整改单：构造 SQLite/PG 与模拟 MSSQL/MySQL/飞书多维表（含中途新增列与自写指纹行）+ 含标准缺口与 `custom` 缺口的数据 | 新增/编辑/测试/同步数据源并尝试注入写 SQL；上传 Excel 嗅探 Sheet 与表头；运行 PG SQL 下推体检并补录 `custom` 缺口；导出 PDF/Word 版「源头整改建议单」 | 非只读 SQL 经 `sqlglot` AST 100% 拦截；飞书多维表新增列平滑演化落入 `ws_raw_<ws_id>` 且正确过滤带自写指纹记录；10 万行 Excel 落仓 ≤ 30s；`custom` 缺口补录触发自动复检；源头整改单准确量化缺口订单与风险金额并输出可读 PDF/Word | 后端契约测试 + 多源集成测试 |
| AC-02 | 纯 Python Office、中文水印、分层 OCR、单点 `FastEmbed` 零假引用流式问答与首批 Golden Eval（**AI 防越权红线，保留独立 `ultra` 红灯**）：断网/无外部 Embedding 环境下上传 `.docx/.xlsx/.pptx/.md` 与红章扫描合同并提问 | 以中文姓名员工预览防下载件；查询 OCR 页级进度与关键/非关键放行结果；通过 `app → worker:/internal/embed` 发起多轮流式 SSE 提问（含无关问题与越权探测）；开启 `LLM_MOCK_MODE=true` 提问；运行 RAG（≥50 题）与 OCR Golden Eval | 全办公格式在标准主镜像原生解析并穿透四态 ACL；防下载预览清晰渲染员工中文姓名+工号+时间；金额/合同号/日期误放行 = 0、非关键字段放行 ≥ 70%；本地检索 ≤ 0.5s 且全程不跨外部 HTTP 持 DB 锁；无关问题拒答且 `Citation = 0`；仅落库正文显式引用切片；Mock 模式返回带真实原文锚点答复（零 503）；AI 调用全量落盘观测字段；RAG 越权=0%、忠实度 ≥95%、拒答 ≥95%、Top-10 ≥85% | 独立红灯安全测试 + Golden Eval 自动化回归 + 水印像素校验 |
| AC-03 | 多格式报告导出、撤回分享、MCP 瘦身、一键沙箱引擎与全站 8 类历史 API：保存含机密合同报告并分享；调用一键「华兴精密机械」沙箱引擎；查询 8 类历史分页接口 | 导出报告为 PDF（含前端传图与纯后端 SVG 双路径）/Word/Excel/Markdown；查已分享名单并撤回后以被撤回人复查；分别以普通企业账号与 FDE 超管调用建演示空间接口；查询 8 类历史分页 | 4 种格式文件非空且中文与图表完整；撤回分享后原对象立即返 `403`；普通账号建演示空间返 `403`，FDE 超管一键生成含四层角色 + 6 条 OTC 故事线 + 动态日期的完整空间且手工导入升级版 `otc-workbook.xlsx` 跑通全链路；8 类历史与 FDE 全历史草案分页 ≤ 1.0s | 后端契约测试 + 端到端沙箱回归 |

## 页面与交互原型要点（本版后端支撑项）

本版所有多源配置、Sheet 嗅探、源头整改单导出、中文水印、流式多轮问答、多格式报告导出、8 类历史分页与一键「华兴精密机械」创建接口契约均与 `Spec-05` 前端原型字段 1:1 对齐。

## 约束与兼容

- **强制复用校验（Tech Lock）**：严格执行 [Tech Lock](../../docs/tech-lock.md)——关系库用 SQLAlchemy 多方言 + `sqlglot`、飞书多维表用 `dlt`；普通 Office 用 `python-docx` + `openpyxl` + `python-pptx`；扫描 PDF 用 `Docling` + `RapidOCR`；`FastEmbed` 单点常驻 `worker`；导出用 `WeasyPrint`（前端 `getDataURL()` 或后端纯 SVG，禁 Chromium）+ `python-docx` + `openpyxl`；网关用官方 `openai` SDK + `tenacity`；体检用 PG SQL 下推。
- **反硬编码双实例声明**：① 连接器以「关系库（PG/SQLite/MSSQL 适配）+ REST/SaaS（`feishu_bitable`）」双异构源验证；② Data Gap 自动复检以「标准缺口 + `custom` 缺口」双实例验证；③ 报告导出以「履约分析 + 回款归因」双报告验证 4 格式导出。
- **AI 与 Golden Eval 门禁**：落地并跑通 RAG（≥50 题）与 OCR 多版式样本首批 Golden Eval 基准。
- **设计期有界 POC 计划（执行前必跑，暂未启动）**：验证 ① `dlt` 写 PostgreSQL `ws_raw_<id>` 列演化与 SQLAlchemy `pymssql` 兼容老旧 SQL Server TLS；② `worker` 单点 `FastEmbed` 内网 `/internal/embed` 延迟与内存峰值（含与 `Docling` 隔离/共存策略）；③ `WeasyPrint` 在 Debian 容器中文字体与 SVG/PNG 嵌入体积耗时。
- **已被否决的备选方案及原因**：否决在主镜像强绑 `Docling` 跑普通 Office；否决 `app` 与 `worker` 双份加载 ONNXRuntime 炸穿内存；否决引入 Chromium 渲染 PDF 图表。

## 切片与证据

当前状态为 `planned`。按分级提速规范拆分为 **3 张高内聚后端切片工单**（对应 AC-01 ~ AC-03，仅 AC-02 AI 防越权红线保留独立 `ultra` 红灯，合齐后统一跑 1 次 `ultra` 跨模块终审），由独立顶层工作树「`0.0.4b 父会话统筹`」交付并以单一集成 PR 合入 `main`，归档时同步勾销 [65 项追踪总账](../../docs/review/02-v2-traceability-ledger.md) 对应条目。
