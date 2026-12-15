# 桌 3 · 去手搓与开源生态锁定（技术桌）

> **本桌纪律**：只聊开源组件选型、优缺点对比、改造成本、自研护城河边界以及强制 `Tech Lock` 锁定白名单。**严禁混入具体业务流程或组织管理讨论。**
> **硬约束死守**：必须维持中小制造厂 **单机 8–16G 内存、极简容器私有化** 边界——严禁为“用开源”把 OpenSearch / Airflow / Airbyte / Neo4j / Celery+RabbitMQ 等吃光整台服务器的重型平台搬进来！

---

## 一、核心诊断：比“没装开源库”更冤的是“装了库却不用，反手自己手搓”

源码审计发现仓库内存在 **5 处典型的“已装不用 + 重复造轮子”**：
1. **已装 `sqlglot>=27`**，但 `ingestion/connectors_db.py:16-240` 手搓了 150 行正则 SQL 词法分析器做只读拦截；
2. **已装 `tailwindcss@4.2`**，全仓 TSX 仅用 25 处，反而手写了 14 个独立 `.css` 文件（>1,230 行）并漏定义了 3 处 `var(--accent-soft)`；
3. **容器已装 `fonts-wqy-microhei`**（`deploy/Dockerfile:19`），水印代码 `preview.py:74-79` 却调用 `ImageFont.load_default()` 跳过中文名；
4. **已用 `DuckDB`**，但 `ingestion/quality_engine.py:94-387` 把整表 `fetchall()` 拉入 Python 内存逐行跑规则，未做 SQL 聚合下推；
5. **已装 `Docling 2.74.0`**，它原生支持 `.docx/.xlsx/.pptx` 解析，但代码强行把资料库限制在 PDF/图片，且对电子 PDF 仍手搓脆弱的坐标聚类与四层循环像素红章检测。

---

## 二、开源生态替换 vs 自研护城河全景对照表

