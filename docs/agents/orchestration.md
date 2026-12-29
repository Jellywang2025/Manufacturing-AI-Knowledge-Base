# Orca 多会话编排规范

本规范定义本项目在 Orca 下的双层父会话与多子会话编排方式、角色边界、模型路由、授权模式、权威上下文传递与人工审批红线。项目自身的 [AGENTS.md](../../AGENTS.md)、[协作约定](../../spec/governance/working-agreement.md) 与人工审批要求始终高于具体执行技巧。

## 1. 角色边界、双选择题派发与 7 类会话路由

0. **开工前 0 号环境门禁**：主会话在新 Spec 编码前自动运行 [只读体检](../../scripts/preflight-env.ps1) `pwsh -NoProfile -File scripts/preflight-env.ps1`，将 `PASS` 和退出码 `0` 交接给版本父会话。若为 `NEEDS_OWNER_CLEANUP`（`1`）或 `BLOCKED`（`2`），停在编码前汇报实测指标与选项，待老板手动处理或批准清理并复检 `PASS`。严禁自动起停 Docker、删除资源或操作凭据。
1. **双层父会话与物理隔离**：
   - **🏠 主工作树（`main` · 项目会话统筹 · Antigravity）**：老板日常高频主沟通总控台，承担全局业务与技术讨论、调研、方案定案、Spec 冻结、拆票、进度巡检与复盘等一切跨版本协作；核心纪律是保持主工作树干净在 `main`，不直接切功能分支混跑编码集成。
   - **版本独立工作树（`feat/spec-<版本号>` · `<版本号> 父会话统筹`）**：该版本执行期的主沟通窗口，由主会话通过 `orca worktree create --no-parent --surface chat` 独立建树并固定显示名，专注该版本子会话编排、验收与合入，收工合入 `main` 后整棵树清理。
2. **派生版本父会话前的强制双选择题**：主会话每次拉起 `<版本号> 父会话统筹` 前，必须先向老板弹出 **2 道选择题**：
   - **① 执行引擎与推理档位**：推荐 **`codex` (`gpt-6.3-astra` `ultra`)**（省 Antigravity 额度） / `codex` (`gpt-6.3-astra` `xhigh`)（提速档） / 沿用 `antigravity`（Gemini Neon，强视觉看图场景）。
   - **② 本版本项目多阶段审批与阶段汇报模式**（仅针对项目多阶段交付与 Git/PR 审批节点，与客户端沙箱/编辑工具权限无关）：**默认严格门禁**（触发 `commit`/`merge`/`push`/PR/重跑 CI/合入/清理前逐项汇报请示） / **半自动授权**（编码、推分支、建 PR、修绿 CI 自动推进，仅最终合入 `main` 与清理前请示） / **全流程临时授权**（端到端自动完成并在终审 `PASS` 且 CI 全绿后合入 `main`、关票与清理；**绑定硬熔断阀且仅限当期版本，绝不自动延续至下期**）。
   - 选定的授权模式必须明文写入版本父会话启动提示词（Codex 不会读取 Antigravity 用户级全局规则，须由本项目文档与启动提示词自洽约束）。
3. **子会话严禁递归派生**：所有子会话只在版本父会话划定的 worktree 与任务边界内运行，**严禁私自创建 PR、严禁再派生下级子会话、严禁自我归档、严禁直接向老板发问**。
4. **跨会话语言**：父子会话之间使用**简体中文业务规范与验收口径**，同时原样保留精确的文件路径、代码符号、CLI 命令与命令输出，避免来回翻译导致中文界面文案或验收口径失真。

