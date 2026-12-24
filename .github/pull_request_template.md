<!--
PR 标题、正文与标签受 .github/workflows/governance.yml 自动硬门禁校验，请严格遵守：
- 标题正则（9 前缀）：^(feat|fix|perf|refactor|test|docs|chore|ci|revert)\([^)]+\): .+
- 必填标签：至少附带 1 个仓库合法类型或分诊标签（如 enhancement / bug / perf / documentation / spec / chore / ci / ready-for-agent 等，详见 docs/agents/triage-labels.md）。
- 请按标题前缀三选一，删除其余两档示例：
  - A 档（feat）：保留下方 3 节（含固定 6 列表头、发布及回滚影响核对、逐行 Closes #<编号>）。
  - B 档（fix / revert）：替换为「## 问题与根因」「## 修复方案与影响边界」「## 复现与回归验证」。
  - C 档（perf / refactor / test / docs / chore / ci）：替换为「## 变更范围与关联」「## 核验与留档」。
-->

## 规格与设计期 POC

- 仓库内 Spec 路径、版本、确认提交、候选提交及各票依赖：
- 设计期有界 POC 结论与未合入说明（无则填「无」）：

## 逐票验收

| 子工单 | 红灯交接 SHA | 编码 SHA | 自测（pass/fail/skip/not-run） | OCR 与处置 | `Codex ultra` 独立验收 |
| --- | --- | --- | --- | --- | --- |
| | | | | | |

## 整体验收与清理确认

- `Codex ultra` 最终跨模块整体意图终审结论与候选 SHA：
- 本地全量测试与 GitHub Actions 链接（如曾有失败，注明四分类归因与处置）：
- 发布及回滚影响核对（数据库迁移 / 环境变量 / 依赖变更 / 回滚方式）：
- 剩余风险与待老板确认后清理的 Orca 子会话/worktree 清单（显式标注 POC 会话）：
- 关联关闭（每张子 Issue 单独一行 `Closes #编号`）：

<!--
========== B 档 · 缺陷修复与紧急回滚 PR（fix(...) / revert(...) 专用，使用时替换以上内容） ==========

## 问题与根因

- 关联工单 / CI 失败链接（如 `Fixes #<编号>`）：
- 故障现象与触发条件：
- 真实根因：
- 同类隐患全仓排查结论：

## 修复方案与影响边界

- 核心改动点：
- 数据 / 配置 / 兼容性影响：
- 回滚方案：

## 复现与回归验证

- 修前复现失败证据：
- 修后回归测试通过证据（精确命令与 `pass/fail/skip/not-run`）：
- 剩余未测边界：
-->

<!--
========== C 档 · 性能 / 重构 / 测试 / 文档 / 治理 / CI PR（perf / refactor / test / docs / chore / ci(...) 专用，使用时替换以上内容） ==========

## 变更范围与关联

- 关联版本 / 文档 / Issue：
- 核心改动点（`perf` 须附前后基准对照）：
- 影响范围与回滚边界：

## 核验与留档

- 本地实测命令与结果（`pass / fail / skip / not-run`）：
- 限制边界与留档说明：
-->
