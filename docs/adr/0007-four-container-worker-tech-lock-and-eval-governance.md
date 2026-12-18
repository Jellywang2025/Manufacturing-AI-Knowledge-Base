---
status: accepted
date: 2026-12-15
deciders: 老板（7 张专题桌逐项拍板确认）、Antigravity 项目总统筹会话（整理落档）
---

# ADR-0007：4 容器独立 Worker 拓扑、开源组件锁定（Tech Lock）、可信 AI 评测与安全运维闭环

基于 V1 基线全量源码审计与 [桌 3](../review/table-03-tech-stack-and-oss.md) ~ [桌 7](../review/table-07-collaboration-governance.md) 决议，针对仓库暴露出的“手搓薄轮子 / 已装不用”、OCR 单容器 OOM 与 6.3 小时全局阻塞、RAG 假引用与持锁调模型、黄金案例锁死在 pytest 及账号安全闭环缺口，确立以下工程、AI、体验与交付运维决策：

## 决策一：4 容器单机拓扑与强制开源组件锁定（Tech Lock）

1. **4 容器轻量化拓扑与 PostgreSQL 独立 raw schema 替代 DuckDB（2026-12-18 架构排雷修订）**：
   - 在 [ADR-0004](0004-three-container-stack-and-yudao-inspired-rbac.md) 基础上，单机私有化拓扑微扩为 **4 容器**（`app` Web/MCP + 独立 `worker` 专跑 OCR / 定时同步 / 异步向量 / 统一事件消费 + `postgres` + `minio`），仍坚持零 Redis / 零 Elasticsearch / 零 Airflow 一键启停；全部容器必须配置 `mem_limit` / `cpus` 与健康检查；**全功能 4 容器单机推荐规格定为 16G 内存起步（8G 单机走外置 Embedding / 关闭离线重型 OCR 轻量档）**。
   - **消除跨容器 DuckDB 锁死（方案 A 已拍板）**：由于 DuckDB 底层不支持跨进程“一写多读”，`app` 与 `worker` 共享 `.duckdb` 文件存在必然并发锁死风险，自 `Spec-04a` 起**正式取消跨容器共享 DuckDB 文件**，将原始落仓表 `raw_*` 直接迁入已有 PostgreSQL 16 的按工作空间隔离独立 schema（`ws_raw_<workspace_id>`）。中小厂单批落仓上限本为 10 万行，PG 16 原生 MVCC 彻底实现 `app` 查数 / `worker` 同步 / `MCP` 查询 100% 无锁并发，同时支持 `pg_dump` 在线热备（不再依赖凌晨停机冷备 DuckDB）。
2. **强制 `Tech Lock` 白名单**：正式建立 [开源组件锁定清单](../tech-lock.md) 作为 Spec 与代码审查的一票否决门禁，核心锁定：
   - 前端：`Ant Design 5` + `ProComponents`（`ProLayout` / `PageContainer` / `ProTable` / `DrawerForm`，主题定制保留精密工业白；多标签页采用 URL Query 保留筛选态防止内存缓存串租户）+ `TanStack Query` + 路由 `React.lazy` + 画布 `dagre/elkjs` & `react-diff-viewer-continued`；
   - 数据接入：关系数据库只读抽取采用 **SQLAlchemy 2.0 多方言**（MSSQL/MySQL/Oracle/PG/SQLite）+ `sqlglot` AST 只读守门；REST/SaaS 数据源（首批**字节飞书多维表格 `feishu_bitable`**，带来源指纹防双向回环）采用 **`dlt` (data load tool)** 直落 PostgreSQL 独立 raw schema；**取消进程内 `APScheduler`**，定时调度统一由 PostgreSQL `SKIP LOCKED` 队列引擎驱动（支持跨容器热更新与多副本互斥）；
   - 文档与检索：普通 `.docx/.xlsx/.pptx` 采用纯 Python 轻库（`python-docx` + `openpyxl` + `python-pptx`，增量 `<3MB`、标准镜像原生可用），`Docling` + `RapidOCR` 专攻复杂 PDF/扫描件；引入 `FastEmbed`（纯 CPU 中文 `bge-small-zh-v1.5`，**仅在 `worker` 单点常驻**并通过内网接口 `/internal/embed` 供 `app` 调用以省去双份 ONNXRuntime 内存）+ PostgreSQL 混合召回 + `pgvector` HNSW 索引；
   - 导出与模型网关：`WeasyPrint`（PDF，前端导出附带 ECharts `getDataURL()` 静态图、纯后端导出嵌入轻量 SVG 图，严禁引入 Chromium）+ `python-docx` + `openpyxl`；官方 `openai` Python SDK（+ `tenacity` 重试、流式与兼容降级结构化校验）；体检引擎改 **PostgreSQL SQL 下推**；MCP 传输层向官方 SDK 原生能力收敛瘦身。

## 决策二：AI 工程化加固、可观测性与 Golden Eval 硬门禁

