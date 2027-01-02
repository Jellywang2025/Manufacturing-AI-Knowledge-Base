# 测试约定

Spec 写定验收条件和关键用例。Antigravity 父会话通过 [Orca 编排](../docs/agents/orchestration.md) 调度全新独立 worktree 的 `Codex`（`gpt-6.2-sol` `ultra`）子会话编写契约红灯、执行固定 SHA 独立验收及最终跨模块终审；`Codex` 编码子会话（常规 `gpt-6.2-sol` `xhigh`，架构难题升格 `ultra`）负责实现侧测试、自测、OCR 审查与返修。

- 契约用例关联 `AC-xx`，从 Spec 约定的公开入口验证输出、错误和状态变化。入口相同时，复用参数化数据、共享夹具和运行器。人工复检按 Spec 执行。
- **混合模式契约红灯**：有明确公开契约或界面行为的切片，从实现前基线由 `Codex ultra` 子会话编写契约测试并执行红灯检查，记录本片 AC、基线 SHA、用例命令、退出码和实际结果。目标行为缺失对应 `RED_READY`，行为已有对应 `ALREADY_PASSES`（附真实覆盖证据），环境、入口或规格妨碍验证对应 `BLOCKED`。
- **独立验收与跨模块终审**：编码集成后，父会话在全新干净 worktree 拉起新的 `Codex ultra` 子会话，独立复跑关键契约用例与统一检查入口，记录 `PASS`、`FAIL` 或 `BLOCKED` 与实测证据；全部子票就绪后由 `Codex ultra` 对照原始需求、Spec 与完整集成 Diff 做跨模块整体意图终审。验收期间保持产品代码和契约测试原样。
- **诚实回执与四分类**：所有子会话汇报必须如实区分 `pass` / `fail` / `skip` / `not-run`，失败按 [Orca 编排规范](../docs/agents/orchestration.md) 归类为本次改动引起、基础设施临时抖动、仓库既有问题或外部阻塞。
- CI 对待合入的 PR 提交先跑静态检查，再跑全量测试。首片确定技术栈后接入实际命令，Python 项目采用 `pyright` → `pytest` 的顺序。具体门禁和复验规则见[协作约定](../spec/governance/working-agreement.md)。

## 后端 CI 分层与零妥协提速规则

- **安全与质量零妥协**：测试严禁弱化生产级 Argon2 密码参数或跳过安全断言；新增重型 Golden Eval、10 万行压测、WeasyPrint PDF、四容器联调与端到端沙箱旅程统一标注 `@pytest.mark.slow`，保持快检纯粹。
- **180 秒快检红线锚定线上分片 CI**：每次代码 push 和 PR 运行快检。CI 按 `not slow` 收集完整节点，各片沿用 `uv run pytest -m "not slow" -n auto` 与 `worksteal`。片 0–5 按模块权重均衡分配。片 6 独立运行 `test_spec07_mcp_protected.py`，用 `--maxprocesses=1` 避免其他用例争用资源，保留用例内的跨端并发。片 7 独立运行 `test_qa_offline_evidence.py`，沿用 `--maxprocesses=2`。各片仍执行 180 秒硬停，`backend` 核对全部节点并要求最早启动至最晚退出不超过 180 秒。
- **纯文档/治理 PR 快过**：仅修改 `docs/**`、`spec/**`、`**/*.md` 等文档与编排说明的提交/PR 跳过重型 `CI` 流水线，仅运行必需的 `governance` 门禁检查。
- **本机开发与慢检分工**：本机开发期从 `backend` 优先跑受影响模块切片（10–30 秒级快反馈），不强求 Windows 单进程把全量快检硬压 180 秒；提交就绪的非草稿 PR 与版本级唯一 `ultra` 终审跑通完整慢检（真实 PostgreSQL、隔离 SQLite 的 PDF/OCR 与协议旅程、系统并发、四容器热备与 Golden Eval）。Spec-04a 归档时快检为 726 项，三组慢检分别为 272、47、16 项，冻结的授权契约另在 PostgreSQL 上复验。

## 临时产物与复现

首个切片建立统一测试入口，并把它交给本机开发、独立验收和 CI 共用。每次运行用系统临时目录中的独立路径，受限环境用统一忽略目录 `.tmp/`。成功后清理本次创建的目录，失败时返回失败码，并保留可定位的日志。将测试数据和状态文件隔离在本次运行范围内。
