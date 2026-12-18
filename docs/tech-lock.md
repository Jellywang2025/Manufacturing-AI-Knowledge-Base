# 强制开源组件锁定清单（Tech Lock）

> **效力级别**：仓库级强制门禁（依据 [ADR-0007](adr/0007-four-container-worker-tech-lock-and-eval-governance.md) 与 [桌 3 决议](review/table-03-tech-stack-and-oss.md)，2026-12-15 经老板批准锁定，2026-12-18 按方案 A 架构排雷更新）。
> **审查否决规则**：自 `Spec-04a` 起，凡在已锁定领域跳过白名单私自手搓薄封装（如原生 `<table>`、正则 SQL 解析器、裸 `httpx` 模型拼接等）的提交，在 OCR 审查与 `ultra` 终审阶段**直接一票否决**。确有例外须先经老板书面批准并在 Spec「约束与兼容」章登记原因。

---

## 一、强制复用开源白名单（禁止从零手搓）

| 能力领域 | 锁定开源方案 | 禁止手搓行为（否决红线） | 轻量化红线说明 |
| :--- | :--- | :--- | :--- |
| **前端成熟中后台框架与组件** | **`Ant Design 5` + `ProComponents`**（**`ProLayout` 一步到位三中心可折叠多级导航 + `PageContainer` 面包屑 + URL Query 保留筛选态的轻量多标签页 Multi-Tab + `ProTable` 工具栏（列显隐/密度/刷新/分页）+ `ProForm` / `DrawerForm`（三档标准抽屉）+ `App.useApp()` + ErrorBoundary + 声明式路由菜单注册表**）+ 精密工业白主题 Token 定制 | 严禁手搓 div 侧栏/顶栏壳层、严禁手搓原生 `<table>` 业务列表、严禁把新建/编辑/详情大表单塞进居中弹窗、严禁自研内存 Keep-Alive 缓存池引发跨工作空间脏态泄露、严禁继续扩写极简自研 `ui.tsx` 与散落手写 CSS | 站在成熟企业级框架肩膀上，淘汰 14 处原生 `<table>` 与拼凑页面，`Spec-05` 一步到位三中心骨架零返工 |
| **前端请求缓存与路由分包** | **`TanStack Query`** + React Router 路由级 **`React.lazy`** | 严禁各模块散落裸写 `fetch()` 或手写自定义缓存 hook | 统一鉴权拦截、错误提示与失效刷新 |
| **画布布局与 YAML 对比** | 保留 `@xyflow/react`，补入 **`dagre` / `elkjs`** + **`react-diff-viewer-continued`** | 严禁继续写死不可拖拽坐标或仅靠纯文本 `<pre>` 展示版本差异 | 零重型 IDE 依赖 |
| **分析落仓与异构源接入** | 原始层 `raw_*` 直落 **PostgreSQL 16 独立 schema（`ws_raw_<ws_id>`）**（替代跨容器 DuckDB）；关系库只读采用 **SQLAlchemy 2.0 多方言**（MSSQL / MySQL / Oracle / PG / SQLite）+ **`sqlglot`** AST 只读守门；REST/SaaS（首批**字节飞书多维表格 `feishu_bitable`**，含来源指纹防双向回环）采用 **`dlt` (data load tool)**；定时同步由统一 PG `SKIP LOCKED` 队列调度 | 严禁跨容器共享 `.duckdb` 文件锁；严禁手写正则 SQL 词法拦截器；严禁引入进程内 `APScheduler` 制造跨容器配置不同步与多副本重复触发 | 纯 Python 零新增容器、PG MVCC 100% 无锁并发 + `pg_dump` 在线热备；严禁引入 Airbyte / SeaTunnel / Airflow |
| **数据质量体检引擎** | **PostgreSQL SQL 规则下推**（对 `ws_raw_<ws_id>` 聚合与关联扫描）+ YAML 声明式规则引擎（保留特色「白话核对单」桥接层） | 严禁将整表 `fetchall()` 拉入 Python 内存逐行跑规则 | 内存占用降低一个数量级，天然适配任意行业包与并发查数 |
| **办公文档与扫描件解析** | 普通 Office（`.docx` / `.xlsx` / `.pptx`）采用极轻纯 Python（**`python-docx` + `openpyxl` + `python-pptx`**，增量 `<3MB`、标准主镜像原生可用）；复杂 PDF 与扫描件使用独立离线环境 **`Docling` + `RapidOCR`**（ONNXRuntime CPU） | 严禁把普通 Office 解析强绑至隔离在 `/opt/ocr` 的重型 `Docling` 导致标准镜像不可用；严禁为电子 PDF 继续堆叠脆弱的手搓坐标聚类 | 保持标准主镜像轻量化，零额外重型模型包依赖 |
| **离线本地向量与混合检索** | **`FastEmbed`**（纯 CPU 中文 `bge-small-zh-v1.5`，**仅在 `worker` 单点常驻**，通过内网接口 `/internal/embed` 供 `app` 调用）+ PostgreSQL `tsvector`/`pg_trgm` 混合召回 + `pgvector` **HNSW 索引** | 严禁在 `app` 与 `worker` 双容器同时加载 ONNXRuntime 导致双份内存爆炸；严禁无外部 Embedding 时让问答 `503` 瘫痪；严禁无 HNSW 索引全表扫描 | 纯 CPU 可跑、单点常驻省掉整份内存（全功能推荐 16G，8G 可切外置 Embedding 档） |
| **管理层报告导出与中文水印** | **`WeasyPrint`**（HTML/CSS + 内置中文字体出 PDF；前端导出传 ECharts `getDataURL()` 图片，纯后端无头导出嵌入轻量 SVG 图）+ **`python-docx`**（Word）+ **`openpyxl`**（Excel）；防下载水印加载容器内置 **`fonts-wqy-microhei`**（或 `NotoSansCJK`） | 严禁仅支持导出 JSON；严禁为画图引入 Chromium 炸穿单机内存；严禁使用不支持中文的 `ImageFont.load_default()` 静默跳过中文用户名 | 一次性打通 PDF/Word/Excel 与中文水印 |
| **LLM 网关与结构化输出** | 官方 **`openai` Python SDK** + **`tenacity`** 重试 + 原生 SSE 流式 + 兼容降级结构化校验（按模型能力切换 `json_schema` / `json_object` + Pydantic 校验） | 严禁手搓 `httpx` JSON 拼装请求；严禁吞掉上游错误码或不记录 Token `usage` 与延迟；严禁跨外部 HTTP 持有数据库行锁 | 统一兼容 Ollama / vLLM / DeepSeek / Qwen / OpenAI |
| **异步长任务、定时调度与轻量事件队列** | 单一 **PostgreSQL 任务与事件引擎（`SELECT ... FOR UPDATE SKIP LOCKED`）**（或轻量库 `Procrastinate`）运行在独立 **`worker`** 容器（4 容器拓扑），统一承载 OCR / 定时同步 / 异步向量 / Outbox 事件消费；事件层对外保留 **`EventBusPort`** 抽象，未来可按配置零改码插拔外部 MQ（NATS JetStream / RabbitMQ / Kafka） | 严禁把长耗时 OCR/同步塞在单进程 Web 容器内用全局单锁串行阻塞；严禁维护两套重复 PG 队列或引入 `APScheduler`；严禁无 `max_retries` 死信保护 | 零 Redis / 零 Celery / 零 RabbitMQ 强制依赖，全功能推荐 16G 单机私有化 |
| **MCP 协议传输层** | 官方 **`mcp` Python SDK** 原生能力（逐步向 FastMCP + Streamable HTTP 收敛） | 严禁继续膨胀手搓代理、强转 SDK 内部私有对象，或为毫秒级中途撤权魔改底层帧传输 | 降低 SDK 升级崩坏风险，减少无效返修 |

