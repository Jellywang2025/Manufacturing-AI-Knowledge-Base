# Spec-04a：后端安全闭环、PG 独立 raw schema、统一 Worker 与架构消环

- 名称：`backend-hardening-pg-raw-and-worker`
- 版本：`0.0.4a`
- 状态 `archived`
- 确认记录：2026-12-15 老板确认 7 张专题桌 33 项决议与 [PRD-v2](../../docs/PRD-v2.md)；2026-12-18 老板拍板架构排雷与提速方案——拆小原 `Spec-04` 为 `04a/04b`、采用 **方案 A（PostgreSQL 独立 `ws_raw_<ws_id>` schema 替代跨容器 DuckDB）**、提前清理循环依赖与僵尸表、引入 CI `fast/slow` 分层提速，并于 2026-12-19 批准冻结移入 `spec/implement/` 启动交付。

## 目标和范围

在不删减任何既定功能的前提下，优先完成全部高风险底座止血与架构消债，为紧接着的 `Spec-04b`（多源接入/AI 升级/导出/沙箱）与 `Spec-05`（前端 `Ant Design 5 + ProLayout` 三中心壳层）打好零锁死、零循环依赖、快速反馈的后端地基。

- **本轮覆盖（版本 `0.0.4a` · 3 个内聚切片）**：
  1. **账号与组织全生命周期、安全闭环与合规级 Diff 审计（`ENHANCE FR-01`、`D6.5`、`EX-B4`）**：
     - `sys_user` 补 `is_active` / `disabled_at`；补全用户与部门完整编辑、停用/启用（离职停用 1 秒内吊销全部 Web 会话与企业 MCP Token）、调部门换角色、角色删除、管理员重置密码；
     - 新增真实服务端 `POST /auth/logout`（递增 `auth_version` 立即吊销当前 JWT）；登录接口增加 IP + 账号双维度滑动窗口限流与渐进锁定；全局注入安全响应头中间件（CORS / CSP / `X-Frame-Options` / `X-Content-Type-Options` / HSTS 可配）；
     - 升级 `sys_audit_log` 为合规台账（`ip`、`request_id`、操作人姓名、全动作中文映射、变更前后关键字段 diff、按时间/人/动作筛选分页 ≤ 1.0 秒与 CSV 导出）；系统设置支持保存前连通测试与按工作空间独立配置对话/视觉/Embedding 模型。
  2. **原始层直迁 PostgreSQL 独立 schema（替代跨容器 DuckDB）+ 提前架构消环与删僵尸表（`D2.4`、方案 A 架构排雷）**：
     - 取消跨容器共享 `.duckdb` 文件，将原 `raw_*` 落仓与分析查询底座整体迁移至已有 PostgreSQL 16 的按工作空间隔离独立 schema（`ws_raw_<workspace_id>`），通过原生 MVCC 彻底实现 `app` 读 / `worker` 写 / `MCP` 查 100% 无锁并发；
     - 升级 `sql_guard` 对接 PostgreSQL 只读投影与参数绑定（`ANY(%s)` / `unnest`），消除大集合字面量风险；
     - **提前清零架构债**：彻底删除零引用僵尸表 `sys_dict_type` / `sys_dict_data`；彻底消除 `system ↔ mcp_server`（`sys_audit_log` 去除对 `mcp_fde_token` 反向外键并改审计动作注册表注入）、`knowledge ↔ fde_checklist` 两处循环依赖，并消除 `mcp_server/draft_service.py` 跨层直调 HTTP 路由函数与 `knowledge/contract_router.py` 业务逻辑泄漏。
  3. **4 容器独立 `worker`、统一 PG `SKIP LOCKED` 队列（含定时调度）、跨平台在线热备与 CI `fast/slow` 提速（`D3.5`、`D6.2`、`D6.3`、`ENHANCE FR-08` 底座）**：
     - `deploy/docker-compose.yml` 升级为 4 容器（`app` + 独立 `worker` + `postgres` + `minio`），全容器配置 `mem_limit` / `cpus`（全功能推荐 16G 内存、8G 走外置 Embedding 轻量档）与健康检查；
     - 建立单一 **PostgreSQL `SELECT ... FOR UPDATE SKIP LOCKED`** 任务与定时调度引擎（替代进程内单锁循环与 `APScheduler`，支持定时同步热更新、多副本互斥、按工作空间并发限流、`max_retries=3` + `DEAD_LETTER` 死信保护防毒丸 OOM 死循环、持久化截断 `stderr` 错误日志与信号感知优雅停机）；
     - 清理 `ocr_process.py` 对 Unix `resource` 的无条件依赖（Windows 自动降级）与 `x86_64-linux-gnu` 硬编码；依托 PG 原生 MVCC 升级为 `pg_dump` 7×24 在线热备（含定时调度、校验和失败告警与 Windows PowerShell 兼容脚本）；
     - 后端测试引入 `pytest-xdist (-n auto)` 并将 `.github/workflows/ci.yml` 拆为 **`fast`（核心单元+API，≤ 3 分钟，每次 push 必跑）** 与 **`slow`（重型 PDF/OCR/E2E/Eval，合入前跑 1 次）**。
