# 规格索引

每个业务目标维护一份 Spec。同一个版本可以交接多个切片。GitHub Issue 引用对应版本和验收编号。

| 目录 | 用途 | 进入条件 |
| --- | --- | --- |
| `governance/` | [协作约定](governance/working-agreement.md)与[规格模板](governance/spec-template.md) | 长期使用的协作规则或模板 |
| `planned/` | 规划中的业务规格 | 已明确要讨论的业务目标 |
| `implement/` | 已确认、正在推进的业务规格 | 老板确认当前版本 |
| `archived/` | 已完成的业务规格与验收索引 | 所有相关切片已验收并合入 |

有业务规格时再创建相应目录，将同一文件随状态移动。历史 Issue 与 PR 用提交 SHA 和文件路径引用当时所依据的版本。

## 版本号约定与规格列表

本项目按语义化迭代版本与 Spec 一一对应，并与 GitHub Milestone / Issue / PR 同步维护：
- `Spec-01` = **`0.0.1`**（已验收归档）
- `Spec-02` = **`0.0.2`**（已验收归档）
- `Spec-03` = **`0.0.3`**（已验收归档）
- `Spec-04a` = **`0.0.4a`**（已验收归档 · 后端安全闭环、PG 独立 raw schema、统一 Worker 与架构消环）
- `Spec-04b` = **`0.0.4b`**（已验收归档 · 多源接入、AI 可信升级、多格式导出与一键沙箱引擎）
- `Spec-05` = **`0.0.5`**（已验收归档 · 前端 Ant Design 5 一步到位三中心壳层、统一对话基础壳与全站历史全景）
- `Spec-06a` = **`0.0.6a`**（技术交付已归档，老板目视走查待安排 · `ontology_core` 独立子包、通用多指标裁决与交付承诺/多主体）
- `Spec-06b` = **`0.0.6b`**（实施规格已冻结 · 规则/指导书库、独立 Harness、双实例 HITL 与三平台 IM 同步直批）
- `Spec-07` = **`0.0.7`**（规划中 · 外部主流系统受控动作、透明举一反三、订单毛利副场景与迁厂包）

### 当前实施中的规格（`implement/`）

1. [Spec-06b（版本 `0.0.6b`）：规则/指导书库、独立 Harness、双实例 HITL 与三平台 IM 同步直批](implement/06b-rules-harness-hitl-and-im-sso.md)

### 规划中的规格（`planned/`）

1. [Spec-07（版本 `0.0.7`）：外部主流系统受控动作、透明举一反三、订单毛利副场景与迁厂包](planned/07-external-actions-free-exploration-and-margin-pack.md)

### 已归档的规格（`archived/`）

1. [Spec-01（版本 `0.0.1`）：共性底座骨架、FDE 入企里程碑核对表与 OTC 落仓体检](archived/01-core-fde-checklist-and-otc-ingestion.md)

2. [Spec-02（版本 `0.0.2`）业务对象与表格映射、统计口径裁决、企业文档权限与扫描识别](archived/02-ontology-mapping-ruling-and-document-acl.md)

3. [Spec-03（版本 `0.0.3`）OTC 经营分析工作台、场景指导书与双面受控 MCP 出口](archived/03-otc-analysis-playbook-and-mcp-server.md)

4. [Spec-04a（版本 `0.0.4a`）：后端安全闭环、PG 独立 raw schema、统一 Worker 与架构消环](archived/04a-backend-hardening-pg-raw-and-worker.md)

5. [Spec-04b（版本 `0.0.4b`）：多源接入、AI 可信升级、多格式导出与一键沙箱引擎](archived/04b-connectors-ai-upgrade-exports-and-sandbox.md)

6. [Spec-05（版本 `0.0.5`）：前端 Ant Design 5 焕新、全站历史全景与黄金沙箱体验闭环](archived/05-frontend-antd-history-panorama-and-demo-sandbox.md)

7. [Spec-06a（版本 `0.0.6a`）：可复用本体内核（`ontology_core`）、通用多指标裁决与交付承诺/多主体](archived/06a-ontology-core-multi-metric-and-commitments.md)