| 能力领域 | 当前手搓现状与源码痛点 | 推荐开源替换方案（守住轻量化红线） | 优缺点与改造成本 |
| :--- | :--- | :--- | :--- |
| **1. 前端 UI / 表格 / 表单 / 请求** | 62 行 `ui.tsx`、14 处原生 `<table>`、手写表单校验、45 行 `use-resource.ts` + 6 处散落原生 `fetch`、顶层静态导入 16 页 | **路线 A（B 端效率极速派）**：`Ant Design 5` + `ProComponents`（ProTable/ProForm/DrawerForm）+ `TanStack Query`<br>**路线 B（延续精密工业白 Tailwind 派）**：标准 `shadcn/ui`（Radix UI）+ `TanStack Table` + `React Hook Form + Zod` + `TanStack Query` + 路由 `React.lazy` | **A**：开箱消灭 70% 列表搜索/分页/筛选/树形选择债，缺点是需做一次主题 token 定制保住“精密工业白”；成本中（1~2 周）。<br>**B**：完美契合既有视觉规范与 Tailwind v4，可控性极高；成本中（1~2 周）。 |
| **2. 画布布局与 YAML 审阅** | React Flow 节点禁拖、手算两列坐标、无 YAML Diff 与版本对比 | 保留 `@xyflow/react`，补入 `dagre` / `elkjs` 自动布局 + `react-diff-viewer-continued`（或 `@monaco-editor/react`） | 极轻量，改造成本低（2~3 天），FDE 专业体感拉满 |
| **3. 异构 ERP 数据库连接器与增量同步** | 仅支持 PG / 本地 SQLite，无 MSSQL/MySQL/Oracle/国产库，无定时增量同步，手搓正则 SQL 拦截 | **`dlt` (data load tool)** 或 **SQLAlchemy 方言**（`pyodbc`/`pymssql` + `pymysql` + `oracledb`）直落 DuckDB + **复用 `sqlglot`** 做统一只读 AST 校验 + `APScheduler` 轻量定时 | 严禁上 Airbyte/SeaTunnel；`dlt` 纯 Python 零额外容器、原生支持增量水位线落 DuckDB；改造成本中（约 1 周） |
| **4. 办公文档解析** | 仅支持 PDF/图片，不支持制造厂主力 `.docx/.xlsx/.md/.txt` | 直接复用已安装的 **`Docling`**（Office 原生解析）或补入微软轻量库 **`MarkItDown`** | 几乎零新增镜像体积；改造成本低（2~4 天） |
| **5. 离线本地 Embedding + 混合检索** | 强依赖外部 `/embeddings`，无本地模型、无 BM25、无 pgvector 索引 | **`FastEmbed`**（复用现有 `onnxruntime` 跑 `bge-small-zh-v1.5` 量化纯 CPU 模型）+ PostgreSQL 原生 `tsvector`/`pg_trgm`（或 `pg_search` BM25）混合召回 + `pgvector` **HNSW 索引** | 纯 CPU 断网立即可用、物料号/合同号精确召回暴增；改造成本低-中（3~5 天） |
| **6. 报告导出与中文水印** | 仅支持导出 JSON；水印跳过中文 | **`WeasyPrint`**（HTML/CSS + 内置中文字体直接出高质量 PDF，含 ECharts 静态图）+ `python-docx` + 已有 `openpyxl`；水印直接加载容器内 `fonts-wqy-microhei`（或 `NotoSansCJK`） | 一次打通管理层 PDF/Word/Excel 交付并秒修中文水印；改造成本低（3~4 天） |
| **7. LLM 网关与结构化输出** | 352 行手搓 `httpx` JSON 拼接，无流式、无 `response_format`、无重试/熔断、无 Token 统计 | 替换为官方 **`openai` Python SDK**（或轻量 `litellm`）+ `tenacity` 重试 + 原生 SSE 流式输出 + Pydantic 结构化输出解析 | 代码减半、天然兼容 Ollama/vLLM/DeepSeek/Qwen/OpenAI、原生拿到 `usage` 与标准错误码；成本低（2~3 天） |
| **8. 数据质量体检引擎** | Python `fetchall()` 全表拉内存逐行跑，写死 9 张 OTC 表 | **DuckDB SQL 规则下推** + YAML 声明式规则引擎（可选借鉴/轻量集成 **Soda Core** 或 **Pandera** 语义，保留特色「白话核对单」桥接层） | 内存占用下降 10x+、天然适配任意新行业模板包；成本中（4~6 天） |
| **9. 异步长任务队列** | `asyncio.create_task` + 0.4s 轮询 + 全局单 PG advisory lock | **PostgreSQL 任务表（`SELECT ... FOR UPDATE SKIP LOCKED`）或轻量 Python 库 `Procrastinate` / `River`-style PG 队列**，拆出独立 `worker` 容器进程 | 零新增 Redis/RabbitMQ 容器，彻底支持多 worker、重试上限、死信队列与优雅停机；成本中（3~5 天） |
| **10. MCP 传输层** | 官方 `mcp>=1.30` 外手搓 1,100 行脆弱代理，强耦合 SDK 私有对象 | 升级对齐官方 **`mcp` SDK 原生 FastMCP + Streamable HTTP**，大幅瘦身 `transport.py` 并剔除私有类强转 | 降低升级崩坏风险、兼容新版 MCP 客户端；成本中（3~5 天） |
| **11. 必须坚持自研的绝对护城河（严禁外包/替换）** | 三维统一 `PermissionContext`、单文件四态 ACL、双面物理隔离 MCP + 红绿灯门禁、确定性经营风控红线、OCR 纠偏回溯更正链、FDE 过程档案硬隔离 | **持续自研加固，绝不外包** | 这些才是区别于开源 ChatBI/RAG 玩具的核心商业壁垒 |

---

## 三、关于开源本体参考项目的客观选型结论

针对老板提到的 GitHub 开源本体/数仓项目：
- **OpenMetadata / Apache Atlas**：元数据模型与血缘设计极佳，适合**抄设计思想**，但整套部署重度依赖 OpenSearch/ES + 调度栈，内存吃紧，**严禁整套搬入单机 3 容器产品**；
- **Cube.dev / dbt MetricFlow**：声明式语义层与多指标定义语法极优雅，非常适合直接借鉴来重构我们的通用 `MetricSpec` 口径裁决引擎；
- **Neo4j / TerminusDB 等重图库**：在中小制造厂单机百万级数据规模下，**PostgreSQL（元数据/关系/ACL/向量）+ DuckDB（OLAP）+ 声明式 YAML** 足以覆盖 90% 本体图遍历与量化场景，无需引入图数据库增加运维负担。

---

## 四、本桌待老板逐项拍板清单（决策卡）

- **[D3.1] 前端组件生态路线锁定（二选一，锁进 Tech Lock）**：
  - 选项 A：**`Ant Design 5` + `ProComponents`**（B 端交付速度最快、表单/表格/树形选择最全，做主题定制保留精密工业白克制感）
  - 选项 B：**标准 `shadcn/ui`（Radix UI）+ `TanStack Table` + `React Hook Form + Zod`**（100% 延续现有 Tailwind v4 + 精密工业白基因，现代感最强）