- **延后处理**：
  - 多源 ERP + 飞书多维表接入、纯 Python Office、中文水印、`FastEmbed` 混合检索问答、多格式导出、一键沙箱引擎与 8 类历史 API → 见 [Spec-04b](../implement/04b-connectors-ai-upgrade-exports-and-sandbox.md)（`0.0.4b`）；
  - 前端 `Ant Design 5 + ProLayout` 三中心壳层与体验闭环 → 见 [Spec-05](../planned/05-frontend-antd-history-panorama-and-demo-sandbox.md)（`0.0.5`）。

引用术语与决策：[GLOSSARY.md](../../GLOSSARY.md)、[PRD-v2](../../docs/PRD-v2.md)、[65 项追踪总账](../../docs/review/02-v2-traceability-ledger.md)、[ADR-0006](../../docs/adr/0006-ontology-core-harness-and-event-driven-hitl.md)、[ADR-0007](../../docs/adr/0007-four-container-worker-tech-lock-and-eval-governance.md)、[Tech Lock](../../docs/tech-lock.md)。

## 业务行为和验收

| 验收编号 | 关键用例与前置状态 | 公开入口与输入 | 可观察的预期结果 | 验证方式 |
| :--- | :--- | :--- | :--- | :--- |
| AC-01 | 账号停用、真登出、登录防爆破与合规级 Diff 审计（**高危权限红线，保留独立 `ultra` 红灯**）：存在正常员工账号及其已签发企业 MCP Token | 管理员编辑/停用该账号；用旧 JWT 与旧 MCP Token 探测接口；正常用户调 `POST /auth/logout` 后再用旧 JWT；连续错密登录；按时间/人/动作分页查审计并导出 CSV | 停用与登出均 1 秒内吊销全部会话与 MCP Token（返回 `401/403`）；连续错密触发滑动限流/锁定（`429`）；全局返回安全响应头；审计含 IP、`request_id`、姓名、全中文动作与变更前后 diff，10 万行筛选分页 ≤ 1.0s | 独立红灯契约测试 + 性能基准测试 |
| AC-02 | PG 独立 `ws_raw_<ws_id>` schema 无锁并发、参数化 `sql_guard` 与架构消环：同工作空间并发写入 `raw_*` 与只读经营查数 + 静态依赖图检查 | `worker` 写入 10 万行原始表同时 `app` 与 MCP 并发查询经营总览与单据明细；运行模块循环依赖检查、跨层路由调用检查与数据库迁移检查 | 全程零锁冲突（无 `IO Error`/409 阻塞），10 万行落仓 ≤ 30s 且并发查询响应 ≤ 3.0s；`sql_guard` 全走参数绑定；`sys_dict_type/data` 清理干净；全仓循环依赖 = 0；`draft_service` 零跨层调 HTTP 路由函数 | 并发集成测试 + 依赖图静态检查 + 迁移回归 |
| AC-03 | 4 容器独立 `worker`、统一 PG `SKIP LOCKED` 队列防毒丸 OOM、跨平台在线热备与 CI 分层：模拟畸形 OCR 崩溃 3 次、两空间并发提交、定时同步计划修改与热备演练 | 启动 4 容器拓扑；提交畸形件 + 正常件；修改定时同步计划；执行在线热备与 PowerShell 兼容校验；校验 `pytest -m "not slow" -n auto` 快检耗时 | 畸形件重试 3 次转 `DEAD_LETTER` 并留截断 `stderr`，不阻塞他空间正常件；定时计划无需重启 `worker` 即热生效且多副本零重复触发；Windows 原生导入 OCR 不报 `ModuleNotFoundError`、无 `x86_64` 硬编码；`pg_dump` 在线热备校验通过；后端快检 ≤ 3 分钟 | 容器配置检查 + 故障注入测试 + CI 分层验证 |