| 阶段 / 会话角色 | Orca Agent | 模型与推理档位 | Worktree 策略 | 职责与权限边界 |
| --- | --- | --- | --- | --- |
| **项目总统筹会话（日常沟通与拆票）** | `antigravity`（主会话） | Gemini Neon | 🏠 主工作树（`main`） | 全局讨论、调研、视觉/架构定案、Spec 冻结、拆票与弹窗启动版本父会话 |
| **版本父编排会话（`<版本号> 父会话统筹`）** | 默认推荐 `codex`（启动前弹窗可选 `antigravity`） | **`gpt-6.3-astra` `ultra`**（备选 `xhigh`；或 Gemini Neon） | 独立顶层 worktree（`feat/spec-<版本号>`，`--no-parent`） | 按选定授权模式统筹 DAG、**并行前冻结线性迁移号与共享契约**、集成后跑静态+快检+交界回归、维护单一集成 PR 与整树收尾清理 |
| **阶段 1 · 设计期有界 POC**（可选） | `codex` | `gpt-6.2-sol` `xhigh`（高风险 `ultra`） | `--worktree new-child` | 证实/证伪单一外部技术假设；隔离在独立 worktree，**严禁直接合入生产分支** |
| **阶段 2/3 · 契约红灯测试官**（分级门禁 · 仅高危核心红线） | `codex` | `gpt-6.2-sol` **`ultra`** | `--worktree new-child` | 仅对权限越权、财务算账/防重、防误写红线票写契约红灯，记录 `RED_READY` / `ALREADY_PASSES` / `BLOCKED` |
| **阶段 3 · 编码实现子会话（×1~4）** | `codex` | 常规 `gpt-6.2-sol` `xhigh`（极简文档/脚手架可 `high`；架构难题升 `ultra`） | `--worktree new-child` | 独立 worktree 内完成实现、切片 TDD/定向集成自测与 [OCR 委托 + Codex 审查](open-code-review.md)（零 DeepSeek） |
| **阶段 4 · 版本级跨模块终审**（合齐统一跑 1 次） | `codex` | `gpt-6.2-sol` **`ultra`** | 全新干净 `--worktree new-child` | 全部子票集齐后基于固定 SHA 承担 100% 全量慢检/多容器/浏览器 E2E/Golden Eval 验收，对照原始需求 + Spec + 完整 Diff + 总账做一次跨模块终审；不改产品代码 |
| **阶段 6 · CI 只读监控**（可选） | `codex` | `gpt-6.3-astra` **`medium`**（复杂报错升 `high`） | `--worktree current` | 严格只读跟进 CI、按四分类归因、提派单建议；禁改代码、禁重跑流水线 |
| **阶段 6 · CI 门禁修复** | 唤醒原 `codex` 编码子会话 | 沿用原会话（必要时升格 `ultra`） | 原 worktree（`orchestration send`） | 保留原实现上下文定向修复本次改动引发的失败 |

- **执行中升格规则**：编码子会话（`xhigh`）若暴露出未解决的架构级判断或跨模块根因问题，立刻停止猜测并上报父会话，由父会话确认决策或升格交由 `gpt-6.2-sol` `ultra` 处理。

## 2. Orca CLI 编排原语（仅父会话执行）

父会话先解析当前会话的 Orca 可执行文件（优先 `$env:ORCA_CLI_COMMAND`，否则 `orca`），并先读取版本匹配的技能指南 `<ORCA> skills get orchestration`。常用命令：

```powershell
# 0. 由 🏠 主工作树（main）按双选择题结果启动版本独立工作树父会话
#    若选择 Codex（推荐）：--agent codex --model gpt-6.3-astra --effort ultra
#    若选择 Antigravity：--agent antigravity（不传 --model/--effort）
<ORCA> worktree create --environment local --repo "id:<repoId>" `
  --name "spec-<版本号>" --branch "feat/spec-<版本号>" --base-branch main --no-parent `
  --agent codex --model gpt-6.3-astra --effort ultra --surface chat --prompt $kickoffPrompt --json
<ORCA> worktree set --environment local --worktree "identity:<newIdentityKey>" `
  --display-name "<版本号> 父会话统筹" --json

# 1. 创建或绑定编排 Run（统一带 --environment local 锁定本机 Orca）
<ORCA> orchestration run-create --environment local --objective "<Spec 名称与版本>"

# 2. 按依赖建任务 DAG（支持 --deps '["task_id"]'）
<ORCA> orchestration task-create --environment local --spec-file <任务文件> --task-title "<短标题>"

# 3. 启动独立 worktree 子会话（常规编码用 xhigh；红灯/验收/终审/高难架构用 ultra）
<ORCA> orchestration worker-start --environment local `
  --task <task_id> --worktree new-child --name <短名> `
  --agent codex --model gpt-6.2-sol --effort xhigh --keep-open

# 4. 沟通与定向唤醒（多行正文统一用 --body-file，严禁 heredoc）
<ORCA> orchestration reply --id <message_id> --body-file <答复文件>
<ORCA> orchestration send --to dispatch:<dispatch_id> --subject "<主题>" --body-file <消息文件>

