# 技术架构与部署规范（V1）

> 关联决策：[ADR-0001](adr/0001-fde-common-core-with-template-and-customization.md)、[ADR-0002](adr/0002-local-warehouse-ingestion-and-outbound-mcp.md)、[ADR-0003](adr/0003-fde-process-archive-isolation-and-document-acl.md)、[ADR-0004](adr/0004-three-container-stack-and-yudao-inspired-rbac.md)、[ADR-0005](adr/0005-unified-three-dimensional-permission-and-tiered-ocr.md)、[视觉与交互设计规范](visual-design-spec.md)。
>
> 确认状态：已由老板于 2026-12-02 确认 3 容器轻量化架构、借力方案、双源模型网关、4 项非功能边界、三维统一权限治理与 4 步分层 OCR 方案。

---

## 1. 总体分层架构

系统遵循「一套内核两种跑法、3 容器一键启停、进程内清晰领域解耦」原则，划分为四层与五条纵贯护栏：

```mermaid
flowchart TB
  subgraph L1["L1 · 统一中文交互与外部 Agent 消费层"]
    Web["统一中文 Web 工作台<br/>React + TypeScript + Vite + Tailwind + shadcn/ui<br/>React Flow / ECharts"]
    MCP["标准 MCP 对外服务出口<br/>Official Python MCP SDK<br/>HTTP/SSE（内网） / stdio（本地）"]
  end

  subgraph L2["L2 · 应用入口与成熟系统基础设施层（FastAPI）"]
    Auth["类芋道 RBAC 底座<br/>用户 / 部门树 ancestors / 角色 / 权限点 / 字典 / 审计"]
    Policy["统一三维鉴权引擎 PermissionContext<br/>workspace_id + FDE 硬隔离 + 5 档 DataScope + 文档 4 态 ACL"]
    LLM["系统设置与双源模型网关<br/>.env 默认注入 + 后台 Fernet 加密覆盖<br/>OpenAI 兼容（本地 Ollama/vLLM 或受批云端）"]
  end

  subgraph L3["L3 · 制造业知识中心核心领域层（按 V1 三份 Spec 演进）"]
    S1["Spec-01 前道治理与落仓域<br/>FDE 里程碑核对表 / 最小取数清单<br/>DB 只读与 Excel 落仓 / 六维体检 / 白话核对单 / Data Gap"]
    S2["Spec-02 本体映射与文档 OCR 域<br/>OTC 对象-表映射 YAML / 口径裁决卡<br/>4 步分层 OCR（Docling+RapidOCR / 视觉升舱）<br/>公司-部门-个人 ACL / 合同挂接与原件锚点"]
    S3["Spec-03 经营分析与红绿灯域<br/>OTC 指标字典 / SQLGlot 只读与 DataScope 护栏<br/>场景分析指导书（问数→问因→问策）<br/>MCP 发布就绪红绿灯门禁"]
  end

  subgraph L4["L4 · 3 容器持久化与计算底座（Docker Compose）"]
    C1["容器 1：app<br/>FastAPI + 前端静态页 + MCP + 嵌入式 DuckDB（一厂一库） + 限流 OCR 队列"]
    C2["容器 2：postgres<br/>PostgreSQL 16 + pgvector<br/>元数据 + RBAC + ACL + 审计 + 向量/全文同库事务检索"]
    C3["容器 3：minio<br/>S3 对象存储<br/>fde-archive/ | enterprise-docs/ | raw-uploads/"]
  end

  Web -->|"HTTPS / JWT"| Auth
  MCP -->|"Scoped MCP Token"| Policy
  Auth --> Policy
  Policy --> S1 & S2 & S3
  LLM --> S2 & S3
  S1 & S2 & S3 --> C1 & C2 & C3
```

---

## 2. 技术栈明细与借力边界

