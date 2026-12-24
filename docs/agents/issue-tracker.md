# GitHub 工单与 PR 规范

工单与 PR 统一维护在 GitHub 仓库 [Jellywang2025/Manufacturing-AI-Knowledge-Base](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base)。业务规格保存在仓库的 [`spec/`](../../spec/README.md)。Issue 引用固定版本的规格与验收编号，PR 引用对应 Issue、变更边界和实测验证结果。

## 1. 切片 Issue 规范

- **唯一标题格式**：`[<版本号>][S<序号>/AC-<序号>] <中文简述>`
  - 示例：`[0.0.5][S1/AC-01] ProLayout 三中心壳层与多标签页工作台`
- **必填分诊标签**：发布切片 Issue 时必须附带 [分诊标签](triage-labels.md)（默认 `ready-for-agent`）；如需额外标签须先通过 `gh label list` 核对仓库已有标签，严禁传入不存在的标签名。
- **正文模板与提交方式**：正文须严格按 [切片 Issue 模板](../../.github/ISSUE_TEMPLATE/slice.md) 填写 Spec 路径/版本/提交 SHA、AC 编号、`In Scope` / `Out of Scope`、文件所有权、权威原件路径、已否决方案与契约红灯记录（适用时），并统一通过 `gh issue create --body-file <路径>` 发布。
- **依赖管理**：有依赖时优先使用 GitHub 原生依赖；当前工具无法登记原生依赖时，在 Issue 正文显式链接阻塞工单。前置工单完成验收后再开始被阻塞切片。
- **分工与审批**：项目总统筹会话（Antigravity）从已确认 Spec 运行 `to-tickets`，与老板确认切片粒度和依赖后按授权发布。子会话遇业务行为或公开契约歧义时，通过 `orca orchestration ask` 带选项回传父会话确认。

## 2. PR 标题、正文两档模板与 CI 自动硬门禁

每个 Spec 使用一个面向 `main` 的单一集成 PR；日常缺陷修复、测试补齐、规格归档与治理维护使用轻量 PR。所有面向 `main` 的 PR 均由 `.github/workflows/governance.yml` 调用 `.github/scripts/check_pr_format.py` 自动强校验，不合规将直接拦截合入。

### PR 标题正则（强制）

```regex
^(feat|fix|docs|test|chore|refactor)\([^)]+\): .+
```

| 标题前缀 | 适用场景 | 标题示例 | 对应正文模板 |
| :--- | :--- | :--- | :---: |
| `feat(<版本号>): <中文简述>` | 版本功能单一集成 PR | `feat(0.0.5): Ant Design 5 三中心壳层与历史全景` | **A 档** |
| `fix(<版本号或模块>): <中文简述>` | 缺陷修复 PR | `fix(0.0.4b): 隔离 SQLite ACL 草案用例后台写锁` | **B 档** |
| `test(<版本号或模块>): <中文简述>` | 测试补齐或用例修复 PR | `test(0.0.4b): 补齐权限回收边界回归用例` | **B 档** |
| `docs(<版本号或范围>): <中文简述>` | 规格冻结、归档或文档更新 PR | `docs(0.0.4b): 归档验收证据与总账勾销记录` | **B 档** |
| `chore(<范围>): <中文简述>` | 治理规范、CI/脚本与流程维护 PR | `chore(governance): 落地 PR 格式自动门禁` | **B 档** |
| `refactor(<版本号或模块>): <中文简述>` | 不改公开行为的结构重构 PR | `refactor(analytics): 拆分查询投影辅助函数` | **B 档** |

### PR 正文两档模板（详见 [PR 模板](../../.github/pull_request_template.md) 与 [pr 技能](../../.agents/skills/pr/SKILL.md)）

- **A 档 · 版本功能集成 PR（`feat(...)`）**：严格保留固定 3 节，不得改写章节名或 6 列表头：
  1. `## 规格与设计期 POC`
  2. `## 逐票验收`（必须包含固定 6 列表头：`| 子工单 | 红灯交接 SHA | 编码 SHA | 自测（pass/fail/skip/not-run） | OCR 与处置 | \`Codex ultra\` 独立验收 |`）
  3. `## 整体验收与清理确认`（必须包含每行一条 `Closes #<编号>`，随合并统一关闭全部关联子 Issue）
- **B 档 · 轻量修复 / 文档 / 治理 PR（`fix/test/docs/chore/refactor(...)`）**：固定保留 2 节精简模板：
  1. `## 变更范围与关联`（写清关联版本/文档/Issue、核心变更点与影响/回滚边界）
  2. `## 核验与留档`（写清本地实测命令与结果、限制边界与留档说明）

## 3. 权限与审批红线

- GitHub 工单发布、推送、PR 创建与合入须严格遵守 [Orca 编排规范](orchestration.md) 中的人工审批红线与当期授权模式，由项目已授权的执行端通过 `--body-file` 办理。
- 发布前确认目标仓库为本仓库；执行端缺少权限时，须提供可直接发布的内容与证据，并如实记录权限缺口。
- 新需求和缺陷统一先从 Issue 进入[分诊](triage-labels.md)，严禁跳过规格确认或私自合并 PR。