# 5. 按授权模式或经老板明确批准后的收尾清理
<ORCA> orchestration worker-release --dispatch <dispatch_id>
<ORCA> worktree rm --worktree name:<短名>
```

- **事件驱动，严禁忙等**：派发后直接结束当前轮次，等待 Orca 在子会话 `ask`、`worker_done` 或 `escalation` 时自动唤醒；严禁写 `sleep` 轮询脚本，严禁手动绕过 `worker-start` 自建 worktree。
- **前置冻结**：主会话确认性能 AC 的常驻态/冷态、样本量、P95、P99 与单笔硬上限。父会话在并行派发前冻结依赖拓扑、合并顺序及线性 Alembic 迁移号，将共享路由/类型签名、公共权限与并发守卫的依据写入 Task Spec。
- **单通道验证**：并行工作树可同时编码，由父会话统一安排本机 Vitest、真实 Chrome、PG 容器、`docker compose`、`pnpm build` 等重型验证，上一任务完成后才释放通道。全仓重型回归交 GitHub 免费并行 Linux CI。
- **集成及复验**：单票守住 0 P0、0 P1、安全权限、数据正确性、核心性能。只有非权限、非错数、其余门禁全绿的极冷门边角 P2 可登记至 `pre-final-blockers.md` 后先合本地集成分支。切片集齐后统一先红后绿清零。仅改测试、仓外脚本或单模块微调时，父会话按 Diff 复用未受影响产品模块的同版本全绿回执，重跑真实受影响的门禁。用仓库原生命令留退出码与原始日志，禁止复杂仓外元校验与定制散列核对器。一次性脚本的路径、文件锁、断言笔误就地修通，仅复验失败片段。
- **同因复审与终审收口**：权限撤回窗口、并发写锁、404 出口和表单脏状态等同因缺陷，共用守卫并横扫同模块的相邻接口后复审。约 50 行以内的收口小补丁直进版本级 `ultra` 终审。终审只余 1–2 文件极小问题时，由 `ultra` 对变动文件增量核销取得候选 `PASS`。合 `main` 前须 0 P0、0 P1、0 P2、唯一 `ultra` 终审 `PASS` 及线上全量 CI 全绿。
- **并发与并行条件**：每批独立并发子会话建议不超过 4 个；仅当任务间无未决契约依赖、文件所有权不冲突、且各自可独立集成与验证时才并行。
- **开跑前轻量资源体检**：版本父会话建立 Run 与首个子会话前，须先核查本机磁盘余量（含 `E:\Temp\ai-coding`）与 Docker 残留容器/卷，避免中途环境耗尽触发空转。

## 3. 强制权威长上下文、验收口径与来源优先级

**任务修改范围 ≠ 上下文阅读范围。** 管控子会话边界靠清晰的 `In/Out of Scope` 与文件所有权声明，而不是隐瞒上下文；严禁把原始材料反复做“摘要的摘要”造成链式失真。冻结 Spec 与派发含性能/加载/并发 AC 的任务前，须明确写清**测试环境（常驻态/冷态）与统计达标线（如 P95/P99 + 单笔硬上限）**，禁止一刀切零长尾导致无休止返工。

每次派发子会话时，必须把以下 **4 类权威原件路径** 直接交给子会话阅读：

1. 原始需求、已批准的 Spec 文档与业务术语表（`GLOSSARY.md`）/ `docs/adr/`（形成后）；
2. 架构不变量、当前接口与数据契约、仓库目录结构与依赖边界；
3. 目标模块及相邻模块的当前源码、既有测试与排障记录；
4. **已被否决的备选方案及其否决原因**（防止子会话重走已被排除的老路）。

不同材料出现冲突时，按以下 **权威来源优先级** 裁决（同级冲突必须上报老板裁决，且本顺序不覆盖安全红线与人工审批）：

```text
已明确批准的最新决策 > 当前权威 Spec > 当前接口与契约定义 > 当前生产代码实现 > 既有测试代码 > 历史设计文档 / 旧工单 > Agent 摘要
```

## 4. 人工审批硬红线与分级授权模式

**详细设计与编码计划获批，不代表批准对 Git 或远端系统做任何变更。** 在默认严格门禁下，以下动作执行前必须取得老板的明确授权：

- 将子会话改动提交（`commit`）或合并（`merge` / `cherry-pick`）进父 / Spec 分支；
- 推送代码到远端分支（`push`）；
- 创建、更新或合入合并请求（PR）；
- 重新触发、取消或修改自动化门禁（CI）流水线；
- 执行部署、凭据操作、读写线上环境或任何破坏性命令；
- 释放或删除任何子会话及其 worktree（含阶段 1 POC 会话）。

> **分级授权例外与硬熔断阀**：仅当老板在启动版本父会话的授权选择题中明确授予 **「半自动授权」** 或 **「全流程临时授权」** 时，版本父会话方可在明文授权范围内自动执行对应阶段动作。**全流程临时授权仅限当期版本，绝不自动延续至下期，且强制绑定硬熔断阀**：任一切片、单项验收或集成轮返修超过 **3 轮**仍未收敛，或出现 **≥ 2 次** Docker/环境崩溃，或遇到超出当前版本范围的破坏性改动、凭据/安全红线、生产环境操作或无法自主解决的业务阻塞，一律立刻暂停并带证据向老板汇报拍板。

## 5. 子会话标准启动任务模板（Task Spec）

父会话将以下结构写入 `--spec-file` 启动子会话（按阶段裁剪）：

```markdown
# 子会话任务单（禁止直接面向用户 / 禁止提 PR / 禁止派生子会话 / 禁止自我归档）

