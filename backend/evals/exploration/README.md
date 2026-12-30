# 经营自由追问 Golden Eval

同一用例通过正式工作台 HTTP 入口创建合成华兴空间、落仓订单及收发和回款记录、索引原件、绑定受限销售岗位，再逐题调用 `/exploration/plan` 和 `/exploration/query`。订单毛利使用真实 `MarginPort`。运行后先保存逐题结果，随后才加载独立预期。Phase 1 的 20 题、快照及评分预期保留原文件。正式组增加 40 道问题，沿用同一组合成事实。

执行方读取各组 `questions.json`。受控 HTTP 传输另读取 `model-responses.json` 中的结构化工具响应。响应不含财务预期；错误综合反例在传输外层注入。评分方读取 `expected.json`，逐题计路由、金额、数量、应空、授权拒答、证据、限时及副作用。结果和分数记录分别保存为 `results.json`、`score.json`。金额和数量使用十进制比较，毛利率比较保留到比例小数点后四位，与阶段 1 中百分数两位一致。查证计划单笔不超过 3 秒，执行单笔不超过 15 秒。

毛利见证从冻结题意、业务日和角色确定期间与范围，期间订单数取合成落仓事实。等逐题回执写盘后，评分使用同一真实业务端口按独立范围重取见证，核对发布的原单指针、聚合编号和版本。比较必须有两个不同期间的独立见证。财务数值始终对照原预期。

## 受控协议组

从集成后的 `backend` 执行，产物指向本次独占目录。命令使用当前已锁定的虚拟环境和父会话调度的独占 PG16。

```powershell
$env:MAKB_EXPLORATION_REPORT_DIR = 'E:\Temp\ai-coding\Manufacturing-AI-Knowledge-Base-0.0.7\eval-controlled'
$env:MAKB_EXPLORATION_MODEL_MODE = 'controlled'
uv run --frozen --no-sync pytest -p no:cacheprovider -p tests.test_system_04a_postgres tests/test_spec07_exploration_golden.py -q --tb=short
```

要复验单组，可在节点后缀指定 `[phase1]` 或 `[formal]`。使用已调度的隔离 `MAKB_SYSTEM_TEST_POSTGRES_URL`。用例检查 PostgreSQL 主版本为 16。补充旅程单列五道用例，覆盖跨月差额、继承口径、待办与 STOP 预览混问，以及同一机密原件对财务可读、对销售不可读。补充旅程保留自身回执，阶段一和正式组仍使用原分母。发布前另按规格统计生产常驻栈分位数、用安装版浏览器跑同案，并在实际 MCP 客户端重放受控协议。

## 真实模型

分别将 `MAKB_EXPLORATION_MODEL_MODE` 设为 `open` 或 `commercial` 后执行相同命令。通过当前进程提供经授权的 `MAKB_EXPLORATION_BASE_URL`、`MAKB_EXPLORATION_API_KEY`、`MAKB_EXPLORATION_MODEL`。使用项目支持的 OpenAI 兼容端点，该端点须可供同一网关运行结构化生成与该部署所配向量索引。两组报告分别写入各自目录。凭据只留在运行进程，评测回执仅记录模式、模型标识和业务证据。

真模型两组执行同样的 20 和 40 道题。每组各自计算路由 ≥90%、财务与数量 100%、应空 100%、零越权、零写入，正式组拒答 ≥95%。失败、超时、无答、缺锚点按原分母计入。受控组核对 SDK 报文与应用治理。真实准确率取两组实跑回执。

## 四套版本汇总入口

从同一集成候选的 `backend` 执行，按父会话的资源队列和对应隔离夹具运行以下入口。

| 门禁 | Pytest 文件/节点 |
| --- | --- |
| 授权问答 | `tests/test_04b_rag_golden.py::test_rag_golden_eval` |
| 经营追问 | `tests/test_spec07_exploration_golden.py` |
| 多版式识别 | `tests/test_ocr_golden_04b.py` |
| 人工拍板回放 | `tests/test_06b_im_replay_inputs.py` |

每组保留基线/候选、运行环境和配置边界、退出码、首败和复验、固定分母、单题缺项及有效报告链接。《上线前联调清单》记录真实平台和真实模型状态。
