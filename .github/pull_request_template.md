<!--
PR 标题与正文受 .github/workflows/governance.yml 自动硬门禁校验，请勿修改规定标题格式与章节名：
- 标题正则：^(feat|fix|docs|test|chore|refactor)\([^)]+\): .+
  - 版本功能集成（A 档）：feat(<版本号>): <中文简述>
  - 轻量修复/测试/文档/治理/重构（B 档）：fix/test/docs/chore/refactor(<版本号或范围>): <中文简述>
- 请按标题前缀二选一：
  - feat(...) 仅保留「A 档」3 个固定章节（含 6 列表头与逐行 Closes #<编号>），删除下方 B 档示例。
  - 非 feat(...) 仅保留「B 档」2 个固定章节，删除上方 A 档内容。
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
- 剩余风险与待老板确认后清理的 Orca 子会话/worktree 清单（显式标注 POC 会话）：
- 关联关闭（每张子 Issue 单独一行 `Closes #编号`）：

<!--
========== B 档 · 轻量修复 / 文档 / 治理 PR（fix/test/docs/chore/refactor(...) 专用，使用时替换以上内容） ==========

## 变更范围与关联

- 关联版本 / 文档 / Issue：
- 核心变更点：
- 影响范围与回滚边界：

## 核验与留档

- 本地实测命令与结果（pass / fail / skip / not-run）：
- 限制边界与留档说明：
-->
