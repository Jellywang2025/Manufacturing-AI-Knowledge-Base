# 强制开源组件锁定清单（Tech Lock）

> **效力级别**：仓库级强制门禁（依据 [ADR-0007](adr/0007-four-container-worker-tech-lock-and-eval-governance.md) 与 [桌 3 决议](review/table-03-tech-stack-and-oss.md)，2026-12-15 经老板批准锁定）。
> **审查否决规则**：自 `Spec-04` 起，凡在已锁定领域跳过白名单私自手搓薄封装（如原生 `<table>`、正则 SQL 解析器、裸 `httpx` 模型拼接等）的提交，在 OCR 审查与 `ultra` 独立验收阶段**直接一票否决**。确有例外须先经老板书面批准并在 Spec「约束与兼容」章登记原因。

---

## 一、强制复用开源白名单（禁止从零手搓）

| 能力领域 | 锁定开源方案 | 禁止手搓行为（否决红线） | 轻量化红线说明 |
| :--- | :--- | :--- | :--- |
| **前端 UI 与 B 端表单/表格** | **`Ant Design 5` + `ProComponents`**（`ProTable` / `ProForm` / `DrawerForm`）+ 精密工业白主题 Token 定制 | 严禁手搓原生 `<table>` 业务列表、严禁继续扩写极简自研 `ui.tsx` 与散落表单校验 | 淘汰 14 处原生 `<table>` 与 14 个零散手写 CSS |
| **前端请求缓存与路由分包** | **`TanStack Query`** + React Router 路由级 **`React.lazy`** | 严禁各模块散落裸写 `fetch()` 或手写自定义缓存 hook | 统一鉴权拦截、错误提示与失效刷新 |
| **画布布局与 YAML 对比** | 保留 `@xyflow/react`，补入 **`dagre` / `elkjs`** + **`react-diff-viewer-continued`** | 严禁继续写死不可拖拽坐标或仅靠纯文本 `<pre>` 展示版本差异 | 零重型 IDE 依赖 |
| **异构源库与多维表格接入** | **`dlt` (data load tool)** + SQLAlchemy 多方言（MSSQL / MySQL / Oracle / PG / SQLite）+ **`sqlglot`** AST 只读守门 + **`APScheduler`** 定时同步；**预留标准 REST/SaaS Source 插件位，首批扩展字节飞书多维表格（`feishu_bitable`）** | 严禁手写正则 SQL 词法拦截器；严禁为每种源库重写增量水位线与落仓框架 | 纯 Python 零新增容器；严禁引入 Airbyte / SeaTunnel / Airflow |
| **数据质量体检引擎** | **DuckDB SQL 规则下推** + YAML 声明式规则引擎（保留特色「白话核对单」桥接层） | 严禁再将 DuckDB 整表 `fetchall()` 拉入 Python 内存逐行跑规则 | 内存占用降低一个数量级，天然适配任意行业包 |
| **办公文档与扫描件解析** | 复用容器已安装的 **`Docling`**（统一开放 `.docx` / `.xlsx` / `.pptx` 与扫描件）+ **`RapidOCR`**（ONNXRuntime CPU） | 严禁为电子 PDF 继续堆叠脆弱的手搓坐标聚类与纯 Python 像素循环 | 近零额外镜像体积 |
| **离线本地向量与混合检索** | **`FastEmbed`**（复用现有 ONNXRuntime 运行纯 CPU 中文 `bge-small-zh-v1.5`）+ PostgreSQL `tsvector`/`pg_trgm` 混合召回 + `pgvector` **HNSW 索引** | 严禁在无外部 Embedding 服务时让知识问答直接 `503` 瘫痪；严禁无 HNSW 索引全表扫描 | 纯 CPU 可跑，约 ~100MB 轻量模型 |
| **管理层报告导出与中文水印** | **`WeasyPrint`**（HTML/CSS + 内置中文字体出 PDF）+ **`python-docx`**（Word）+ **`openpyxl`**（Excel）；防下载水印加载容器内置 **`fonts-wqy-microhei`**（或 `NotoSansCJK`） | 严禁仅支持导出 JSON；严禁使用不支持中文的 `ImageFont.load_default()` 静默跳过中文用户名 | 一次性打通 PDF/Word/Excel 与中文水印 |
| **LLM 网关与结构化输出** | 官方 **`openai` Python SDK** + **`tenacity`** 重试 + 原生 SSE 流式 + `response_format` 结构化约束 | 严禁手搓 `httpx` JSON 拼装请求；严禁吞掉上游错误码或不记录 Token `usage` 与延迟 | 统一兼容 Ollama / vLLM / DeepSeek / Qwen / OpenAI |
| **异步长任务与轻量事件队列** | PostgreSQL 任务表（`SELECT ... FOR UPDATE SKIP LOCKED`）+ 独立 **`worker`** 容器（4 容器拓扑）；事件层通过 **`EventBusPort` + Outbox** 抽象，未来可按配置插拔切换轻量 MQ（如 NATS JetStream / RabbitMQ / Kafka） | 严禁把长耗时 OCR/同步塞在单进程 Web 容器内用全局单锁串行阻塞；严禁无 `max_retries` 死信保护 | 零 Redis / 零 Celery / 零 RabbitMQ 强制依赖，守住 8–16G 单机私有化 |
| **MCP 协议传输层** | 官方 **`mcp` Python SDK** 原生能力（逐步向 FastMCP + Streamable HTTP 收敛） | 严禁继续膨胀手搓代理并强转 SDK 内部私有对象 | 降低 SDK 升级崩坏风险 |

---

## 二、严禁搬入的重型平台（轻量化负面清单）

为死守中小制造厂 **8–16G 内存单机一键私有化部署** 定位，以下重型组件**严禁默认引入**：
- OpenSearch / Elasticsearch、完整 OpenMetadata 平台、Apache Atlas、Neo4j 等重图库；
- Airflow / Airbyte / SeaTunnel 等重型数据平台；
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