1. **RAG 重构与消假引用**：文档分块与全量向量入库全部迁入独立 `worker` 异步完成（消灭提问同步路径跨外部 HTTP 持有 PostgreSQL 行锁）；引入相似度阈值拒答机制，仅落库大模型正文显式引用的授权切片；一次性补齐多轮追问上下文与 SSE 流式输出；`LLM_MOCK_MODE=true` 改造为基于本地混合检索的确定性演示问答（消除 503）。
2. **经营分析 AI 自由度升级**：采用「参数化语义路由 + PostgreSQL 确定性引擎算死 + 受约束自然语言综合」，支持自然语言多维追问并保留数字回校验与原文溯源锚点，严禁退回裸 Text2SQL 或心算金额。
3. **OCR 分层放行与 AI 可观测**：死守金额/合同号/日期零误放行，对非关键描述字段放宽自动放行以降低人工复核压力；强制落盘 `prompt_version`、`model_name`、`latency_ms`、Token 用量与标准错误码，严禁静默吞错。
4. **Golden Eval 黄金评测门禁**：建设 RAG（拒答/越权）、经营历史单据回放（含“人工首日拿全数据”第四组对照）与 OCR 多版式合同三套评测集，**凡换模型、改 Prompt、改检索或上新分析场景必须跑通回归并留档对比**。

## 决策三：一键实景演示工作空间、全站历史全景与安全/运维闭环

1. **一键黄金工厂沙箱与全站历史可查**：
   - 在仅 FDE 超管可见的「工作空间管理」弹窗内提供「创建 OTC 实景演示工作空间」按钮（普通企业角色彻底不可见，严守生产界面零演示/Mock 开关红线；底层复用同源 CLI），同步升级静态夹具 `otc-workbook.xlsx`；
   - 在 `Spec-04` 与前端组件化升级同步交付首页风险 KPI 驾驶舱、16 页跨页业务导流、`Ctrl+K` 四合一权限快搜，并强制补齐**全站 8 类历史数据列表与详情/Diff 表单**（体检历史、落仓批次、映射版本、口径历史、FDE 审批历史草案、人工补录/校准台账、合同/报告/问答历史、全量审计历史）。
2. **安全、SSO 与单厂交付运维闭环**：
   - 补齐账号与部门全生命周期（编辑/停用/调角色/重置密码/踢下线/真实 `POST /auth/logout` 吊销/登录后改密/报告查已分享与撤回）、登录限流、全局安全响应头、容器内置 `fonts-wqy-microhei` 中文水印、以及含 IP/`request_id`/变更 diff/全动作汉化/筛选分页导出的合规级审计日志；
   - **V1.1 同步接入飞书 / 企业微信 OAuth 单点登录**（与 HITL 提案卡手机端拍板打通，纯断网厂完整保留加固本地账号双轨）；
   - 异步队列改 PG `SKIP LOCKED` + 按空间限流 + `max_retries=3` 死信防毒丸 OOM 死循环 + 保留 `stderr` 日志 + 优雅停机；清理 Windows `resource` 与 `x86_64` 硬编码，随着原始层迁入 PG 独立 schema 彻底消除跨容器 DuckDB 锁冲突、`sql_guard` 改参数化 `ANY(%s)` / `unnest`；升级为 `pg_dump` 在线热备（补定时调度、Windows PowerShell 兼容与失败告警）；纳入「**沙箱 → 客户内网配置脱敏迁移包**」。

## 决策四：6 条仓库级新协作铁律正式升格

将「专题分桌先行、Tech Lock 一票否决、机制+双实例反硬编码、全局 CRUD/全站历史/列表 DoD、黄金沙箱同步验收、先还底座债再叠新业务」正式写入 `AGENTS.md`、`spec/governance/working-agreement.md` 与 `spec/governance/spec-template.md`，对后续所有父子会话强制生效。

## Considered Options

- **备选 A：坚持严格 3 容器，在 `app` 内用进程池跑 OCR** — 否决。无法从操作系统内存边界彻底隔离 PyTorch/Docling 峰值内存，极易拖挂全厂 Web 与 MCP。
- **备选 B：前端继续沿用 Tailwind v4 + 补装 `shadcn/ui`** — 否决。`Ant Design 5 + ProComponents` 在复杂 B 端列表、筛选、树形部门选择与抽屉表单上交付效率显著更高，主题定制可同样保持精密工业白克制感。
- **备选 C：V1.1 暂不接企业 SSO，先纯靠本地账号** — 否决。结合老板已确认的企微/飞书卡片推送与飞书多维表格方向，V1.1 同步打通 OAuth SSO（保留断网本地双轨）能一步实现手机端免密拍板闭环。

## Consequences

- `docs/tech-architecture.md` 后续在 `Spec-04` 落地时同步更新容器拓扑与组件栈明细，本文档与 [开源组件锁定清单](../tech-lock.md) 构成新的权威约束。
- 后续启动新版本前，须先完成与老板共创的下一份大型 PRD 需求深化，将新业务诉求与 `Spec-04/05` 底座改造统一对齐。
