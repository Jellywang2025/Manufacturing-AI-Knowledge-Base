---
name: to-tickets
description: Break a plan, spec, or the current conversation into a set of tracer-bullet tickets, each declaring its blocking edges, published to the configured tracker (edges as text in one file per ticket locally, or native blocking links on a real tracker).
disable-model-invocation: true
---

# To Tickets

Break a plan, spec, or conversation into a set of **tickets**: tracer-bullet vertical slices, each declaring the tickets that **block** it.

The issue tracker and triage label vocabulary should have been provided to you. If not, tell the user to run `/setup-matt-pocock-skills`.

## Process

### 1. Gather context

Work from whatever is already in the conversation context. If the user passes a reference (a spec path, an issue number or URL) as an argument, fetch it and read its full body and comments.

### 2. Explore the codebase (optional)

If you have not already explored the codebase, do so to understand the current state of the code. Ticket titles and descriptions should use the project's domain glossary vocabulary, and respect ADRs in the area you're touching.

Look for opportunities to prefactor the code to make the implementation easier. "Make the change easy, then make the easy change."

### 3. Draft vertical slices

Break the work into **tracer bullet** tickets.

<vertical-slice-rules>

- Each slice cuts a narrow but COMPLETE path through every layer (schema, API, UI, tests): vertical, NOT a horizontal slice of one layer
- A completed slice is demoable or verifiable on its own
- Each slice is sized to fit in a single fresh context window
- Any prefactoring should be done first

</vertical-slice-rules>

Give each ticket its **blocking edges**: the other tickets that must complete before it can start. A ticket with no blockers can start immediately.

**Wide refactors are the exception to vertical slicing.** A **wide refactor** is one mechanical change (rename a column, retype a shared symbol) whose **blast radius** fans across the whole codebase, so a single edit breaks thousands of call sites at once and no vertical slice can land green. Don't force it into a tracer bullet; sequence it as **expand–contract**. First expand: add the new form beside the old so nothing breaks. Then migrate the call sites over in batches sized by blast radius (per package, per directory), each batch its own ticket blocked by the expand, keeping CI green batch to batch because the old form still exists. Finally contract: delete the old form once no caller remains, in a ticket blocked by every migrate batch. When even the batches can't stay green alone, keep the sequence but let them share an integration branch that all block a final integrate-and-verify ticket; green is promised only there.

### 4. Quiz the user

Present the proposed breakdown as a numbered list. For each ticket, show:

- **Title**: short descriptive name
- **Blocked by**: which other tickets (if any) must complete first
- **What it delivers**: the end-to-end behaviour this ticket makes work

Ask the user:

- Does the granularity feel right? (too coarse / too fine)
- Are the blocking edges correct: does each ticket only depend on tickets that genuinely gate it?
- Should any tickets be merged or split further?

Iterate until the user approves the breakdown.

### 5. Publish the tickets to the configured tracker

Publish the approved tickets. **How** depends on the tracker configured for this repository (see `docs/agents/issue-tracker.md` and `docs/agents/triage-labels.md`):

- **GitHub Issue Tracker（本仓库唯一标准）** → 按依赖顺序（阻塞项优先）逐票发布切片 Issue，并严格遵守仓库统一规范（受 `.github/workflows/governance.yml` 的 `issue-governance` 与 `.github/scripts/check_issue_format.py` 自动校验）：
  1. **唯一标题格式**：
     - Spec 实现切片：`[<版本号>][S<序号>/AC-<序号>] <中文简述>`（例如 `[0.0.5][S1/AC-01] ProLayout 三中心壳层与多标签页工作台`）；
     - 其余非切片工单分别遵循 `[Bug][<模块或版本>] <中文简述>`、`[Feat][<业务域>] <中文简述>`、`[Chore][<范围>] <中文简述>`（见 `.github/ISSUE_TEMPLATE/`）；
  2. **必填双维标签**：每张切片 Issue 必须携带合法状态/类型标签（默认 `ready-for-agent`，可按需叠加类型标签如 `enhancement` / `spec`），附加其他标签前须先执行 `gh label list` 核对仓库已有标签；
  3. **正文模板与发布命令**：切片正文必须严格遵循 `.github/ISSUE_TEMPLATE/slice.md`（包含 `## 规格、边界与权威上下文` 与适用时的 `## 契约红灯（适用时）`），先写入临时文件再通过 `gh issue create --title "..." --label "ready-for-agent" --body-file <路径>` 发布；
  4. **依赖声明**：优先使用 GitHub 原生阻塞关系；若当前工具不支持原生依赖，在正文「本片验收编号与前置 Issue」中显式链接前置 Issue 编号。
- **Local scratch files（仅用于离线草稿或未建远端工单的演练）** → write one file per ticket under `.scratch/<feature-slug>/issues/<NN>-<slug>.md`, numbered from `01` in dependency order (blockers first), keeping the same title format and `.github/ISSUE_TEMPLATE/slice.md` sections so it can be passed directly to `--body-file`.

Work the **frontier**: any ticket whose blockers are all done. For a purely linear chain that means top to bottom.

Do NOT close or modify any parent issue.

<issue-template>

<!-- 严格对齐 .github/ISSUE_TEMPLATE/slice.md，通过 --body-file 发布 -->

## 规格、边界与权威上下文

- 已确认的 Spec（路径、版本、提交 SHA）：
- 本片验收编号（AC-xx）与前置 Issue（无依赖时填「无」）：
- `In Scope` / `Out of Scope` 与允许修改的文件所有权范围：
- 权威原件路径（Spec、`GLOSSARY.md` / ADR、相关源码与既有测试）：
- 已被否决的备选方案及原因（无则填「无」）：

## 契约红灯（适用时）

- 实现前基线 SHA、包含验收用例的交接 SHA：
- `Codex ultra` 契约红灯子会话阶段结论（`RED_READY` / `ALREADY_PASSES` / `BLOCKED`）：
- 复现命令、预期结果和实际观察：

</issue-template>

In either form, keep authoritative paths accurate (pointing to frozen Spec, `GLOSSARY.md`, `docs/adr/`, and file ownership boundaries), and avoid pasting fragile long code dumps. Exception: if a prototype or bounded POC produced a concise contract snippet (state machine, reducer, schema, API/DTO signature), inline the decision-rich signature and cite the POC evidence.