| 层级 | 锁定选型 | 选型依据与借力来源 |
| :--- | :--- | :--- |
| **前端工作台** | React 19 + TypeScript + Vite + Tailwind CSS + shadcn/ui + React Flow + ECharts | 对齐官方 `full-stack-fastapi-template` 与「精密工业白 v3」响应式规范；零外部重型管理台束缚 |
| **后端应用框架** | Python 3.12 + FastAPI + SQLAlchemy 2.0 + Alembic + Pydantic v2 | 与 DuckDB、SQLGlot、Docling/RapidOCR、Official Python MCP SDK 原生同语言，免除跨语言 RPC |
| **组织与 RBAC 底座** | 复刻芋道 / `RuoYi-FastAPI` 经典 7 张系统表与 5 档 `DataScope` 规则 | 站在成熟权限范式肩膀上，但剥离 Redis/Celery 重依赖，保持 3 容器极简部署 |
| **元数据与检索库** | PostgreSQL 16 + `pgvector` | 元数据、部门树、单文件 ACL 与文档切片向量同库，一次 SQL 事务实现零越权预过滤 |
| **落仓与经营计算引擎** | 嵌入式 DuckDB（按 `data/duckdb/{workspace_id}.duckdb` 分文件）+ SQLGlot | 单厂百万级以下明细毫秒级 OLAP，物理文件一厂一库隔离，SQLGlot 强制只读与 DataScope 注入 |
| **对象存储** | MinIO（S3 兼容） | 承载海量合同扫描件、Excel 原始包与 FDE 过程附件，前缀物理隔离且禁止匿名直链 |
| **文档与扫描件 OCR** | `OcrProvider` 抽象：默认 `Docling` + `RapidOCR`（PaddleOCR ONNX CPU 离线）+ 可选多模态视觉模型升舱 | 满足制造企业离线内网开箱即用，兼顾红章压字/手写批注高精度复核与 `page_no + bbox` 原文高亮 |
| **对外 Agent 出口** | Official Python MCP SDK（FastMCP / HTTP-SSE & stdio）+ `Scoped MCP Token` | 严格绑定工作空间与企业角色/员工身份，与 Web 共享唯一 `PermissionContext` |
| **质量与测试工具链** | 后端 `uv` + `ruff` + `pyright` + `pytest`；前端 `pnpm` + `eslint` + `tsc --noEmit` + `vitest` | CI 默认跑确定性脱敏 OTC 夹具 + 模拟模型响应，零外部 API 费用、100% 稳定复现 |

---

## 3. 双形态部署与网络拓扑

同一套 3 容器镜像（`app` / `postgres` / `minio`），仅通过 `.env` 运行模式与反代配置切换两种形态：

在标准部署的 `deploy/.env` 中，默认对话模型填入 `DEFAULT_LLM_MODEL`。供应方另配检索向量模型时，把其模型名填入 `DEFAULT_EMBEDDING_MODEL`。两类请求使用同一个已生效的 OpenAI 兼容服务地址。向量模型留空时，当前对话模型还需支持向量接口。

### 3.1 形态 A：单厂内网私有化部署（正式交付主力）
- **硬件门槛**：单台 8–16G 内存、4–8 核 CPU Linux/Windows 服务器即可稳跑（有无 GPU 均可）。
- **网络与端口安全**：
  - 仅 `app` 容器对厂内局域网暴露 `80/443`（经内置或前置 Nginx/Caddy TLS）；`postgres`（5432）与 `minio`（9000/9001）**默认仅绑定 Docker 内部桥接网络，严禁暴露宿主机公网端口**。
  - 源业务库（ERP/管家婆/MES/WMS/CRM）仅向 `app` 开放**只读数据库账号**，绝不开放写权限。
  - **纯离线闭环支持**：OCR 模型权重随部署包挂载至本地卷；大模型可直连厂内 GPU 主机 Ollama/vLLM；若企业合规允许，可仅开放 `app` 单向 HTTPS 出站访问指定云端大模型 API。

### 3.2 形态 B：FDE 多客户沙箱与诊断平台（售前演示 + 快速诊断）
- **多工作空间强隔离**：每个客户拥有独立 `workspace_id`、独立 `data/duckdb/{workspace_id}.duckdb`、独立 MinIO 前缀与独立 PG 行级过滤；FDE 超管一处登录自由切换客户，试点客户受限账号严格锁定于自身 `workspace_id` 且零感知 FDE 菜单。
- **平滑迁入客户内网**：在沙箱跑通单厂的 OTC YAML 映射、口径裁决卡与里程碑模板后，可导出脱敏配置包直接导入客户内网形态 A 实例，消除重复实施。

---

## 4. 核心数据模型与安全硬隔离设计

### 4.1 基础设施与统一权限表（PostgreSQL）
沿用芋道/RuoYi 成熟范式并增加 `workspace_id` 多工作空间维度：
- `sys_workspace`：企业工作空间（编码、名称、部署模式、状态、默认模板版本）。
- `sys_dept`：企业组织部门树（含 `parent_id`、`ancestors` 祖级逗号路径，支持一句话展开任意节点下级部门）。
- `sys_user`：用户（含 `is_fde_admin` 平台级 FDE 超管标记、所属 `workspace_id`、`dept_id`、密码哈希、首次登录强制改密标记）。
- `sys_role`：角色（含 `data_scope`：`ALL` / `CUSTOM_DEPT` / `DEPT_AND_CHILD` / `DEPT_ONLY` / `SELF_ONLY` 与关联自定义部门集合 `sys_role_dept`）。
- `sys_permission` & `sys_role_permission`：菜单与按钮/接口操作权限点（含敏感指标域权限点）。
- `sys_dict_type` & `sys_dict_data`：业务字典（里程碑阶段、Data Gap 类型、口径状态、文档有效状态等）。
- `sys_config`：系统参数与加密配置（大模型接入端点、加密 API Key、离线出站策略、OCR 默认置信度阈值）。
- `sys_mcp_token`：Scoped MCP Token（哈希存储、绑定 `workspace_id`、`bound_user_id` 或 `bound_role_id`、允许工具白名单、过期时间、吊销状态）。
- `sys_audit_log`：登录、权限变更、文档查阅/下载、经营查数与 MCP 调用全链路审计日志（严禁记录任何明文凭据）。

