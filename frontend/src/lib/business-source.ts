const businessLabels = new Map([
  ['raw_customers', '客户台账'], ['raw_contracts', '销售合同'], ['raw_opportunities', 'CRM 商机'],
  ['raw_sales_orders', '销售订单'], ['raw_work_orders', '生产工单'],
  ['raw_production_allocations', '合产分配记录'], ['raw_shipments', '发货与签收'],
  ['raw_invoices', '开票台账'], ['raw_payments', '回款台账'],
]);

export function businessSourceName(key: string) {
  const canonical = key.toLowerCase();
  return businessLabels.get(canonical) ?? (canonical.startsWith('raw_') ? '落仓台账' : key);
}
