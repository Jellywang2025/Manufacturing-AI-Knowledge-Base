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
- `Spec-02` = **`0.0.2`**（已定版，实施中）
- `Spec-03` = **`0.0.3`**（规划中）

### 已归档的规格（`archived/`）

1. [Spec-01（版本 `0.0.1`）：共性底座骨架、FDE 入企里程碑核对表与 OTC 落仓体检](archived/01-core-fde-checklist-and-otc-ingestion.md)

### 实施中的规格（`implement/`）

2. [Spec-02（版本 `0.0.2`）：可视化本体映射、口径裁决与企业文档知识空间（含分层 OCR 与四态 ACL）](implement/02-ontology-mapping-ruling-and-document-acl.md)

### 规划中的后续规格（`planned/`）

3. [Spec-03（版本 `0.0.3-planned`）：OTC 经营分析工作台、场景指导书与受控 MCP 出口](planned/03-otc-analysis-playbook-and-mcp-server.md)