### 4.2 三条服务端强制隔离红线（中间件与仓储层双保险）
1. **`workspace_id` 强制隔离**：所有业务查询仓储必须显式携带来自已鉴权 `PermissionContext` 的 `workspace_id`，禁止客户端参数越权覆盖。
2. **FDE 过程档案硬隔离**：`fde_checklist_*`、`fde_archive_*` 表及 MinIO `fde-archive/{ws_id}/` 前缀仅对 `is_fde_admin=true` 放行；企业文档检索与 MCP 工具在代码入口硬性排除 FDE 表与前缀，仅允许 FDE 主动触发「转存至企业文档空间」并重新显式设置阅读范围。
3. **文档双层 ACL + 未知排除 + 防下载**：
   - `kb_space`（知识空间权限）+ `kb_document`（版本号、有效状态 `ACTIVE/DRAFT/DEPRECATED/UNKNOWN`、OCR 置信度与核对状态、`allow_download` 防下载标记）+ `kb_document_acl`（`scope_type`: `UNSET` / `COMPANY` / `DEPT` / `USER` / `COMBINED`，支持 `include_children` 与显式 `DENY`）。
   - 未设范围（`UNSET`）、版本/有效状态不明、或处于「低置信度待核对」的文档切片，一律排除出正式问答与 MCP 取材，仅保留具备阅读权限用户的原件独立查阅（防下载文件仅输出带用户水印的受控预览流）。

---

## 5. 目录规划（Monorepo 一体化）

```text
├── backend/                     # FastAPI + SQLAlchemy + Alembic + DuckDB + MCP + OCR
│   ├── app/
│   │   ├── core/                # config(.env), crypto(Fernet), security(JWT/ScopedToken), policy(PermissionContext)
│   │   ├── infra/               # db(PG), duckdb_manager, minio_client, model_gateway, ocr_provider
│   │   ├── modules/
│   │   │   ├── system/          # 借力芋道/RuoYi 7 张基础表、工作空间与系统设置
│   │   │   ├── fde_checklist/   # Spec-01: 里程碑模板、核对项 CRUD、过程备注与附件隔离
│   │   │   ├── ingestion/       # Spec-01: CDE 最小清单、DB/Excel 落仓、六维体检、白话核对单、Data Gap
│   │   │   ├── ontology/        # Spec-02: OTC 对象-表可视化映射 YAML、口径裁决卡
│   │   │   ├── knowledge/       # Spec-02: 知识空间、4 态单文件 ACL、分层 OCR 与左图右文快校、对象挂接
│   │   │   └── analytics_mcp/   # Spec-03: 指标字典、SQLGlot DataScope 护栏、场景指导书、红绿灯与 MCP Server
│   │   └── main.py
│   ├── alembic/
│   └── tests/                   # 脱敏 OTC 夹具 + 确定性契约测试
├── frontend/                    # React + TypeScript + Vite + Tailwind + shadcn/ui（精密工业白 v3）
│   └── src/
├── deploy/
│   ├── docker-compose.yml       # 3 容器编排（app / postgres / minio）
│   ├── .env.example             # 环境变量模板（含超管引导、Fernet 密钥、默认模型配置）
│   └── scripts/                 # backup.sh / restore.sh 一键全量备份与恢复脚本
├── docs/                        # 产品蓝图、视觉规范、技术架构与 ADR
└── spec/                        # governance / planned / implement / archived
```

---

## 6. 安全、初始化与一键运维约束

1. **首次部署引导**：默认关闭公开自助注册；首次启动读取 `.env` 中的 `BOOTSTRAP_FDE_ADMIN_*` 创建首位 FDE 超管，登录后强制提示修改初始密码。
2. **敏感凭据保护**：企业源库只读密码与后台配置的大模型 Key 统一使用 `APP_SECRET_ENCRYPTION_KEY`（Fernet）加密后存入 `sys_config` / `ingestion_datasource`，API 返回仅展示脱敏末 4 位。
3. **一键备份与恢复**：`deploy/scripts/backup.sh` 一次生成含时间戳的原子备份包（`pg_dump` 自定义归档 + `data/duckdb/*.duckdb` 快照 + MinIO bucket 镜像），并附带 `restore.sh` 与校验和检查，防止工厂现场误操作丢数。
4. **OCR 离线交付与有界 POC 门禁**：`Spec-02` 动手写 OCR 业务代码前，须在独立 worktree 执行一次有界 OCR POC，实测 `Docling + RapidOCR (CPU)` 与多模态视觉模型在制造业中文盖章扫描合同与跨页明细表上的准确率、单页耗时与内存峰值，以此冻结默认并发数与离线模型打包方案。
