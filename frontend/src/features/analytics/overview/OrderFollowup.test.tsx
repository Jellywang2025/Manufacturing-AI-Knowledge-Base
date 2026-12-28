import { WorkbenchTheme } from '../../../theme/WorkbenchTheme';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, test } from 'vitest';
import type { Overview } from '../api';
import { OverviewPage } from './OverviewPage';

test('AC-01 无法归属出库的同号订单可继续跟进并核对授权原件', async () => {
  const overview: Overview = {
    priority: 'order_first', warning_days: 7, mapping_version_id: 1, ruling_version_id: 1,
    work_orders: [{
      work_order_no: 'WO-01', completed_quantity: 100, unallocated_quantity: 70,
      unallocated_label: '分配待定', review_order_nos: ['0007'],
      allocations: [{ sales_order_no: '0012', allocated_quantity: 30 }],
    }],
    receivables: [],
    orders: [{
      sales_order_no: '0007', labels: [], promised_date: null, order_quantity: null, unshipped_quantity: null,
      shipments: [], review_sources: [
        { batch_id: 10, raw_doc_no: '0007', order_quantity: '60', promised_date: '2026-12-03' },
        { batch_id: 11, raw_doc_no: '0007', order_quantity: '90', promised_date: '2026-12-03' },
      ],
    }, {
      sales_order_no: '0021', labels: [], promised_date: '2026-12-03', order_quantity: 20,
      unshipped_quantity: null, shipments: [], review_shipment_nos: ['SH-501'],
    }],
  };
  render(<WorkbenchTheme><OverviewPage api={async <T,>() => overview as T} token="" workspaceId={1}
    logout={() => undefined} canRead canConfigure={false} /></WorkbenchTheme>);
  const order = await screen.findByRole('button', { name: '0007' });
  const row = screen.getByRole('row', { name: /0007/ });
  expect(within(row).getByText('订单归属待核对')).toBeVisible();
  expect(within(row).queryByText('已确认延期')).not.toBeInTheDocument();
  const user = userEvent.setup();
  await user.click(order);
  const detail = within(screen.getByRole('dialog', { name: '经营单据明细' }));
  expect(detail.getByRole('heading', { name: '待核对的订单原件' })).toBeVisible();
  for (const value of ['10', '11', '60 件', '90 件']) expect(detail.getByText(value)).toBeVisible();
  expect(detail.queryByText('150 件')).not.toBeInTheDocument();
  await user.click(screen.getByRole('button', { name: 'WO-01' }));
  expect(detail.getByRole('heading', { name: '分配归属待核对' })).toBeVisible();
  expect(detail.getByText('70 件')).toBeVisible();
  expect(detail.getByText('30 件')).toBeVisible();
  expect(detail.queryByText('60 件')).not.toBeInTheDocument();
  const disputed = screen.getByRole('row', { name: /0021/ });
  expect(within(disputed).getByText('出库记录待核对')).toBeVisible();
  await user.click(within(disputed).getByRole('button', { name: '0021' }));
  expect(detail.getByRole('heading', { name: '出库记录待核对' })).toBeVisible();
  expect(detail.getByText('SH-501')).toBeVisible();
  expect(detail.queryByText('发收有差异')).not.toBeInTheDocument();
});
