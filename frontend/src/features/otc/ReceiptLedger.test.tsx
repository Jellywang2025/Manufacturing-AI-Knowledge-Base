import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, test, vi } from 'vitest';
import { createApi } from '../../lib/api';
import { WorkbenchTheme } from '../../theme/WorkbenchTheme';
import { ReceiptLedger } from './ReceiptLedger';
import type { Claim, ContractChoice, Receipt } from './api';

const receipts = '/api/v1/otc/bank-receipts';
const detail = receipts + '/1';
const claims = detail + '/claims';
const readback = claims + '/11';
const contractLookup = '/api/v1/otc/claim-contracts?q=';
const receipt: Receipt = {
  id: 1, bank_transaction_no: 'TEST-BANK-01', received_on: '2026-12-01', received_amount: '500000.00',
  claimed_amount: '0.00', unallocated_amount: '500000.00', status: 'unclaimed', payer_name: '合成代付公司',
  payer_relationship: 'affiliated_company', evidence_reference: '银行回单', original_evidence_reference: '银行回单',
};
const claimed: Receipt = { ...receipt, status: 'claimed', claimed_amount: '500000.00', unallocated_amount: '0.00' };
const contracts: ContractChoice[] = [
  { contract_id: 'A', contract_no: 'TEST-HT-A', customer_name: '合成客户甲', receivable_amount: '300000.00' },
  { contract_id: 'B', contract_no: 'TEST-HT-B', customer_name: '合成客户乙', receivable_amount: '200000.00' },
];
const claim: Claim = {
  id: 11, receipt_id: receipt.id, evidence_reference: '已保存的书面委托',
  allocations: [
    { contract_id: 'A', contract_no: 'TEST-HT-A', amount: '300000.00', source_record_no: '原单-甲' },
    { contract_id: 'B', contract_no: 'TEST-HT-B', amount: '200000.00', source_record_no: '原单-乙' },
  ],
};

function deferredResponse() {
  let resolve!: (response: Response) => void;
  const promise = new Promise<Response>((done) => { resolve = done; });
  return { promise, resolve };
}

function ledgerResponse(row: Receipt) {
  return Response.json([row], { headers: { 'X-Total-Count': '1' } });
}

function renderLedger(respond: (url: string, method: string) => Response | Promise<Response> | undefined) {
  const transport = vi.fn((url: string, init: RequestInit) => {
    const response = respond(url, init.method ?? 'GET');
    if (response) return response;
    if (url.startsWith(receipts + '?')) return ledgerResponse(receipt);
    if (url === detail) return Response.json(receipt);
    if (url.startsWith(contractLookup)) return Response.json(contracts);
    throw new Error(`意外请求 ${init.method} ${url}`);
  });
  vi.stubGlobal('fetch', transport);
  render(<WorkbenchTheme><ReceiptLedger api={createApi()} write /></WorkbenchTheme>);
  return (path: string, method = 'GET') => transport.mock.calls.filter(([url, init]) =>
    url.split('?')[0] === path && init.method === method).length;
}

async function openClaim() {
  const user = userEvent.setup();
  await user.click(await screen.findByRole('button', { name: receipt.bank_transaction_no }));
  await user.click(await screen.findByRole('button', { name: '拆单认领' }));
  const drawer = within(await screen.findByRole('dialog', { name: '第三方代付拆单认领' }));
  return { user, drawer };
}

async function submitClaim() {
  const { user, drawer } = await openClaim();
  await user.type(drawer.getByLabelText('代付委托依据'), '书面委托');
  for (const [index, contract] of contracts.entries()) {
    const row = index + 1;
    const picker = drawer.getByRole('combobox', { name: `合同 ${row}` });
    await user.click(picker);
    const option = await waitFor(() => {
      const listbox = document.getElementById(picker.getAttribute('aria-controls') ?? '');
      if (!listbox) throw new Error('合同选项尚未打开');
      return within(listbox).getByRole('option', { name: new RegExp(contract.contract_no) });
    });
    await user.click(option);
    await user.type(drawer.getByLabelText(`分摊金额 ${row}（元）`), contract.receivable_amount!);
  }
  await user.click(drawer.getByRole('button', { name: '提交拆单认领' }));
  return { user, drawer };
}

