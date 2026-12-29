import { describe, expect, it } from 'vitest';
import { tableName } from '../src/features/ingestion/quality-and-gap/api';

describe('AC-01 业务台账名称', () => {
  it('展示已知业务单据的名称，保护自定义落仓标识', () => {
    expect(tableName('raw_contracts')).toBe('销售合同');
    expect(tableName('RAW_SALES_ORDERS')).toBe('销售订单');
    expect(tableName('raw_supplier_deliveries_v2')).toBe('落仓台账');
    expect(tableName('来料验收')).toBe('来料验收');
  });
});
