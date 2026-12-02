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