---

## 二、严禁搬入的重型平台（轻量化负面清单）

为死守中小制造厂 **16G 推荐内存（8G 轻量档）单机一键私有化部署** 定位，以下重型组件**严禁默认引入**：
- OpenSearch / Elasticsearch、完整 OpenMetadata 平台、Apache Atlas、Neo4j 等重图库；
- Airflow / Airbyte / SeaTunnel / Chromium 无头浏览器渲染服务等重型平台；
- Redis / Celery / RabbitMQ / Kafka 作为单机版强制必选基础设施（仅允许在 `EventBusPort` 抽象后作为中大型集团可选插件接入）。

---

## 三、严禁外包/替换的自研核心护城河

以下 6 项为产品区别于通用 ChatBI / RAG 工具的根本壁垒，**必须坚持高质量自研并持续加固**：
1. 唯一服务端三维统一鉴权引擎 `PermissionContext`（UI / RAG / 原件 / 经营查数 / MCP 全同源）；
2. 单文件「公司-部门-个人」四态显式 ACL 与「上传权 ≠ 阅读权」防泄密机制；
3. 双面物理隔离 MCP（企业只读消费面 + FDE 治理面）与发布就绪红绿灯门禁；
4. 确定性经营风控红线（缺签收不判延期、缺账期不判逾期、合产未分配诚实标待定、零心算）；
5. 扫描件 OCR 纠偏回溯更正链（历史问答保留原值并醒目标注「已更正及新值」）；
6. FDE 过程档案与企业知识空间物理/逻辑硬隔离，以及基于 `ontology_core` + 独立 **Harness** 的行业本体与 STOP 人工闸门体系。
