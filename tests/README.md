# 测试约定

Spec 写定验收条件和关键用例。Antigravity 父会话通过 [Orca 编排](../docs/agents/orchestration.md) 调度全新独立 worktree 的 `Codex`（`gpt-6.2-sol` `ultra`）子会话编写契约红灯、执行固定 SHA 独立验收及最终跨模块终审；`Codex` 编码子会话（常规 `gpt-6.2-sol` `xhigh`，架构难题升格 `ultra`）负责实现侧测试、自测、OCR 审查与返修。

- 契约用例关联 `AC-xx`，从 Spec 约定的公开入口验证输出、错误和状态变化。入口相同时，复用参数化数据、共享夹具和运行器。人工复检按 Spec 执行。
- **混合模式契约红灯**：有明确公开契约或界面行为的切片，从实现前基线由 `Codex ultra` 子会话编写契约测试并执行红灯检查，记录本片 AC、基线 SHA、用例命令、退出码和实际结果。目标行为缺失对应 `RED_READY`，行为已有对应 `ALREADY_PASSES`（附真实覆盖证据），环境、入口或规格妨碍验证对应 `BLOCKED`。
- **独立验收与跨模块终审**：编码集成后，父会话在全新干净 worktree 拉起新的 `Codex ultra` 子会话，独立复跑关键契约用例与统一检查入口，记录 `PASS`、`FAIL` 或 `BLOCKED` 与实测证据；全部子票就绪后由 `Codex ultra` 对照原始需求、Spec 与完整集成 Diff 做跨模块整体意图终审。验收期间保持产品代码和契约测试原样。
- **诚实回执与四分类**：所有子会话汇报必须如实区分 `pass` / `fail` / `skip` / `not-run`，失败按 [Orca 编排规范](../docs/agents/orchestration.md) 归类为本次改动引起、基础设施临时抖动、仓库既有问题或外部阻塞。
- CI 对待合入的 PR 提交先跑静态检查，再跑全量测试。首片确定技术栈后接入实际命令，Python 项目采用 `pyright` → `pytest` 的顺序。具体门禁和复验规则见[协作约定](../spec/governance/working-agreement.md)。

## 后端 CI 分层

- 每次 push 和 PR 都运行快检。CI 先按 `not slow` 收集完整节点，按模块分给三个并行运行器。每片从启动 `uv run pytest -m "not slow" -n auto` 起执行 180 秒硬停。原 `backend` 检查汇总三个分片，核对各片实际完成的节点与计划一致，并用最早启动到最后正常退出的跨度检查整体不超过 180 秒，计入分片错峰。收集阶段有跳过即停止分片，任一分片缺报、跳过、失败或超时也会使汇总失败。
- 提交就绪的 PR 还运行慢检，覆盖真实 PostgreSQL、隔离 SQLite 的 PDF/OCR 与协议旅程及系统并发场景。Spec-04a 归档时快检为 726 项，三组慢检分别为 272、47、16 项，冻结的授权契约另在 PostgreSQL 上复验。
- 本机从 `backend` 运行原快检命令 `uv run pytest -m "not slow" -n auto`，由一个 pytest 控制进程收集完整快检。

## 临时产物与复现

首个切片建立统一测试入口，并把它交给本机开发、独立验收和 CI 共用。每次运行用系统临时目录中的独立路径，受限环境用统一忽略目录 `.tmp/`。成功后清理本次创建的目录，失败时返回失败码，并保留可定位的日志。将测试数据和状态文件隔离在本次运行范围内。