- **[D3.2] 异构 ERP 只读连接器选型锁定**：
  - 选项 A：**`dlt` (data load tool) + SQLAlchemy 方言**（优先覆盖 MSSQL / MySQL / Oracle / PG / SQLite，内置增量水位线落 DuckDB）
  - 选项 B：轻量 **SQLAlchemy 2.0 多方言连接器 + `sqlglot` AST 只读守门 + `APScheduler`**（可控度更高、依赖更薄）
- **[D3.3] 办公文档解析选型锁定**：
  - 选项 A：直接复用已安装的 **`Docling`** 开放 `.docx / .xlsx / .pptx`（镜像体积近乎零增量，统一解析管线）
  - 选项 B：引入微软 **`MarkItDown`** 专攻轻快 Office/MD 转 Markdown，`Docling` 专注复杂扫描件
- **[D3.4] 本地离线 Embedding 方案锁定**：
  - 选项 A：**`FastEmbed`（复用现有 ONNXRuntime 跑 `bge-small-zh-v1.5`）+ PostgreSQL 混合召回**（纯 CPU 开箱即用，增加约 ~100MB 模型体积）
  - 选项 B：先只做 PostgreSQL 全文/BM25 作为无外部 Embedding 时的降级兜底，不内置本地向量模型
- **[D3.5] 容器拓扑红线微调**：
  - 选项 A：允许从 3 容器微扩为 **4 容器**（`app` Web/MCP + 独立 `worker` 跑 OCR/同步/事件 + `postgres` + `minio`，仍单机一键启停、零 Redis/ES，彻底防止 OCR OOM 拖垮全站）
  - 选项 B：坚持严格 3 容器，在 `app` 容器内通过独立进程池 + 严格内存限制隔离 OCR


---

## 五、✅ 老板最终决议（2026-12-15 已锁定 · 正式 Tech Lock 基线）

1. **无争议纠偏与标配替换（全锁进 Tech Lock 白名单，禁止手搓）**：
   - 复用已装 `sqlglot` 干掉连接器 150 行正则 SQL 词法分析器；体检引擎改 DuckDB SQL 下推；防下载水印直接加载容器内置 `fonts-wqy-microhei`；
   - LLM 网关替换为官方 **`openai` Python SDK**（含 `tenacity` 重试、流式与 Token 统计）；
   - 报告导出锁定 **`WeasyPrint`（PDF）+ `python-docx`（Word）+ `openpyxl`（Excel）**；
   - 画布补入 **`dagre/elkjs`** 自动布局 + **`react-diff-viewer-continued`**；前端统一收口 **`TanStack Query`** + 路由级 **`React.lazy`**；
   - MCP 传输层向官方 `mcp` SDK 原生能力收敛瘦身；
   - 坚持自研绝对护城河（三维 `PermissionContext`、单文件四态 ACL、双面物理隔离 MCP + 红绿灯、确定性风控红线、OCR 纠偏更正链、FDE 隔离）。
2. **[D3.1] 前端组件生态锁定**：**`Ant Design 5` + `ProComponents`**（ProTable / ProForm / DrawerForm，通过主题 Token 定制保住“精密工业白”克制感，彻底告别手搓 `ui.tsx` 与原生 `<table>`）。
3. **[D3.2] 异构 ERP 与多维表格只读连接器锁定**：**`dlt` (data load tool) + SQLAlchemy 多方言**（MSSQL / MySQL / Oracle / PG / SQLite）+ `sqlglot` AST 只读守门 + `APScheduler` 定时同步；**架构正式预留标准 REST/SaaS Source 插件位，并将字节「飞书多维表格（`feishu_bitable`）」列为首批扩展只读数据源**（承接 Schema 演化、按修改时间增量拉取及未来轻量化 Data Gap 补录）。
4. **[D3.3] 办公文档解析锁定**：**直接复用已安装的 `Docling`** 开放 `.docx / .xlsx / .pptx` 解析，保持统一解析管线与近零镜像增量。
5. **[D3.4] 本地离线向量与混合检索锁定**：**`FastEmbed`**（复用现有 ONNXRuntime 跑中文 `bge-small-zh-v1.5` 纯 CPU 模型）+ PostgreSQL 混合召回 + `pgvector` HNSW 索引。
6. **[D3.5] 单机私有化容器拓扑锁定**：由 3 容器微扩为 **4 容器**（`app` Web/MCP + 独立 `worker` 专跑 OCR / `dlt` 定时同步 / 异步向量 / 事件消费 + `postgres` + `minio`，仍保持零 Redis/ES、单机一键启停）。
