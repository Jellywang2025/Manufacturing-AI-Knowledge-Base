# V2 全量决议 × PRD-v2 × Spec 落地追踪勾销总账

> **账本用途**：根治跨多轮开发“口头承诺多、写代码时漏项”的顽疾。本表将 **7 张专题桌全部 33 项决议（`D1.1 ~ D7.4`）**、**2 场专家会诊全部 8 项细节（`EX-A1 ~ EX-B4`）**、**2026-12-18 原型演练评审 6 项定调（`PR-01 ~ PR-06`）** 与 **[PRD-v2](../PRD-v2.md) 全部 18 项需求（`ENHANCE FR-01~12` + `NEW FR-13~18`）** 100% 绑定至[规格索引](../../spec/README.md)中的六期小步快跑版本（`04a / 04b / 05 / 06a / 06b / 07`）的具体 **Spec 与 AC 编号**，做到 **65 / 65 精准绑定、0 项悬空**。
> **强制勾销纪律**：每期 Spec 合入 `main` 前，`ultra` 跨模块终审与父会话必须逐条核对本表并回填「状态 (`✅ 已勾销`) + 合入 SHA + 老板亲验结论」，未勾销不准归档。

## 0.0.4b 验收记录

[Spec-04b](../../spec/archived/04b-connectors-ai-upgrade-exports-and-sandbox.md) 的 AC-01 至 AC-05 经独立跨模块终审和增量复核通过。[集成 PR #37](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/pull/37) 合入 `main` 的提交为 [`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696)。[PR #38](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/pull/38) 在 [`d4fe96eae8`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/d4fe96eae891dece481b0e6eb1ccf9cfbc005a3b) 中补齐 SQLite 权限草案测试准备，未改动产品。65 项中，D3.2、D3.3、D3.4、D4.3、D4.4 整项勾销，另 18 项只勾销本期范围，其余 42 项不变。

本版由老板授予全流程临时授权，按终审与线上 CI 结果验收。未收到单独的老板亲验结论。

---

## 0.0.4a 验收记录

[Spec-04a](../../spec/archived/04a-backend-hardening-pg-raw-and-worker.md) 的 AC-01 至 AC-03 已通过独立跨模块终审。[集成 PR #30](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/pull/30) 合入 `main` 的提交为 [`8ef0f3d333`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/8ef0f3d33369ec066f75afbe5ad26734fab53ff5)。本次核对 11 项，D2.4、D3.5、D6.3 整项勾销，其余 8 项只勾销本期范围。65 项绑定总数不变。

本版由老板授予全流程临时授权，按终审与线上 CI 结果验收。未收到单独的老板亲验结论。

---

## 一、7 张专题桌 33 项核心决议全量追踪（33 / 33 已绑定至精确 Spec + AC）

| 编号 | 所属桌 | 老板锁定决议摘要 | 精确绑定 Spec 与 AC | 当前状态 | 归档 SHA / 验收证据 |
| :---: | :---: | :--- | :--- | :---: | :--- |
| `D1.1` | 桌 1 | 商业重心：双轨先止血再聚焦（补齐交付侧与留存侧 P0 痛点） | [Spec-04a](../../spec/archived/04a-backend-hardening-pg-raw-and-worker.md) AC-01~03 + [Spec-04b](../../spec/archived/04b-connectors-ai-upgrade-exports-and-sandbox.md) AC-01~05 + [Spec-05](../../spec/implement/05-frontend-antd-history-panorama-and-demo-sandbox.md) AC-01~05 | 04a、04b 已勾销，余项待验 | [`8ef0f3d333`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/8ef0f3d33369ec066f75afbe5ad26734fab53ff5) · 后端安全、PG 原始层、Worker 与运维基础通过。[`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · 五张工单完成接入、文档、问答、导出和演示空间交付。余项由 05 验收 |
| `D1.2` | 桌 1 | 首个 HITL 提案卡双实例并列验证（大额逾期回款 + 订单交期承诺失效） | [Spec-06b](../../spec/planned/06b-rules-harness-hitl-and-im-sso.md) AC-02 | 📝 Spec 已写 | 待提交与执行勾销 |
| `D1.3` | 桌 1 | 站内「待我拍板收件箱」+ 统一消息出口（适配企业微信 + 飞书 + 钉钉卡片） | [Spec-06b](../../spec/planned/06b-rules-harness-hitl-and-im-sso.md) AC-02, AC-03 | 📝 Spec 已写 | 待提交与执行勾销 |
| `D1.4` | 桌 1 | 死守绝不自动直改财务正式账底线，动作落叠加层与受控草稿/协作流（已与 `ADR-0006` 同步对齐） | [Spec-06b](../../spec/planned/06b-rules-harness-hitl-and-im-sso.md) AC-02 + [Spec-07](../../spec/planned/07-external-actions-free-exploration-and-margin-pack.md) AC-01 | 📝 Spec 已写 | 待提交与执行勾销 |
| `D1.5` | 桌 1 | 底座解耦配 1 轻量副场景（订单毛利）防硬编码，真厂先跑透 OTC | [Spec-07](../../spec/planned/07-external-actions-free-exploration-and-margin-pack.md) AC-04 | 📝 Spec 已写 | 待提交与执行勾销 |
| `D2.1` | 桌 2 | `ontology_core` 剥离为仓库内强边界独立子包（对接 PG raw schema、零反向依赖） | [Spec-06a](../../spec/planned/06a-ontology-core-multi-metric-and-commitments.md) AC-01, AC-02 | 📝 Spec 已写 | 待提交与执行勾销 |
| `D2.2` | 桌 2 | 现有 4 类人工闸门 + 新业务提案卡统一收口独立 Harness 控制层 | [Spec-06b](../../spec/planned/06b-rules-harness-hitl-and-im-sso.md) AC-02 | 📝 Spec 已写 | 待提交与执行勾销 |
| `D2.3` | 桌 2 | 统一 `EventBusPort` + Outbox 防丢，单厂复用统一 PG `SKIP LOCKED` 队列，预留 0 改码切 MQ | [Spec-06b](../../spec/planned/06b-rules-harness-hitl-and-im-sso.md) AC-02 | 📝 Spec 已写 | 待提交与执行勾销 |
| `D2.4` | 桌 2 | 彻底清理僵尸字典表 `sys_dict_type/data`（并提前消 2 处循环依赖与跨层调路由） | [Spec-04a](../../spec/archived/04a-backend-hardening-pg-raw-and-worker.md) AC-02 | ✅ 已勾销 | [`8ef0f3d333`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/8ef0f3d33369ec066f75afbe5ad26734fab53ff5) · 清理字典表，消除两处循环依赖，草案改用共享业务服务。依赖和路由检查通过 |
| `D2.5` | 桌 2 | 补「交付承诺」一等对象 + 拆清签约/付款（第三方代付）/联系人；订单行预留 | [Spec-06a](../../spec/planned/06a-ontology-core-multi-metric-and-commitments.md) AC-03 | 📝 Spec 已写 | 待提交与执行勾销 |
| `D3.1` | 桌 3 | 前端锁定 `Ant Design 5 + ProComponents` + `TanStack Query` + `React.lazy` | [Spec-05](../../spec/implement/05-frontend-antd-history-panorama-and-demo-sandbox.md) AC-01 | 📝 Spec 已写 | 一步到位三中心骨架 |
| `D3.2` | 桌 3 | 关系库 SQLAlchemy 多方言 + `sqlglot`、`dlt` 接入**飞书多维表格**（防回环）、PG 统一队列定时同步（取代 `APScheduler`） | [Spec-04a](../../spec/archived/04a-backend-hardening-pg-raw-and-worker.md) AC-03 + [Spec-04b](../../spec/archived/04b-connectors-ai-upgrade-exports-and-sandbox.md) AC-01 | ✅ 已勾销 | [`8ef0f3d333`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/8ef0f3d33369ec066f75afbe5ad26734fab53ff5) · PG 队列定时同步、计划热更新及双副本互斥通过。[`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · 多方言读入与飞书防回环通过受控验证 |
| `D3.3` | 桌 3 | 普通 Office（`.docx/.xlsx/.pptx`）采用纯 Python 轻库原生解析（`Docling` 专攻扫描 PDF） | [Spec-04b](../../spec/archived/04b-connectors-ai-upgrade-exports-and-sandbox.md) AC-02 | ✅ 已勾销 | [`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · 三种普通 Office 格式在标准镜像中解析通过 |
| `D3.4` | 桌 3 | 引入 `FastEmbed`（纯 CPU `bge-small-zh-v1.5`，仅 `worker` 单点常驻供 `app` 调用）+ PG 混合检索 + `pgvector` HNSW | [Spec-04b](../../spec/archived/04b-connectors-ai-upgrade-exports-and-sandbox.md) AC-03 | ✅ 已勾销 | [`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · Worker 单点提供 512 维向量，混合检索和 HNSW 验证通过 |
| `D3.5` | 桌 3 | 拓扑微扩为 4 容器（独立 `worker` + PG 独立 `ws_raw_<id>` schema 替跨容器 DuckDB + `mem_limit`） | [Spec-04a](../../spec/archived/04a-backend-hardening-pg-raw-and-worker.md) AC-02, AC-03 | ✅ 已勾销 | [`8ef0f3d333`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/8ef0f3d33369ec066f75afbe5ad26734fab53ff5) · 四容器实跑，按空间隔离原始层。10 万行写入与同空间 Web、MCP 读取重叠 |
| `D4.1` | 桌 4 | 经营分析升级「参数化语义路由 + PostgreSQL 确定性算死 + 受约束自然语言综合」 | [Spec-07](../../spec/planned/07-external-actions-free-exploration-and-margin-pack.md) AC-02 | 📝 Spec 已写 | 待提交与执行勾销 |
| `D4.2` | 桌 4 | 知识问答一次补齐多轮追问 + SSE 流式 + 阈值拒答与严格真 Citation 核验 | [Spec-04b](../../spec/archived/04b-connectors-ai-upgrade-exports-and-sandbox.md) AC-03 + [Spec-05](../../spec/implement/05-frontend-antd-history-panorama-and-demo-sandbox.md) AC-03 | 04b 已勾销，余项待验 | [`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · 同步与流式追问、引用核验和无权拒绝通过。余项由 05 验收 |
| `D4.3` | 桌 4 | `LLM_MOCK_MODE=true` 改造为基于授权切片的确定性本地演示问答（消 503） | [Spec-04b](../../spec/archived/04b-connectors-ai-upgrade-exports-and-sandbox.md) AC-03 | ✅ 已勾销 | [`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · 离线问答只从授权资料取材，无依据时拒答 |
| `D4.4` | 桌 4 | OCR 死守金额/合同号/日期 0 误放行，非关键描述字段放宽自动放行 | [Spec-04b](../../spec/archived/04b-connectors-ai-upgrade-exports-and-sandbox.md) AC-02 | ✅ 已勾销 | [`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · 关键字段误放行 0，金额误读保留待核，描述 7/8 |
| `D4.5` | 桌 4 | 4 套 Golden Eval 回归回放集纳入换模型/改 Prompt/改检索/新场景硬门禁 | [Spec-04b](../../spec/archived/04b-connectors-ai-upgrade-exports-and-sandbox.md) AC-02, AC-03 + [Spec-06b](../../spec/planned/06b-rules-harness-hitl-and-im-sso.md) AC-03 + [Spec-07](../../spec/planned/07-external-actions-free-exploration-and-margin-pack.md) AC-02/05 | 04b 已勾销，余项待验 | [`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · 完成 OCR 和检索问答两套回放。余项由 06b、07 验收 |
| `D5.1` | 桌 5 | FDE 超管弹窗一键「创建 OTC 实景演示工作空间」（客户端零 Mock 开关） | [Spec-04b](../../spec/archived/04b-connectors-ai-upgrade-exports-and-sandbox.md) AC-05 + [Spec-05](../../spec/implement/05-frontend-antd-history-panorama-and-demo-sandbox.md) AC-05 | 04b 已勾销，余项待验 | [`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · 华兴精密机械实景空间创建与隔离通过。余项由 05 验收 |
| `D5.2` | 桌 5 | 同步升级 `otc-workbook.xlsx` + **补齐全站 8 类历史列表与全局追溯总览** | [Spec-04b](../../spec/archived/04b-connectors-ai-upgrade-exports-and-sandbox.md) AC-05 + [Spec-05](../../spec/implement/05-frontend-antd-history-panorama-and-demo-sandbox.md) AC-04 | 04b 已勾销，余项待验 | [`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · 手传工作簿、局部与全局历史接口通过。余项由 05 验收 |
| `D5.3` | 桌 5 | 首页经营风险 KPI 驾驶舱 + 跨页业务导流 + 修清 4 处前端 Bug | [Spec-05](../../spec/implement/05-frontend-antd-history-panorama-and-demo-sandbox.md) AC-01, AC-02 | 📝 Spec 已写 | 待提交与执行勾销 |
| `D5.4` | 桌 5 | 顶栏 `Ctrl+K` 升级为权限受控的订单/合同/文档/菜单四合一快搜 | [Spec-05](../../spec/implement/05-frontend-antd-history-panorama-and-demo-sandbox.md) AC-05 | 📝 Spec 已写 | 待提交与执行勾销 |
| `D6.1` | 桌 6 | 同步接入飞书/钉钉/企微 OAuth 单点登录（纯断网厂保留本地账号双轨） | [Spec-06b](../../spec/planned/06b-rules-harness-hitl-and-im-sso.md) AC-03 | 📝 Spec 已写 | 待提交与执行勾销 |
| `D6.2` | 桌 6 | 清理 Windows `resource` 与 `x86_64` 硬编码；国产库与 ARM64 按真厂按需接 | [Spec-04a](../../spec/archived/04a-backend-hardening-pg-raw-and-worker.md) AC-03 | 04a 已勾销，余项待验 | [`8ef0f3d333`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/8ef0f3d33369ec066f75afbe5ad26734fab53ff5) · Windows 原生降级与 Linux 架构路径通过。国产库和 ARM64 实机适配按需验证 |
| `D6.3` | 桌 6 | 升级为 `pg_dump` 在线热备调度（原 DuckDB 停机冷备随方案 A 消除）+ 校验告警 + Windows PowerShell 兼容 | [Spec-04a](../../spec/archived/04a-backend-hardening-pg-raw-and-worker.md) AC-03 | ✅ 已勾销 | [`8ef0f3d333`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/8ef0f3d33369ec066f75afbe5ad26734fab53ff5) · 在线备份、定时告警、校验、独立恢复、回滚及 PowerShell 和 Bash 脚本通过 |
| `D6.4` | 桌 6 | 实现「沙箱 → 客户内网配置脱敏迁移包」一键导出与导入 | [Spec-07](../../spec/planned/07-external-actions-free-exploration-and-margin-pack.md) AC-05 | 📝 Spec 已写 | 待提交与执行勾销 |
| `D6.5` | 桌 6 | 升级合规级审计台账（IP、`request_id`、姓名、全中文动作、字段 diff、分页导出） | [Spec-04a](../../spec/archived/04a-backend-hardening-pg-raw-and-worker.md) AC-01 + [Spec-05](../../spec/implement/05-frontend-antd-history-panorama-and-demo-sandbox.md) AC-04 | 04a 已勾销，余项待验 | [`8ef0f3d333`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/8ef0f3d33369ec066f75afbe5ad26734fab53ff5) · 后端审计追溯、Diff、筛选、分页与 CSV 导出通过。界面留 05 |
| `D7.1` | 桌 7 | 7 桌锁定后直接与老板共创完整 V2 PRD，统一对齐后续 Spec 底座设计 | 治理阶段 | ✅ **已勾销** | 已合入 `74470dc` |
| `D7.2` | 桌 7 | 6 条新协作铁律与分级提速门禁正式写入 `AGENTS.md` / `working-agreement.md` | 治理阶段 | ✅ **已勾销** | 已合入 `ef1c72d`（2026-12-18 提速增强） |
| `D7.3` | 桌 7 | 修复历史文档漂移与断链，沉淀 `ADR-0006/0007` 与 `docs/tech-lock.md` | 治理阶段 | ✅ **已勾销** | 已合入 `ef1c72d`（2026-12-18 排雷更新） |
| `D7.4` | 桌 7 | 治理收尾后即刻开启 V2 PRD 深化共创 | 治理阶段 | ✅ **已勾销** | 已合入 `74470dc` |

---

## 二、2 场专家会诊 8 项深水细节合约追踪（8 / 8 已绑定至精确 Spec + AC）

| 编号 | 会诊专家 | 锁定细节合约 | 精确绑定 Spec 与 AC | 当前状态 |
| :---: | :--- | :--- | :--- | :---: |
| `EX-A1` | 制造财务专家 | 订单毛利双口径裁决 + 缺成本/红字未对齐标「成本缺失·待补依据」绝不虚报暴利 | [Spec-07](../../spec/planned/07-external-actions-free-exploration-and-margin-pack.md) AC-04 | 📝 Spec 已写 |
| `EX-A2` | 制造履约专家 | 交付承诺协商改期留痕 + 部分发货分段进度 + 第三方代付拆单认领唯一流水防重核销 | [Spec-06a](../../spec/planned/06a-ontology-core-multi-metric-and-commitments.md) AC-03 | 📝 Spec 已写 |
| `EX-A3` | Harness 专家 | STOP 提案卡同单合并防轰炸 + 点击批准瞬间「事实新鲜度重检」过期强制拦停 | [Spec-06b](../../spec/planned/06b-rules-harness-hitl-and-im-sso.md) AC-02 | 📝 Spec 已写 |
| `EX-A4` | 本体建模专家 | 规则优先级 `本单特批 > 单厂规则 > 行业默认`（结构化条件禁脚本）+ 轻表单单对象平铺封顶 | [Spec-06a](../../spec/planned/06a-ontology-core-multi-metric-and-commitments.md) AC-02 + [Spec-06b](../../spec/planned/06b-rules-harness-hitl-and-im-sso.md) AC-01 | 📝 Spec 已写 |
| `EX-B1` | 外部集成专家 | Tier 1 内置（企微/飞书含多维表防回环/钉钉/金蝶云星空）+ 通用模板引擎 + Tier 2 预置模板包 | [Spec-07](../../spec/planned/07-external-actions-free-exploration-and-margin-pack.md) AC-01 | 📝 Spec 已写 |
| `EX-B2` | 身份安全专家 | 飞书/钉钉/企微 OAuth 严格白名单匹配已建档激活账号，未建档/停用一律拦截，严禁自动建号 | [Spec-06b](../../spec/planned/06b-rules-harness-hitl-and-im-sso.md) AC-03 | 📝 Spec 已写 |
| `EX-B3` | AI 评测专家 | 超范围拒答引导登 Data Gap + 4 套 Golden Eval 硬通过线（越权0/忠实95/路由90/非关键70/回放误触0） | [Spec-04b](../../spec/archived/04b-connectors-ai-upgrade-exports-and-sandbox.md) AC-02, AC-03 + [Spec-06b](../../spec/planned/06b-rules-harness-hitl-and-im-sso.md) AC-03 + [Spec-07](../../spec/planned/07-external-actions-free-exploration-and-margin-pack.md) AC-02/05 | 04b 已勾销，余项待验 · [`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · OCR 误放行 0，问答越权 0/60，忠实 44/44，拒答 16/16。余项由 06b、07 验收 |
| `EX-B4` | 性能稳定专家 | 单机 16G 推荐（8G 轻量档）SLA（10 万行分页 ≤1s、分析 ≤3s、本地检索自 04b 起至少 99% ≤500ms 且单笔预算 2s、落仓 ≤30s、外部熔断 ≤10s） | [Spec-04a](../../spec/archived/04a-backend-hardening-pg-raw-and-worker.md) AC-01/02 + [Spec-04b](../../spec/archived/04b-connectors-ai-upgrade-exports-and-sandbox.md) AC-01/03/05 + [Spec-05](../../spec/implement/05-frontend-antd-history-panorama-and-demo-sandbox.md) AC-04 + [Spec-07](../../spec/planned/07-external-actions-free-exploration-and-margin-pack.md) AC-01 | [`8ef0f3d333`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/8ef0f3d33369ec066f75afbe5ad26734fab53ff5) · 10 万行审计分页、落仓和经营查询达标。04a、04b 已勾销，余项待验 · [`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · 十万级历史最慢 0.786 秒，十万行 Excel 落仓 22.83 秒，常驻 2,901 笔检索均及时。余项由 05、07 验收 |

---

## 三、`PRD-v2` 全部 18 项功能模块与六期 Spec AC 映射表（18 / 18 已绑定，0 悬空）

| PRD 编号 | 模块名称 | 后端主落期与 AC | 前端/体验主落期与 AC | 关联止血与工程硬项 |
| :---: | :--- | :--- | :--- | :--- |
| `ENHANCE FR-01` | 账号全生命周期、安全闭环与合规审计 | `Spec-04a` AC-01 | `Spec-05` AC-03, AC-04 | 真 Logout、登录限流、安全头、diff 审计。04a 已勾销，余项待验 · [`8ef0f3d333`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/8ef0f3d33369ec066f75afbe5ad26734fab53ff5) · 账号生命周期、真登出、限流、安全头和审计后端通过。组织与审计页面留 05 |
| `ENHANCE FR-02` | FDE 治理增强与一键实景演示工作空间 | `Spec-04b` AC-05 | `Spec-05` AC-05 | FDE 弹窗一键建「华兴精密机械」四层岗位实景空间。04b 已勾销，余项待验 · [`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · 华兴空间后端与分角色数据通过。余项由 05 验收 |
| `ENHANCE FR-03` | 异构 ERP、飞书多维表格与智能上传 | `Spec-04a` AC-02/03 + `Spec-04b` AC-01 | `Spec-05` AC-03 | PG `ws_raw_<id>`、SQLAlchemy 多方言、`dlt` 飞书多维表防回环、统一 PG 队列调度。[`8ef0f3d333`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/8ef0f3d33369ec066f75afbe5ad26734fab53ff5) · PG 原始层和计划同步通过。04a、04b 已勾销，余项待验 · [`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · 多源落仓、上传和防回环通过。余项由 05 验收 |
| `ENHANCE FR-04` | 体检历史趋势、四路补录与源头整改建议单 | `Spec-04b` AC-01, AC-04 | `Spec-05` AC-03, AC-04 | PG SQL 体检下推、`custom` 复检（AC-01）、PDF/Word 整改单统一导出（AC-04）。04b 已勾销，余项待验 · [`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · 体检复查与两种整改单格式通过。余项由 05 验收 |
| `ENHANCE FR-05` | 开放本体对象映射、版本 Diff 与轻表单 | `Spec-06a` AC-01, AC-02 | `Spec-05` AC-04 + `Spec-06a` AC-02 | `ontology_core` 独立子包、`dagre` + `react-diff-viewer` |
| `ENHANCE FR-06` | 通用多指标口径裁决中心 | `Spec-06a` AC-02 | `Spec-06a` AC-02 | 拔除 `delivered_quantity` 硬编码、同屏合法双曲线 |
| `ENHANCE FR-07` | 全办公格式文档、中文水印与文档生命周期 | `Spec-04b` AC-02 | `Spec-05` AC-01, AC-03 | 纯 Python Office 轻库、`fonts-wqy-microhei` 水印、修 `--accent-soft`。04b 已勾销，余项待验 · [`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · Office 文件解析与原件处理通过。余项由 05 验收 |
| `ENHANCE FR-08` | 分层放行 OCR、透明复核与稳定不阻塞 | `Spec-04a` AC-03 + `Spec-04b` AC-02 | `Spec-05` AC-03 | 独立 `worker`、PG `SKIP LOCKED`、`max_retries=3`、保留 `stderr`。[`8ef0f3d333`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/8ef0f3d33369ec066f75afbe5ad26734fab53ff5) · 独立 Worker、死信、诊断和正常件可用性通过。04a、04b 已勾销，余项待验 · [`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · 识别分层、更正和索引完成检查通过。余项由 05 验收 |
| `ENHANCE FR-09` | 多轮流式零假引用问答、断网可用与合同台账 | `Spec-04b` AC-03 | `Spec-05` AC-03 | `FastEmbed` 单点 `worker` + 512 维部分 HNSW + 异步索引消持锁 + 本地演示问答。04b 已勾销，余项待验 · [`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · 授权流式追问、原文定位与断网问答通过。余项由 05 验收 |
| `ENHANCE FR-10` | 首页经营风险驾驶舱与跨页业务导流 | `Spec-04b` AC-05 | `Spec-05` AC-02 | 4 张 KPI 汇总卡、明细直达原文/归因/提案。04b 已勾销，余项待验 · [`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · 驾驶舱后端汇总与明细通过。余项由 05 验收 |
| `ENHANCE FR-11` | 受控自然语言追问、多格式报告与撤回分享 | `Spec-04b` AC-04 / `Spec-07` AC-02 | `Spec-05` AC-03 / `Spec-07` AC-02 | `WeasyPrint`（前端传图/后端 SVG）+ `python-docx` + `openai` SDK + PG 参数化 `sql_guard`。04b 已勾销，余项待验 · [`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · 两类报告四格式读回与分享撤回通过。余项由 05、07 验收 |
| `ENHANCE FR-12` | MCP 红绿灯修复直达与全历史治理草案 | `Spec-04b` AC-04 | `Spec-05` AC-02, AC-04 | 收敛 `transport.py`、全历史草案筛选。04b 已勾销，余项待验 · [`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · MCP 治理草案历史、审批、回滚和审计通过。余项由 05 验收 |
| `NEW FR-13` | 事件驱动 STOP 提案卡与统一拍板收件箱 | `Spec-06b` AC-02 | `Spec-06b` AC-02 | 独立 Harness、统一 PG Outbox `EventBusPort`、4 态+防轰炸+新鲜度重检 |
| `NEW FR-14` | 对外交付承诺独立追踪与多主体业务建模 | `Spec-06a` AC-03 | `Spec-06a` AC-03 | 四日隔离、协商改期、部分交付、第三方代付拆单防重 |
| `NEW FR-15` | 受控外部动作、主流生态分级、异常补偿与放权 | `Spec-07` AC-01 | `Spec-07` AC-01 | Tier 1/2 兼容包、10s 熔断、多维表防回环、M6 补偿队列、禁直改财务正式账 |
| `NEW FR-16` | 知识中心规则库/指导书库、站内统一对话助手与透明三步举一反三 | `Spec-06b` AC-01 / `Spec-07` AC-02 | `Spec-05` AC-03 + `Spec-06b` AC-01/02 + `Spec-07` AC-02 | FDE 起草→老板一键激活、站内统一对话助手 ≡ MCP 同源、追问转指导书 |
| `NEW FR-17` | 开放办公生态闭环、三平台组织同步与聊天窗内直批 OAuth | `Spec-06b` AC-03 / `Spec-07` AC-03 | `Spec-06b` AC-03 / `Spec-07` AC-03 | 飞书/钉钉/企微组织同步待激活白名单 OAuth、聊天窗互动卡片直批免跳系统 |
| `NEW FR-18` | 订单毛利副场景试金石与双层全站历史全景 | `Spec-04b` AC-05 / `Spec-07` AC-04 | `Spec-05` AC-04 / `Spec-07` AC-04 | 局部+全局 8 类历史总览、双口径毛利与缺成本待补。04b 已勾销，余项待验 · [`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · 本期只核销历史接口与分页。余项由 05、07 验收 |

---

## 四、2026-12-18 原型演练评审 6 项新增定调追踪（6 / 6 已绑定至精确 Spec + AC）

| 编号 | 老板评审定调 | 落地约束与机制 | 精确绑定 Spec 与 AC | 当前状态 |
| :---: | :--- | :--- | :--- | :---: |
| `PR-01` | 成熟企业级中后台框架（绝不手搓拼凑） | 强制基于 `Ant Design 5 + ProLayout` 一步到位三中心骨架并落地 9 大系统级要素（可折叠多级导航、顶部面包屑、URL Query 保状态的多标签页、声明式菜单路由注册表、三档统一右侧 `Drawer`、`ProTable` 工具栏与单号复制、统一反馈与 ErrorBoundary/403/404 页） | [visual-design-spec.md](../visual-design-spec.md) + [tech-lock.md](../tech-lock.md) + [Spec-05](../../spec/implement/05-frontend-antd-history-panorama-and-demo-sandbox.md) AC-01 | 📝 Spec 已写 |
| `PR-02` | 飞书 / 钉钉 / 企微三平台组织架构同步 | 三平台通讯录只读同步（含离职停用感知），同步人员默认待激活授权，管理员勾选分配角色与 `DataScope` 即开通免密 OAuth（守住白名单防越权红线） | [Spec-06b](../../spec/planned/06b-rules-harness-hitl-and-im-sso.md) AC-03 | 📝 Spec 已写 |
| `PR-03` | 聊天窗内直接互动/弹窗拍板（少登系统） | 飞书/钉钉/企微互动卡片支持聊天窗内点按钮或弹轻表单直接完成批准/驳回/特批并原地刷新回执，仅查完整水印合同时免密跳 Web | [Spec-06b](../../spec/planned/06b-rules-harness-hitl-and-im-sso.md) AC-02, AC-03 | 📝 Spec 已写 |
| `PR-04` | 「FDE 起草建构 → 企业只需激活推行」范式 | 项目初始化、数据治理、本体、候选口径、规则与指导书初稿全由 FDE 调研产出并提交「待激活卡」，老板只需决定「激活启用 / 暂不启用 / 退回微调」 | [Spec-06b](../../spec/planned/06b-rules-harness-hitl-and-im-sso.md) AC-01, AC-02 | 📝 Spec 已写 |
| `PR-05` | 真实企业四层岗位分工 + 菜单全放开可全看 | 确认杂活（OCR 校准/代付拆单/改期登记/超时核平）归一线专员；高管默认聚焦分析/问答/关键拍板；RBAC 菜单权放开时可浏览全部企业标签页 | [Spec-04b](../../spec/archived/04b-connectors-ai-upgrade-exports-and-sandbox.md) AC-05 + [Spec-05](../../spec/implement/05-frontend-antd-history-panorama-and-demo-sandbox.md) AC-01/05 + [Spec-06a](../../spec/planned/06a-ontology-core-multi-metric-and-commitments.md) AC-03 | 04b 已勾销，余项待验 · [`bf307d4e36`](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base/commit/bf307d4e36b6c9820ea2e9c6be200c57107ee696) · 演示空间四层岗位分工通过。余项由 05、06a 验收 |
| `PR-06` | 站内「统一智能对话助手」（≡ MCP 对等）+ 22 屏原型落档 | 系统内置顶全屏对话工作台 + 任意页右侧悬浮抽屉，与 MCP 100% 共用工具层/权限/红绿灯，支持混问文档+经营+待办并起草 STOP 提案；Stitch 22 屏基准正式落入视觉规范与 Spec | [Spec-05](../../spec/implement/05-frontend-antd-history-panorama-and-demo-sandbox.md) AC-03 + [Spec-06b](../../spec/planned/06b-rules-harness-hitl-and-im-sso.md) AC-02 + [Spec-07](../../spec/planned/07-external-actions-free-exploration-and-margin-pack.md) AC-02 | 📝 Spec 已写 |