## 页面与交互原型要点（本版后端支撑项）

本版为纯后端底座与架构消债版本，所有新增账号运维、审计筛选导出与系统设置接口契约直接与 `Spec-05` 前端页面字段 1:1 对齐。

## 约束与兼容

- **强制复用校验（Tech Lock）**：严格执行 [Tech Lock](../../docs/tech-lock.md)——原始落仓迁入 PostgreSQL 16 独立 schema（禁用跨容器 DuckDB 文件锁）；单一 PG `SKIP LOCKED` 队列同时承接长任务与定时调度（禁止引入 `APScheduler` / Redis / Celery）。
- **务实安全边界**：守住请求入口鉴权 + 查询强制 `PermissionContext` + 高敏提交前新鲜度重检三道铁闸，禁止为毫秒级流式中途撤权魔改 SDK 内部类或跨外部 HTTP 持 DB 锁。
- **全局 DoD 自检**：用户/部门/角色补齐完整 CRUD/停用/筛选分页/权限回收；全仓循环依赖 = 0；存量 V1 契约测试在 PG raw schema 迁移后 100% 通过。
- **设计期有界 POC（已在独立环境通过）**：验证 ① `ws_raw_<ws_id>` 动态 schema 建表、10 万行批量 `COPY` 落仓耗时（≤ 30s）与 `sql_guard` 参数化 PostgreSQL 查询兼容；② 4 容器 `mem_limit` 配置在 16G 宿主机下的稳态运行验证。
- **已被否决的备选方案及原因**：否决继续在 `app` 与 `worker` 间共享 DuckDB 文件加文件锁（物理不支持跨进程一写多读）；否决引入 `APScheduler` 与双套队列制造重复运维；否决把循环依赖清理拖到 `Spec-06`。

## 切片与证据

