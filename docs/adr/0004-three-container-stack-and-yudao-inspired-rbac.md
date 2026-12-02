---
status: accepted
date: 2026-12-02
deciders: 老板（技术栈、容器与基础设施策略确认）、Antigravity 父编排会话（调研整理）
---

# ADR-0004：采用 3 容器轻量化技术栈，借力 FastAPI 官方模板骨架与芋道/RuoYi 成熟系统基础设施模型

项目面向制造企业单厂内网私有化交付与 FDE 多客户沙箱诊断双形态，在当前无国产信创与强制 Java 限制的前提下，确立以实用主义、极简运维与零重复造轮子为核心的技术底座决策：

1. **极简 3 容器部署拓扑（Docker Compose 一键启停）**：
   - **`app`**：单一应用镜像承载前端静态资源（React + TypeScript + Vite + Tailwind + shadcn/ui）、FastAPI 业务与权限网关、官方 Python MCP SDK 服务端，以及按 `workspace_id` 物理分库的嵌入式 **DuckDB**（`data/duckdb/{workspace_id}.duckdb`）与 **SQLGlot** 只读 SQL 护栏。
   - **`postgres`**：PostgreSQL 16 + `pgvector`，统一承载工作空间元数据、类芋道 RBAC 组织权限、FDE 里程碑与过程备注、口径裁决卡、Data Gap、文档元数据与向量/全文检索索引，实现“权限预过滤 + 检索”同库事务执行。
   - **`minio`**：S3 兼容对象存储，提前消除后期海量合同扫描件、Excel 包与过程附件的本地磁盘迁移技术债；通过 `fde-archive/`、`enterprise-docs/`、`raw-uploads/` 物理前缀严格隔离，禁止匿名直链，全部访问经后端逐次鉴权代理或签发短效只读流。
2. **站在巨人肩膀上的借力策略**：
   - **工程骨架**：借鉴 FastAPI 官方 `fastapi/full-stack-fastapi-template`（MIT）的前后端一体化目录、Alembic 迁移、OpenAPI 类型生成与 Pytest/Vitest 工程规范。
   - **基础设施数据模型与规则**：直接沿用芋道 / `RuoYi-FastAPI` 沉淀多年的 7 张经典系统表与规则（`sys_user`、`sys_dept` 含 `ancestors` 祖级路径、`sys_role`、`sys_permission`、`sys_dict`、`sys_config`、`sys_audit_log`），不从零发明组织与权限范式。
   - **刻意剥离重型外部依赖**：V1 不引入 Redis、Celery、Elasticsearch、Qdrant 或独立 Airflow/dbt 运维台；JWT 无状态鉴权配合 PG 存储吊销列表与异步任务表即可稳跑单机 8–16G 内存服务器。
3. **双源大模型配置、凭据加密、一键备份与确定性测试策略**：
   - **大模型配置**：统一通过 OpenAI 兼容协议接入（支持工厂内网 Ollama/vLLM 或经审批云端 API），默认从 `.env` 读取并允许管理员在「系统设置」后台加密覆盖及连通性测试。
   - **安全与运维边界**：源库只读密码与大模型 Key 经 Fernet 对称加密入库（主密钥走 `.env`），日志/界面/报错零明文输出；关闭公开自助注册，首次启动经 `.env` 引导首位 FDE 超管账号；随 Docker Compose 附带 `backup.sh / restore.sh` 一键打包恢复 PG、DuckDB 文件与 MinIO 卷。
   - **测试策略**：CI 与自动化契约测试强制使用内置标准化脱敏 OTC 夹具 + 确定性模拟模型响应（零外部 API 费用、100% 稳定复现）；真实中文扫描件 OCR 与真实大模型推理走独立有界 POC 验证。

## Considered Options

- **备选 A：直接整套 fork 二开 `RuoYi-FastAPI` 或 `fastapi-best-architecture`** — 否决。两者均强绑定 Redis（后者还强绑 Celery 与 Vue3/Vben），不仅增加单厂部署容器与运维故障点，且前端壳与刚拍板的「精密工业白」React 工作台体系割裂，仍需大幅改造以适配 `workspace_id` 与单文件显式 ACL。
- **备选 B：继续维持 2 容器（不装 MinIO，文件全落宿主机本地目录）** — 否决。老板明确要求引入 MinIO 容器，避免后期扫描件与大文件增长后产生存储迁移技术债。
- **备选 C：采用 Java / 芋道原生微服务体系** — 否决。当前无信创或必须 Java 约束，而本项目重度依赖 Python 生态（DuckDB、SQLGlot、Docling/RapidOCR、Official Python MCP SDK 与大模型生态），Python 单体主栈交付效率与内网内存占用显著更优。

## Consequences

- 所有业务模块按 `Spec-01`、`Spec-02`、`Spec-03` 在 `app` 进程内保持清晰领域边界与单一接口抽象（如 `StorageProvider`、`ModelGateway`、`OcrProvider`），后续大客户规模扩张时可平滑拆分独立 Worker，无需重写业务逻辑。
- MinIO、PostgreSQL 默认仅绑定 Docker 内部网络，仅 `app` 对宿主机/反代暴露 HTTP(S) 端口。
