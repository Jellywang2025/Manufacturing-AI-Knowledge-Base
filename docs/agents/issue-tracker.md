# GitHub 工单与 PR 规范

工单与 PR 统一维护在 GitHub 仓库 [Jellywang2025/Manufacturing-AI-Knowledge-Base](https://github.com/Jellywang2025/Manufacturing-AI-Knowledge-Base)。业务规格保存在仓库的 [`spec/`](../../spec/README.md)。Issue 与 PR 均受 `.github/workflows/governance.yml` 双端自动化硬门禁校验（PR 由 `.github/scripts/check_pr_format.py` 校验，Issue 由 `.github/scripts/check_issue_format.py` 校验）。

## 1. 四类全生命周期 Issue 规范（禁用空白裸 Issue）

仓库已在 `.github/ISSUE_TEMPLATE/config.yml` 中配置 `blank_issues_enabled: false`，网页端与 CLI 创建 Issue 均须选用以下 4 类模板之一，并至少附带 1 个[仓库合法标签](triage-labels.md)：

| 工单类型 | 模板文件 | 唯一标题格式（CI 强校验） | 标题示例 | 默认标签 |
| :--- | :--- | :--- | :--- | :--- |
| **Spec 实现切片** | [slice.md](../../.github/ISSUE_TEMPLATE/slice.md) | `[<版本号>][S<序号>/AC-<序号>] <中文简述>` | `[0.0.5][S1/AC-01] ProLayout 三中心壳层与多标签页工作台` | `ready-for-agent` |
| **缺陷报告** | [bug.md](../../.github/ISSUE_TEMPLATE/bug.md) | `[Bug][<模块或版本>] <中文简述>` | `[Bug][knowledge] 合同水印中文姓名缺失` | `bug`, `needs-triage` |
| **需求 / 功能增强** | [feature.md](../../.github/ISSUE_TEMPLATE/feature.md) | `[Feat][<业务域>] <中文简述>` | `[Feat][驾驶舱] 增加按客户筛选逾期明细` | `enhancement`, `needs-triage` |
| **治理 / 技术债 / 任务** | [chore.md](../../.github/ISSUE_TEMPLATE/chore.md) | `[Chore][<范围>] <中文简述>` | `[Chore][governance] 升级 PR 与 Issue 双端门禁` | `chore`, `needs-triage` |

- **正文与发布方式**：统一将模板正文写入临时文件并通过 `gh issue create --title "..." --label "..." --body-file <路径>` 发布；附加额外标签前须先执行 `gh label list` 核对仓库已有标签。
- **依赖管理**：切片工单有前置依赖时优先使用 GitHub 原生依赖；工具不支持时在正文显式链接阻塞工单，前置工单完成验收后再开工。
- **分工与审批**：项目总统筹会话（Antigravity）从已确认 Spec 运行 `to-tickets`，与老板确认切片粒度和依赖后按授权发布。子会话遇业务行为或公开契约歧义时，通过 `orca orchestration ask` 带选项回传父会话确认。

## 2. PR 标题（9 前缀）、正文 3 档模板、必填标签与 CI 硬门禁

每个 Spec 使用一个面向 `main` 的单一集成 PR；缺陷修复/回滚与性能/重构/测试/文档/治理/CI 使用独立轻量 PR。所有面向 `main` 的 PR 均由 `.github/workflows/governance.yml` 强制校验 **标题正则 + 对应档位必填章节 + 至少 1 个合法仓库标签**，不合规将直接拦截合入。

### PR 标题正则（强制）

```regex
^(feat|fix|perf|refactor|test|docs|chore|ci|revert)\([^)]+\): .+
```

| 标题前缀 | 适用场景 | 标题示例 | 对应正文档位 | 推荐标签 |
| :--- | :--- | :--- | :---: | :--- |
| `feat(<版本号>): <中文简述>` | 版本功能单一集成 PR | `feat(0.0.5): Ant Design 5 三中心壳层与历史全景` | **A 档** | `enhancement` |
| `fix(<版本号或模块>): <中文简述>` | 缺陷修复 PR | `fix(0.0.4b): 隔离 SQLite ACL 草案用例后台写锁` | **B 档** | `bug` |
| `revert(<版本号或模块>): <中文简述>` | 紧急回滚 PR | `revert(0.0.5): 回滚异常分页缓存改动` | **B 档** | `bug` / `chore` |
| `perf(<版本号或模块>): <中文简述>` | 性能优化与基准提升 PR | `perf(history): 缩短十万行联合查询排序键` | **C 档** | `perf` |
| `refactor(<版本号或模块>): <中文简述>` | 不改公开行为的结构重构 PR | `refactor(analytics): 拆分查询投影辅助函数` | **C 档** | `chore` |
| `test(<版本号或模块>): <中文简述>` | 测试补齐或用例修复 PR | `test(0.0.4b): 补齐权限回收边界回归用例` | **C 档** | `chore` / `ci` |
| `docs(<版本号或范围>): <中文简述>` | 规格冻结、归档或文档更新 PR | `docs(0.0.4b): 归档验收证据与总账勾销记录` | **C 档** | `documentation` / `spec` |
| `chore(<范围>): <中文简述>` | 治理规范与流程维护 PR | `chore(governance): 落地 PR 与 Issue 双端门禁` | **C 档** | `chore` |
| `ci(<范围>): <中文简述>` | GitHub Actions 与门禁脚本维护 PR | `ci(governance): 纯文档与模板跳过慢检流水线` | **C 档** | `ci` |

### PR 正文三档模板（详见 [PR 模板](../../.github/pull_request_template.md) 与 [pr 技能](../../.agents/skills/pr/SKILL.md)）

- **A 档 · 版本功能集成 PR（`feat(...)`）**：严格保留固定 3 节，不得改写章节名或 6 列表头：
  1. `## 规格与设计期 POC`
  2. `## 逐票验收`（必须包含固定 6 列表头：`| 子工单 | 红灯交接 SHA | 编码 SHA | 自测（pass/fail/skip/not-run） | OCR 与处置 | \`Codex ultra\` 独立验收 |`）
  3. `## 整体验收与清理确认`（必须包含**发布及回滚影响核对**与每行一条 `Closes #<编号>`，随合并统一关闭全部关联子 Issue）
- **B 档 · 缺陷修复与紧急回滚 PR（`fix(...)` / `revert(...)`）**：独立成档，必须写清根因、排查与复现验证，严格保留 3 节：
  1. `## 问题与根因`（关联 `Fixes #<编号>` 或 CI 失败链接、故障现象、真实根因、同类隐患全仓排查结论）
  2. `## 修复方案与影响边界`（核心改动点、数据/配置/兼容性影响、回滚方案）
  3. `## 复现与回归验证`（修前复现失败证据 → 修后回归测试通过证据、剩余未测边界）
- **C 档 · 性能 / 重构 / 测试 / 文档 / 治理 / CI PR（`perf` / `refactor` / `test` / `docs` / `chore` / `ci(...)`）**：固定保留 2 节精简模板：
  1. `## 变更范围与关联`（关联版本/文档/Issue、核心改动点、影响范围与回滚边界；`perf` 须含前后基准对照）
  2. `## 核验与留档`（本地实测命令与 `pass/fail/skip/not-run`、限制边界与留档说明）

## 3. 权限与审批红线

- GitHub 工单发布、推送、PR 创建与合入须严格遵守 [Orca 编排规范](orchestration.md) 中的人工审批红线与当期授权模式，由项目已授权的执行端通过 `--body-file` 办理。
- 发布前确认目标仓库为本仓库；执行端缺少权限时，须提供可直接发布的内容与证据，并如实记录权限缺口。
- 新需求和缺陷统一先从对应 Issue 模板进入[双维标签分诊](triage-labels.md)，严禁跳过规格确认或私自合并 PR。