[冻结规格](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/blob/dd0d7f0f82f055f6f41a7b5a67e783a278eade41/spec/implement/04a-backend-hardening-pg-raw-and-worker.md) · [里程碑 0.0.4a](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/milestone/4) · [集成 PR #30](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/pull/30) · [线上 CI](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/actions/runs/50459063253) · [追踪总账](../../docs/review/02-v2-traceability-ledger.md)

独立终审在 [`8b9d9a0`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/8b9d9a0c3e282117cb7ba25bf5d06f4db0032a75) 通过 AC-01 至 AC-03。最终候选为 [`4d290f38cc`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/4d290f38cc836358d8e062336cd42f691db13ab8)，与合入 `main` 的 [`8ef0f3d33369ec066f75afbe5ad26734fab53ff5`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/8ef0f3d33369ec066f75afbe5ad26734fab53ff5) 文件树一致。同一终审核对了后续增量，确认 PASS 延续至该候选。Windows 首跑在 726 个通过标记后超时，原命令独占复跑 726 项全部通过，含启动和退出用时 174.88 秒。Ubuntu 推送与 PR 快检分别用时 103.08、105.14 秒。PR 常规 PG 慢检 269 项通过，独占 Chrome、临时 HTTP 联测和正式 Chrome 3 项按环境跳过，沿用本地独立验证记录。SQLite 旅程 47 项、PG 系统并发 16 项全部通过，另用 PG 复跑冻结契约 21/21。Ubuntu 四容器冷构建、在线备份和恢复通过。

设计验证在治理基线 `eaf66a9` 独立进行。PG16 内存盘 10 万行 COPY 含提交为 0.6156 秒，四容器稳态复跑 210 秒。以下业务实测来自独立终审，使用隔离合成数据，模型响应由本地确定性服务提供。

| 切片 | 终审实测 |
| --- | --- |
| [#27](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/issues/27) AC-01 | [独立安全契约](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/811171411655826ad99ca653f2d119fbf7e01bad) 在 SQLite、PG16 各从 20 失败、1 通过转为 21/21。10 万行审计三次分页最慢 0.125 秒。旧凭据撤销、提交前复核、Diff 与导出通过。 |
| [#28](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/issues/28) AC-02 | PG 持久卷与 MinIO 上，Worker 写入 10 万行用时 9.047 秒，写入期间 Web 与企业 MCP 读取分别为 0.125、0.578 秒，另外 99,999 行不可见。V1 迁移重跑、模块依赖和路由边界检查通过。 |
| [#29](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/issues/29) AC-03 | 真实 Worker 强制中断后 14.344 秒重领。故障件三次后进入死信并保留脱敏诊断。双空间四份离线 OCR 全部就绪。在线备份 10.812 秒，与 114 次写入重叠，独立恢复核对快照中的 88 行及两个十万行批次。 |

首轮终审提交 `8b9d9a0` 的后端 1,058 个唯一节点通过。Windows 快检首轮超时，父树与终审树独占复跑 726 项分别用时 175.87、177.53 秒。常规慢检 268 项通过，1 个条件跳过节点由正式 Chrome 补验正常和零分母两种情况，另有 SQLite 慢检 47 项、PG 系统慢检 16 项。前端常规 87 项通过，7 项条件跳过，另跑实际 HTTP 工作台和 Chrome。订单到回款旅程在 760、960、1440 像素宽度完成 33 个检查点。

## 线上首败与修复

- Ubuntu 单机四路快检两次触及 180 秒上限。CI 改用三台运行器并行，按实际执行的节点编号核对覆盖，仍要求第一片启动至最后一片正常结束的总跨度不超过 180 秒。
- 企业 MCP 发证时 SQLite 报写锁冲突。两次真实 Web 发证前移到第二个应用启动前，保留全部工具调用与权限断言。原线上持锁方未确定。
- 旧转存回执用例在 FDE 建立 SSE 会话、写入审计时遇到 SQLite 写锁。双连接实验复现了同类冲突，线上持锁方未确定。用例改由获授权员工等到文档识别就绪，再核对旧回执、复用同一文档和禁止下载。保留原审计和权限断言。
- PostgreSQL 并发领取在另一副本先行提交时可能返回空结果。现在先释放失效槽位，再按原顺序选其他工作空间，每次调用最多扫描三次。新增活动租约、空槽位和任务行被锁三项真实 PG 回归，后端清单增至 1,061 项，分层为 726、272、47、16。
- Docker Hub 拒绝拉取原 MinIO 镜像。四容器验收改用同版本官方 [MinIO](https://github.com/minio/minio/releases/tag/RELEASE.2025-09-07T16-13-09Z) 和 [mc](https://github.com/minio/mc/releases/tag/RELEASE.2025-08-13T08-35-41Z) 发行文件，核对固定摘要后本地封装。离线部署可按[镜像准备说明](../../deploy/README-ocr.md)使用自建标签。amd64 已实际运行，arm64 仅完成镜像构建。
- 线上应用镜像构建曾因 `pg_dump` 依赖 `GLIBC_2.38` 失败。改用与应用同为 Debian Bookworm 的 PostgreSQL 16 客户端，数据库服务仍用 pgvector。两条客户端版本检查及新应用四容器的实际备份恢复均通过。

轻量配置已在 16 GB 宿主上验证。物理 8 GB 主机、ARM64 运行环境和真实企业模型推理未测试。现有前端登出交互及审计页面由 Spec-05 承接。