test('财务认领等一次组合回读才显示完整回执，关闭时只刷新一次且旧待认领操作不可用', async () => {
  const readResult = deferredResponse();
  const refreshDetail = deferredResponse();
  let posted = false;
  const count = renderLedger((url, method) => {
    if (url === claims && method === 'POST') {
      posted = true;
      return Response.json({ id: claim.id, receipt_id: receipt.id }, { status: 201 });
    }
    if (!posted) return;
    if (url === readback) return readResult.promise;
    if (url === detail) return refreshDetail.promise;
    if (url === claims) return Response.json([claim]);
    if (url.startsWith(receipts + '?')) return ledgerResponse(claimed);
  });

  const { user, drawer } = await submitClaim();
  await waitFor(() => expect(count(readback)).toBe(1));
  expect(drawer.queryByText('核平成功')).not.toBeInTheDocument();
  await act(async () => { readResult.resolve(Response.json({ receipt: claimed, claim })); });
  expect(await drawer.findByText('核平成功')).toBeVisible();
  expect(drawer.getByText('已保存的书面委托')).toBeVisible();
  expect(drawer.getByRole('row', { name: /TEST-HT-A.*300,000.00.*原单-甲/ })).toBeVisible();
  expect(drawer.getByRole('row', { name: /TEST-HT-B.*200,000.00.*原单-乙/ })).toBeVisible();
  expect(count(receipts)).toBe(1);
  expect(count(detail)).toBe(1);
  expect(count(claims)).toBe(0);

  await user.click(drawer.getByText('关闭', { exact: true }));
  await waitFor(() => expect(count(detail)).toBe(2));
  const pending = within(await screen.findByRole('dialog', { name: '银行流水详情' }));
  expect(pending.getByText('正在加载…')).toBeVisible();
  expect(pending.queryByRole('button', { name: '拆单认领' })).not.toBeInTheDocument();
  expect(pending.queryByRole('button', { name: '补充银行回单' })).not.toBeInTheDocument();
  expect(pending.queryByRole('button', { name: '停用' })).not.toBeInTheDocument();
  await act(async () => { refreshDetail.resolve(Response.json(claimed)); });
  const refreshed = within(await screen.findByRole('dialog', { name: receipt.bank_transaction_no }));
  expect(await refreshed.findByText('已认领')).toBeVisible();
  expect(await refreshed.findByText('原单-乙')).toBeVisible();
  expect(screen.getByRole('row', { name: /TEST-BANK-01.*已认领/ })).toBeVisible();
  expect(count(receipts)).toBe(2);
  expect(count(detail)).toBe(2);
  expect(count(claims)).toBe(1);
  expect(count(readback)).toBe(1);
  expect(count(claims, 'POST')).toBe(1);
});

test('读回失败和身份、状态错配均不确认成功，重试只 GET 且显示实读金额', async () => {
  const responses = [
    Response.json({ detail: '未找到可访问的认领' }, { status: 404 }),
    Response.json({ receipt: { ...claimed, id: 2 }, claim }),
    Response.json({ receipt: claimed, claim: { ...claim, receipt_id: 2 } }),
    Response.json({ receipt: claimed, claim: { ...claim, id: 12 } }),
    Response.json({ receipt, claim }),
    Response.json({
      receipt: { ...claimed, claimed_amount: '450000.00', unallocated_amount: '50000.00' },
      claim: { ...claim, allocations: [claim.allocations[0], { ...claim.allocations[1], amount: '150000.00' }] },
    }),
  ];
  const count = renderLedger((url, method) => {
    if (url === claims && method === 'POST') {
      return Response.json({ id: claim.id, receipt_id: receipt.id }, { status: 201 });
    }
    if (url === readback) return responses.shift();
  });

  const { user, drawer } = await submitClaim();
  for (let reads = 1; reads <= 5; reads++) {
    const retry = await drawer.findByRole('button', { name: '重读认领回执' });
    await waitFor(() => expect(retry).toBeEnabled());
    expect(await drawer.findByText('认领已提交，回执读取失败')).toBeVisible();
    expect(drawer.queryByText('核平成功')).not.toBeInTheDocument();
    expect(drawer.queryByText('已保存的书面委托')).not.toBeInTheDocument();
    expect(drawer.queryByRole('button', { name: '提交拆单认领' })).not.toBeInTheDocument();
    expect(count(readback)).toBe(reads);
    await user.click(retry);
  }
  expect(await drawer.findByText('已认领，尚有未分摊余额')).toBeVisible();
  expect(drawer.getByText('¥450,000.00')).toBeVisible();
  expect(drawer.getByText('¥50,000.00')).toBeVisible();
  expect(drawer.getByText('原单-甲')).toBeVisible();
  expect(drawer.getByRole('row', { name: /TEST-HT-B.*150,000.00.*原单-乙/ })).toBeVisible();
  expect(count(claims, 'POST')).toBe(1);
  expect(count(detail)).toBe(1);
  expect(count(claims)).toBe(0);
  expect(count(readback)).toBe(6);
  expect(count(receipts)).toBe(1);
});

test('认领冲突呈现服务端的 409 且不发出回读', async () => {
  const count = renderLedger((url, method) => {
    if (url === claims && method === 'POST') {
      return Response.json({ detail: '这笔银行流水已被认领' }, { status: 409 });
    }
  });

  const { drawer } = await submitClaim();
  const conflict = await drawer.findByRole('alert');
  expect(conflict).toHaveTextContent('这笔银行流水已被认领');
  expect(conflict).toHaveAttribute('data-otc-result', 'conflict');
  expect(drawer.queryByText('核平成功')).not.toBeInTheDocument();
  expect(count(claims)).toBe(0);
  expect(count(readback)).toBe(0);
  expect(count(receipts)).toBe(1);
  expect(count(claims, 'POST')).toBe(1);
});

test('财务合同选中后不重查空关键词，下次打开仍能搜索', async () => {
  const terms: string[] = [];
  renderLedger((url) => {
    if (!url.startsWith(contractLookup)) return;
    const term = decodeURIComponent(url.slice(contractLookup.length));
    terms.push(term);
    return Response.json(contracts.filter((contract) => term && contract.contract_no === term));
  });
  const { user, drawer } = await openClaim();
  const picker = drawer.getByRole('combobox', { name: '合同 1' });
  await user.click(picker);
  await user.type(picker, 'TEST-HT-A');
  await user.click(await screen.findByRole('option', { name: /TEST-HT-A/ }));
  // 等待已关闭选择器的 180ms 搜索防抖窗口。
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 210)); });
  expect(terms).toEqual(['', 'TEST-HT-A']);

  await user.click(picker);
  await user.type(picker, 'TEST-HT-B');
  expect(await screen.findByRole('option', { name: /TEST-HT-B/ })).toBeVisible();
});
