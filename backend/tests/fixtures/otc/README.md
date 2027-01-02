# OTC 脱敏夹具

`otc-workbook.xlsx` 和 `otc-source.sqlite3` 使用相同的虚构客户、业务编号和金额。工作表名对应 SQLite 表名。需要分表导入时，填写工作表名，并将目标表设为对应的 `raw_` 前缀表。

| 工作表 / 源表 | 建议单号列 | 行数 |
| --- | --- | ---: |
| `customers` | `customer_no` | 3 |
| `contracts` | `contract_no` | 3 |
| `opportunities` | `opportunity_no` | 3 |
| `sales_orders` | `sales_order_no` | 5 |
| `work_orders` | `work_order_no` | 3 |
| `production_allocations` | `allocation_no` | 3 |
| `shipments` | `shipment_no` | 3 |
| `invoices` | `invoice_no` | 3 |
| `payments` | `payment_no` | 3 |

框架合同 `HT-001` 对应商机 `CRM-01` 和分批订单 `0007`、`0012`。直接合同 `HT-002` 对应订单 `0020` 和按单工单 `WO-01`。合产工单 `WO-02` 有跨订单分配，`WO-03` 缺少分配。订单 `0012` 有重复行，相关发货单 `SH-02` 缺签收日。订单 `0040` 的合同号未对齐且交期为空。红字发票 `INV-03` 保留负金额。

在 `backend` 目录执行 `uv run python -m tests.fixtures.otc.generate` 可重建两份夹具。

## 华兴实景演练

从 `backend` 目录运行 `uv run python -m tests.fixtures.otc.generate --output <任务目录>/otc-workbook.xlsx`，以当前上海业务日重新生成。复盘固定日期时传 `--as-of YYYY-MM-DD`。如需体验不同岗位的数据范围，传入目标空间内的 `--sales-id`、`--sales-dept`、`--finance-id`、`--finance-dept`。数字均来自本次新建的演示账号和部门。在手工导入时只选 `hx_` 工作表，原有九张表对应旧版回归。生成器按需通过 `--write-source` 重建旧版 SQLite 源。

| 工作表 | 落仓目标 |
| --- | --- |
| `hx_customers` | `raw_customers` |
| `hx_contracts` | `raw_contracts` |
| `hx_opportunities` | `raw_opportunities` |
| `hx_sales_orders` | `raw_sales_orders` |
| `hx_work_orders` | `raw_work_orders` |
| `hx_production_allocations` | `raw_production_allocations` |
| `hx_shipments`、`hx_missing_receipt` | 分两批上传至 `raw_shipments` |
| `hx_invoices` | `raw_invoices` |
| `hx_payments` | `raw_payments` |

FDE 超管可以从工作空间管理调用 `POST /api/v1/workspaces/sandbox/otc`，或在交互终端运行 `uv run python -m app.modules.sandbox --url http://127.0.0.1:8000 --code huaxing-otc`。终端提示输入当前 FDE 会话令牌，以及六个企业岗位各自独立的初始口令。应用在新空间复用当前 FDE 超管身份，其余角色为财务专员、销售专员、商务专员、财务总监、销售总监及老板。若 API 自动生成初始口令，在当前响应中一次性告知 FDE。已有工作空间编码会返回 409。

- 以老板登录，打开交付裁决历史。对比 `SO-001` 发货 1,000 件与签收 850 件，选择签收口径并确认生效。
- 以销售专员补录 `HX-SH002` 签收日期。补录前 `SO-002` 显示「缺签收凭据」，到期与发货事实另行判定。上传签收凭据后查看新一轮体检和经营明细。
- 比较老板和销售专员的 `MO-088`。老板可查看完工 100 件、已分配 60 和 30 件、未分配 10 件。销售专员的列表和汇总隐藏合产余量。
- 以财务专员在红章扫描合同识别就绪后核对原框，提交正式值，生成带引用的问答，再校准并检查原问答的更正记录。
- 商务专员可以看到机密底价协议的文件名，销售专员无法查阅正文。以获授权的总监或老板查看有水印的原件。
- 以财务专员为 `HX-HT001` 补录「验收后30天」及到期日。余额 1,200,000 元从「资料不足·待补依据」转为「已确认逾期」。FDE 可回看待审、已确认与已驳回治理草案。
- 在同一华兴空间以老板进入「智能对话助手」，选「华兴合同与经营依据」，输入「HT-2026-018 违约金条款 + 华东区上月毛利下滑原因 + 帮我起草华东重工暂停发货提案卡」。点「查看查证计划」，确认查证范围后点「开始查证」。回看原文第八条，核对每日万分之五、累计最高百分之五。对比华东两个月的封存账，按签约口径分摊加急费，收入均为 300,000 元，成本 240,000 元、折让 6,000 元。加急费从 3,000 元变为 48,000 元，毛利从 51,000 元降至 6,000 元，差额为 −45,000 元。运费单列，不重复扣减。保存为指导书和监控卡片，前往指导书库核对待激活状态。提案应定位收货单位为华东重工的 `HX-SO-CASH-A`。提交责任人确认后，回到待办核实原单并拍板，从审计核对唯一处置记录。演示不要求启用真实外发。

在订单毛利页另看当前业务日。用 `SO-001` 和 `HX-SO-CASH-A` 对照签约、开票和实收并切换加急费分摊。对照不会改变企业裁决。`HX-SO-CASH-B` 缺少生产成本，`SO-002` 红字尚未核平，两笔均保留待补原因，不能按零成本参与排名。封存月份与当前业务日分别核对。

从 `backend` 运行 `uv run python -m tests.fixtures.otc.generate --output <任务目录>/华兴台账.xlsx --signoff <任务目录>/签收补录.xlsx`。按演练空间的业务日生成，如需回放可加 `--as-of YYYY-MM-DD`。`hx_sales_orders` 的 `consignee_name` 仅用于核实收货单位，原合同与付款关系沿用台账。第二份文件按业务日前十日填写 `HX-SH002`，在登记该单缺口后上传。已一键创建的空间只补录签收单，不要将整本台账再次导入。手工台账只包含业务行，权限、原件、财务封存账和规则需按目标空间的流程配置。

手工导入路径按表上传、运行体检、保存生效映射、创建裁决卡并确认、上传并识别资料、问答、保存交付报告。后端联验用例是 `tests/test_otc_sandbox.py`。保存后从 `GET /api/v1/analysis/reports/{id}/export?format=json` 读取同一案例报告。其他格式由报告导出切片提供。