- 角色：<有界 POC / 契约红灯测试官 / 编码实现 / 独立验收与跨模块终审 / CI 只读监控>
- 工单与 AC：<工单路径与 AC-xx>
- 预期基线 SHA：<SHA>

## 沟通与上报规则
- 禁止直接向老板提问；遇到需求歧义、契约冲突、架构越界或阻塞时，整理具体选项与权衡，调用 `orca orchestration ask` 上报父会话。
- 未经父会话明确授权，禁止推送远端或操作外部系统。

## 范围与所有权边界
- In Scope：<明确交付物与验收标准>
- Out of Scope：<明确排除项，禁止改动未获批的公共契约与无关模块>
- 允许修改的文件范围：<精确路径或模块>

## 权威上下文（直接阅读原件）
- Spec 与工单：<精确路径与提交 SHA>
- 术语与决策：<GLOSSARY.md / docs/adr/ 路径>
- 相关源码与测试：<精确路径>
- 已被否决的备选方案及原因：<关键负面约束与出处>

## 验证要求与诚实汇报
- 必跑命令：<项目统一测试入口或最窄切片检查命令>
- 完成后通过 `worker_done` 回报：
  1. 实际基线/变更文件清单（及明确获批时的提交 SHA）；
  2. 每条命令的精确退出码，如实区分 `pass` / `fail` / `skip` / `not-run`（严禁把环境受限未运行伪装成通过或代码缺陷）；
  3. 契约红灯须首行标明 `RED_READY` / `ALREADY_PASSES` / `BLOCKED`；独立验收须首行标明 `PASS` / `FAIL` / `BLOCKED`；
  4. OCR 委托 + Codex 审查覆盖与处置摘要（编码子会话必填）、剩余风险与未覆盖测试面。
```

## 6. 门禁失败四分类与收尾清理

所有仓库改动通过独立分支与合规 PR。编码期兜底巡检间隔 45–60 分钟，进入 PR/CI 即停。单一 PR 发布后立即释放空闲 `ultra` 会话并保留证据、工作树，将 PR/CI 状态交 `watch-pr` 事件监听。合入 `main`、关票及授权清理后止步，下一版本须另行确认。

任一切片、单项验收或集成轮返修超过 3 轮仍未收敛，或 Docker/环境崩溃达到 2 次，立即停报老板并附首败与重试证据。严禁自动重启 Docker。

1. **CI / 测试失败四分类与同类一次清零**：每次失败必须归类为以下之一，并记入工单或 PR 回执：
   - **本次改动引起**（`change-caused`）：优先通过 `orca orchestration send` 唤醒原负责该模块的 Codex 编码子会话原地修复；**若属架构或测试共性问题（如 SQLite 后台异步写锁、前端框架兼容警告、公共夹具污染），必须先全仓扫描同类用例一次性打包清零再重新提交终审和 CI，严禁爆一个修一个打地鼠**；
   - **基础设施临时抖动**（`transient-infra`）：确认 runner、网络抖动或未改动老用例的偶发锁竞争，保留首败证据。授权范围内最多自动 `--failed` 重跑 1 次，第二次仍败按可复现缺陷精准修复。
   - **仓库既有问题**（`repo-wide`）：记录与本改动无关的证据并登记后续处理；
   - **外部权限或证据阻塞**（`blocked`）：明确阻塞原因并暂停推进，严禁掩盖。
2. **阶段 8 验收、收尾清理与定向资源回收**：
   - 严禁在子会话刚集成完毕就立即销毁其 worktree；全部子会话与 worktree 保留至阶段 4 终审通过、单一集成 PR 的 CI 全绿且验收清单齐备；
   - 收尾时列出可清理的子会话与 worktree 清单（显式标注阶段 1 POC 会话），在严格门禁/半自动模式下待老板同意后再清理，在全流程临时授权模式下于合入 `main` 并关票后执行 `worker-release` 与 `worktree rm` 并附清单汇报；
   - 同步执行**收尾轻量资源体检与定向清理**：检查本机磁盘与 Docker 占用，仅定向清理本版本产生的临时容器、无用卷及 `E:\Temp\ai-coding` 下本版本大体积过程产物，**严禁执行全域 `docker system prune -a` 误伤其他项目镜像**。
