import { act, fireEvent, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { ApiError, type Api } from '../../../lib/api';
import { BrowserSearchProvider } from '../../../lib/use-optional-search';
import { WorkbenchTheme } from '../../../theme/WorkbenchTheme';
import type { ContractRecord } from '../../knowledge/contracts/api';
import type { LibraryTransfer } from '../../knowledge/library/api';
import { PlaybookPage } from './PlaybookPage';
import type { AnalysisRun } from './api';

// 在本文件的交互开始前完成真实分析结果模块的首次转换。
await import('./AnalysisResultView');

const emptyChart = { title: '核对趋势', unit: '件', categories: [], series: [] };
const result: AnalysisRun = {
  analysis_id: 17, scene: 'fulfillment', business_date: '2026-12-10',
  generated_at: '2026-12-11T00:00:00Z', data_updated_at: null, mapping_version_id: 1,
  ruling_version_id: 2, ruling_method: 'signed_quantity', batch_ids: [], source_systems: [],
  metrics: {}, metric_definitions: {}, checks: [], chart: emptyChart, trend: emptyChart,
  warnings: [], limitations: [], narrative: '本次场景包含两条订单。',
  evidence_notice: null, attribution: { row_index: 0, reason: '服务端默认归因', evidence_indices: [0] },
  rows: [
    { number: '0007', category: '已确认延期', facts: { '待发量': '30' } },
    { number: '0007+&', category: '缺签收凭据', facts: { '待发量': '9' } },
  ],
  evidence: [
    { kind: 'raw', label: '销售订单', raw_doc_no: 'FIRST', business_no: '0007', batch_id: 1, source_system: 'ERP', fact_row_index: 0 },
    { kind: 'raw', label: '销售订单', raw_doc_no: 'TARGET', business_no: '0007+&', batch_id: 1, source_system: 'ERP', fact_row_index: 1 },
  ],
};

type RequestOptions = Parameters<Api>[1];
type ContractPage = (path: string, options: RequestOptions) => ContractRecord[] | Promise<ContractRecord[]>;

function open(
  run: AnalysisRun | ApiError, target: string, contract = false, recordId?: string,
  records?: ContractRecord[] | ApiError | ContractPage, { signal }: { signal?: AbortSignal } = {},
) {
  const api = vi.fn(async (path: string, options?: RequestOptions) => {
    if (path === '/analysis/otc/runs') {
      if (run instanceof ApiError) throw run;
      return run;
    }
    if (path === '/analysis/reports') return { id: 208 };
    if (path.startsWith('/knowledge/contracts?') && records) {
      if (records instanceof ApiError) throw records;
      if (typeof records === 'function') return records(path, options);
      const id = new URLSearchParams(path.split('?')[1]).get('record_id');
      const selected = id === null ? records : records.filter((record) => record.id === id)
        .map((record) => receiptRow(record, records));
      return contractPage(selected, options, selected.length);
    }
    return [];
  });
  const query = new URLSearchParams({ [contract ? 'contract_no' : 'sales_order_no']: target });
  if (recordId) query.set('record_id', recordId);
  render(<MemoryRouter initialEntries={['/analysis/otc?' + query]}><BrowserSearchProvider><WorkbenchTheme>
    <PlaybookPage api={api as Api} signal={signal} transfer={{} as LibraryTransfer} available canRead canReadReceivables canSave
      workspaceId={9} canVerifyContracts={Boolean(records)}
      configure={{ ruling: { to: '/data/metrics', label: '配置指标口径裁决' } }} />
  </WorkbenchTheme></BrowserSearchProvider></MemoryRouter>);
  return api;
}

test('精确定位订单事实与该行依据，保存后带真实报告 ID', async () => {
  const api = open(result, '0007+&');
  const user = userEvent.setup();
  await user.click(screen.getByRole('button', { name: '运行分析' }));
  const target = within(await screen.findByRole('region', { name: '所选订单 0007+&' }));
  expect(target.getByText('9')).toBeVisible();
  expect(target.queryByText('服务端默认归因')).not.toBeInTheDocument();
  await user.click(target.getByRole('button', { name: /TARGET/ }));
  const evidence = within(await screen.findByRole('dialog', { name: '原始依据' }));
  expect(evidence.getByText('TARGET')).toBeVisible();
  expect(evidence.queryByText('FIRST')).not.toBeInTheDocument();
  await user.click(evidence.getByRole('button', { name: '关闭依据' }));
  await user.click(screen.getByRole('button', { name: '保存报告' }));
  const form = within(await screen.findByRole('dialog', { name: '保存分析报告' }));
  await user.type(form.getByRole('textbox', { name: '报告名称' }), '跟进 0007+&');
  await user.click(form.getByRole('button', { name: '保存' }));
  expect(await screen.findByRole('link', { name: '前往报告库查看/分享' })).toHaveAttribute('href', '/analysis/reports?report_id=208&workspace=9');
  expect(api).toHaveBeenNthCalledWith(2, '/analysis/reports', expect.objectContaining({
    body: { analysis_id: 17, title: '跟进 0007+&' },
  }));
});

test('合同深链运行回款场景，按编号定位有权的合同事实和人工说明', async () => {
  const receivables: AnalysisRun = {
    ...result, scene: 'receivables', attribution: null,
    rows: [{ number: '0005+&', category: '资料不足·待补依据', facts: { '未收金额': '175.01' } }],
    evidence: [{ kind: 'settlement', revision_id: 58, record_id: 'opaque-record', contract_no: '0005+&',
      version: 1, username: '财务专员', created_at: result.generated_at, explanation: '已按原始回单核对金额。' }],
  };
  const api = open(receivables, '0005+&', true, 'opaque-record');
  const user = userEvent.setup();
  await user.click(screen.getByRole('button', { name: '运行分析' }));
  expect(api).toHaveBeenCalledWith('/analysis/otc/runs', expect.objectContaining({
    body: { scene: 'receivables', business_date: expect.stringMatching(/^\d{4}-\d{2}-\d{2}$/) },
  }));
  const target = within(await screen.findByRole('region', { name: '所选合同 0005+&' }));
  expect(target.getByText('175.01')).toBeVisible();
  await user.click(target.getByRole('button', { name: '人工补录说明' }));
  const evidence = within(await screen.findByRole('dialog', { name: '原始依据' }));
  expect(evidence.getByText('已按原始回单核对金额。')).toBeVisible();
});

test('历史业务日只剩另一份同号合同时不把该事实认作指定台账记录', async () => {
  const historic: AnalysisRun = {
    ...result, scene: 'receivables', business_date: '2026-11-30', attribution: null,
    rows: [{ number: '0005+&', category: '已确认逾期', facts: { '未收金额': '73.01' } }],
    evidence: [{ kind: 'settlement', revision_id: 59, record_id: 'older-record', contract_no: '0005+&',
      version: 1, username: '财务专员', created_at: '2026-11-20T00:00:00Z', explanation: '旧合同的依据。' }],
  };
  const api = open(historic, '0005+&', true, 'newer-record');
  fireEvent.change(screen.getByLabelText('业务日期'), { target: { value: '2026-11-30' } });
  await userEvent.setup().click(screen.getByRole('button', { name: '运行分析' }));
  const target = within(await screen.findByRole('region', { name: '所选合同 0005+&' }));
  expect(target.getByText('当前业务日及权限范围内无法核实所选合同的事实。')).toBeVisible();
  expect(target.queryByRole('button', { name: '人工补录说明' })).not.toBeInTheDocument();
  expect(screen.getByText('73.01')).toBeVisible();
  expect(api).toHaveBeenCalledWith('/analysis/otc/runs', expect.objectContaining({
    body: { scene: 'receivables', business_date: '2026-11-30' },
  }));
});

const contractRows: ContractRecord[] = [
  { id: 'older-record', contract_no: '0005+&', signed_date: '2026-10-14', customer_name: null,
    source_batch_id: 10, source_record_no: 'SRC-5', documents: [] },
  { id: 'newer-record', contract_no: '0005+&', signed_date: '2026-12-10', customer_name: null,
    source_batch_id: 20, source_record_no: 'SRC-5', documents: [] },
];

const sameNumberResult: AnalysisRun = {
  ...result, scene: 'receivables', attribution: null,
  rows: [
    { number: '0005+&', category: '资料不足·待补依据', facts: { '合同台账金额': '73.01' } },
    { number: '0005+&', category: '资料不足·待补依据', facts: { '合同台账金额': '175.01' } },
  ],
  evidence: [
    { kind: 'raw', label: '合同台账', raw_doc_no: 'SRC-5', business_no: '0005+&', batch_id: 10, source_system: 'ERP', fact_row_index: 0 },
    { kind: 'raw', label: '合同台账', raw_doc_no: 'SRC-5', business_no: '0005+&', batch_id: 20, source_system: 'ERP', fact_row_index: 1 },
  ],
};

const firstContractPage = '/knowledge/contracts?contract_no=0005%2B%26&limit=200';
const nextContractPage = firstContractPage + '&offset=200';
const exactContractPath = '/knowledge/contracts?contract_no=0005%2B%26&record_id=newer-record&analysis_receipt=true';
const latestMappingPath = '/ontology/mappings/versions?limit=1';
const contractTarget = { name: '所选合同 0005+&' };
const cannotVerifyContract = '当前业务日及权限范围内无法核实所选合同的事实。';

function sameNumberLedger(total: number, targetOffset: number, target = contractRows[1]) {
  const records = [contractRows[0], ...Array.from({ length: total - 2 }, (_, index) => ({
    ...contractRows[0], id: `filler-${index}`, source_record_no: `FILLER-${index}`,
  }))];
  records.splice(targetOffset, 0, target);
  return records;
}

function contractPage(records: ContractRecord[], options: RequestOptions, total: number) {
  options?.headers?.(new Headers({ 'X-Total-Count': String(total) }));
  return records;
}

const fixtureBinding = (id: number) => ({ evidence_id: id, binding: id.toString(16).padStart(64, '0') });

function receiptRow(record: ContractRecord, group: ContractRecord[], mappingVersion = 1): ContractRecord {
  return {
    ...record, documents: [],
    analysis_receipt: { mapping_version_id: mappingVersion, references: group.flatMap((owner) =>
      owner.documents.map(({ id }) => ({
        document_id: id, record_id: String(owner.id), document_version: '1', evidence_bindings: [fixtureBinding(id)],
      }))) },
  };
}

function pagedLedger(rows: ContractRecord[], mappingVersion = 1): ContractPage {
  return (path, options) => {
    const id = new URLSearchParams(path.split('?')[1]).get('record_id');
    if (id !== null) {
      expect(new URLSearchParams(path.split('?')[1]).get('analysis_receipt')).toBe('true');
      const selected = rows.filter((record) => record.id === id).map((record) => receiptRow(record, rows, mappingVersion));
      return contractPage(selected, options, selected.length);
    }
    expect([firstContractPage, nextContractPage]).toContain(path);
    const offset = path === nextContractPage ? 200 : 0;
    return contractPage(rows.slice(offset, offset + 200), options, rows.length);
  };
}

function withExactSupplement(): AnalysisRun {
  return { ...sameNumberResult, rows: [sameNumberResult.rows[1]], evidence: [{
    kind: 'settlement', revision_id: 61, record_id: 'newer-record', contract_no: '0005+&', version: 1,
    username: '财务专员', created_at: result.generated_at, explanation: '本记录已核对回单。',
  }] };
}

test.each([
  { total: 200, targetOffset: 0 }, { total: 200, targetOffset: 199 },
  { total: 201, targetOffset: 0 }, { total: 201, targetOffset: 200 },
])('同号台账 $total 条，位置 $targetOffset 的记录须查清全部有权页后精确归因', async ({ total, targetOffset }) => {
  const api = open(sameNumberResult, '0005+&', true, 'newer-record', pagedLedger(sameNumberLedger(total, targetOffset)));
  const user = userEvent.setup();
  await user.click(screen.getByRole('button', { name: '运行分析' }));
  const target = within(await screen.findByRole('region', contractTarget));
  expect(target.getByText('175.01')).toBeVisible();
  expect(target.queryByText('73.01')).not.toBeInTheDocument();
  await user.click(target.getByRole('button', { name: '合同台账 · SRC-5' }));
  const evidence = within(await screen.findByRole('dialog', { name: '原始依据' }));
  expect(evidence.getByText('SRC-5')).toBeVisible();
  const contractRequests = api.mock.calls.filter(([path]) => path.startsWith('/knowledge/contracts?'));
  expect(contractRequests.map(([path]) => path)).toEqual(total === 200
    ? [firstContractPage, exactContractPath] : [firstContractPage, nextContractPage, exactContractPath]);
  const signal = contractRequests[0][1]?.signal;
  expect(signal).toBeInstanceOf(AbortSignal);
  expect(contractRequests.every(([, options]) => options?.signal === signal)).toBe(true);
  expect(api).not.toHaveBeenCalledWith(latestMappingPath, expect.anything());
});

const contractDocuments = [{ id: 51, filename: '读取权限会变化.pdf' }, { id: 52, filename: '仍可读取的合同依据.pdf' }];
const siblingDocument = { id: 53, filename: '同号另一份合同的依据.pdf' };
const runWithDocuments: AnalysisRun = {
  ...sameNumberResult,
  contract_evidence_basis: [...contractDocuments, siblingDocument].map(({ id }) => fixtureBinding(id)),
  attribution: { row_index: 1, reason: '合同台账与依据', evidence_indices: [2, 1, 3] },
  evidence: [...sameNumberResult.evidence, ...[...contractDocuments, siblingDocument].map(({ id, filename }, index) => ({
    kind: 'document' as const, document_id: id, evidence_id: id, filename, document_version: '1',
    contract_no: '0005+&', label: `合同第 ${index + 1} 份凭据`, page_no: 1,
    bbox: [0, 0, 1, 1] as [number, number, number, number], text: '合同依据内容',
  }))],
};

function ledgerWithEvidence(record: ContractRecord) {
  const ledger = sameNumberLedger(201, 0, record);
  ledger[200] = { ...ledger[200], documents: [siblingDocument] };
  return ledger;
}

test.each([0, 201])('末次核准前撤回另一合同原件时无需重复精读，所选位置 %s', async (position) => {
  const record = { ...contractRows[1], documents: contractDocuments };
  const ledger = sameNumberLedger(202, position, record);
  const siblingPosition = position === 0 ? 201 : 0;
  const sibling = { ...ledger[siblingPosition], documents: [siblingDocument] };
  ledger[siblingPosition] = sibling;
  const pages = pagedLedger(ledger);
  const run = { ...runWithDocuments, attribution: { row_index: 0, reason: '另一合同依据', evidence_indices: [4, 0] } };
  let revoked = false;
  const api = open(run, record.contract_no, true, String(record.id), (path, options) => {
    const query = new URLSearchParams(path.split('?')[1]);
    if (query.get('record_id') === String(sibling.id)) return pages(path, options);
    if (query.get('record_id') !== record.id) return pages(path, options);
    revoked = true;
    return contractPage([{
      ...record, analysis_receipt: {
        mapping_version_id: 1,
        references: contractDocuments.map(({ id }) => ({
          document_id: id, record_id: String(record.id), document_version: '1',
          evidence_bindings: [fixtureBinding(id)],
        })),
      },
    }], options, 1);
  });
  await userEvent.setup().click(screen.getByRole('button', { name: '运行分析' }));
  const target = within(await screen.findByRole('region', contractTarget));
  expect(revoked).toBe(true);
  expect(target.getByText('175.01')).toBeVisible();
  expect(target.getByRole('button', { name: contractDocuments[1].filename })).toBeVisible();
  expect(screen.queryByRole('button', { name: siblingDocument.filename })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: '核对合同依据 · 合同第 3 份凭据' })).not.toBeInTheDocument();
  expect(api.mock.calls.filter(([path]) => path.startsWith('/knowledge/contracts?'))
    .map(([path]) => path)).toEqual([firstContractPage, nextContractPage, exactContractPath]);
});

test('末次回执使用只改回款的新映射时撤下旧金额的精确归因', async () => {
  const record = { ...contractRows[1], documents: contractDocuments };
  const pages = pagedLedger(ledgerWithEvidence(record));
  const api = open(runWithDocuments, record.contract_no, true, String(record.id), (path, options) => {
    if (new URLSearchParams(path.split('?')[1]).get('record_id') !== record.id) return pages(path, options);
    return contractPage([{
      ...record, analysis_receipt: { mapping_version_id: 2, references: [] },
    }], options, 1);
  });
  await userEvent.setup().click(screen.getByRole('button', { name: '运行分析' }));
  const target = within(await screen.findByRole('region', contractTarget));
  expect(target.getByText(cannotVerifyContract)).toBeVisible();
  expect(target.queryByText('175.01')).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: contractDocuments[1].filename })).not.toBeInTheDocument();
  expect(api.mock.calls.some(([path]) => path === latestMappingPath)).toBe(false);
});

test('回执只保留同记录且与快照版次一致的原件标识', async () => {
  const record = { ...contractRows[1], documents: contractDocuments };
  const ledger = ledgerWithEvidence(record);
  const pages = pagedLedger(ledger);
  open(runWithDocuments, record.contract_no, true, String(record.id), (path, options) => {
    if (path !== exactContractPath) return pages(path, options);
    return contractPage([{
      ...record, documents: [], analysis_receipt: {
        mapping_version_id: 1,
        references: [
          { document_id: contractDocuments[0].id, record_id: String(record.id), document_version: '2',
            evidence_bindings: [fixtureBinding(contractDocuments[0].id)] },
          { document_id: contractDocuments[1].id, record_id: String(record.id), document_version: '1',
            evidence_bindings: [fixtureBinding(contractDocuments[1].id)] },
          { document_id: siblingDocument.id, record_id: String(record.id), document_version: '1',
            evidence_bindings: [fixtureBinding(siblingDocument.id)] },
        ],
      },
    }], options, 1);
  });
  await userEvent.setup().click(screen.getByRole('button', { name: '运行分析' }));
  const target = within(await screen.findByRole('region', contractTarget));
  expect(target.getByRole('button', { name: contractDocuments[1].filename })).toBeVisible();
  expect(screen.getByRole('button', { name: '核对合同依据 · 合同第 2 份凭据' })).toBeVisible();
  expect(screen.queryAllByText(contractDocuments[0].filename)).toHaveLength(0);
  expect(screen.queryAllByText(siblingDocument.filename)).toHaveLength(0);
});

test.each([false, true])('第 2 页仍有权时按精确回执交付首页合同依据（撤销一份资料读权：%s）', async (revoke) => {
  const record = { ...contractRows[1], documents: contractDocuments };
  const ledger = ledgerWithEvidence(record);
  const pages = pagedLedger(ledger);
  let readable = contractDocuments;
  let release: () => void = () => { throw new Error('第二页未开始'); };
  const api = open(runWithDocuments, '0005+&', true, 'newer-record', (path, options) => {
    if (path === exactContractPath) {
      const current = ledger.map((row) => row === record ? { ...row, documents: readable } : row);
      return contractPage([receiptRow(record, current)], options, 1);
    }
    if (path !== nextContractPage) return pages(path, options);
    return new Promise((resolve) => {
      release = () => resolve(pages(path, options));
    });
  });
  await userEvent.setup().click(screen.getByRole('button', { name: '运行分析' }));
  expect(api).toHaveBeenCalledWith(nextContractPage, expect.any(Object));
  expect(screen.queryByRole('region', contractTarget)).not.toBeInTheDocument();
  await act(async () => {
    if (revoke) readable = contractDocuments.slice(1);
    release();
  });
  const target = within(await screen.findByRole('region', contractTarget));
  expect(target.getByText('175.01')).toBeVisible();
  expect(target.getByRole('button', { name: '合同台账 · SRC-5' })).toBeVisible();
  expect(target.getByRole('button', { name: contractDocuments[1].filename })).toBeVisible();
  expect(screen.getByRole('button', { name: siblingDocument.filename })).toBeVisible();
  expect(target.queryByRole('button', { name: siblingDocument.filename })).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: '核对合同依据 · 合同第 2 份凭据' })).toBeVisible();
  expect(screen.queryByRole('button', { name: '核对合同依据 · 合同第 3 份凭据' })).not.toBeInTheDocument();
  if (revoke) {
    expect(screen.queryAllByText(contractDocuments[0].filename)).toHaveLength(0);
    expect(screen.queryByRole('button', { name: '核对合同依据 · 合同第 1 份凭据' })).not.toBeInTheDocument();
  } else {
    expect(target.getByRole('button', { name: contractDocuments[0].filename })).toBeVisible();
    expect(screen.getByRole('button', { name: '核对合同依据 · 合同第 1 份凭据' })).toBeVisible();
  }
  expect(api.mock.calls.map(([path]) => path)).toEqual([
    '/analysis/otc/runs', firstContractPage, nextContractPage, exactContractPath,
  ]);
  const signal = api.mock.calls[0][1]?.signal;
  expect(signal).toBeInstanceOf(AbortSignal);
  expect(api.mock.calls.every(([, options]) => options?.signal === signal)).toBe(true);
});

test('选第二页合同时同样撤下首页另一合同的旧依据，保留目标有权依据', async () => {
  const sibling = { ...contractRows[0], documents: [siblingDocument] };
  const ledger = sameNumberLedger(201, 200, { ...contractRows[1], documents: contractDocuments });
  ledger[0] = sibling;
  const pages = pagedLedger(ledger);
  const run = { ...runWithDocuments, attribution: { row_index: 0, reason: '首页合同依据', evidence_indices: [4, 0] } };
  let revoked = false;
  let release: () => void = () => { throw new Error('第二页未开始'); };
  const api = open(run, '0005+&', true, 'newer-record', (path, options) => {
    if (path === exactContractPath && revoked) {
      const current = ledger.map((row) => row === sibling ? { ...sibling, documents: [] } : row);
      return contractPage([receiptRow(ledger[200], current)], options, 1);
    }
    if (path !== nextContractPage) return pages(path, options);
    return new Promise((resolve) => {
      release = () => resolve(pages(path, options));
    });
  });
  await userEvent.setup().click(screen.getByRole('button', { name: '运行分析' }));
  expect(api).toHaveBeenCalledWith(nextContractPage, expect.any(Object));
  expect(screen.queryByRole('region', contractTarget)).not.toBeInTheDocument();
  await act(async () => {
    revoked = true;
    release();
  });
  const target = within(await screen.findByRole('region', contractTarget));
  expect(target.getByText('175.01')).toBeVisible();
  expect(target.getByRole('button', { name: contractDocuments[0].filename })).toBeVisible();
  expect(target.getByRole('button', { name: contractDocuments[1].filename })).toBeVisible();
  expect(screen.queryAllByText(siblingDocument.filename)).toHaveLength(0);
  expect(screen.queryByRole('button', { name: '核对合同依据 · 合同第 3 份凭据' })).not.toBeInTheDocument();
  expect(api.mock.calls.map(([path]) => path)).toEqual([
    '/analysis/otc/runs', firstContractPage, nextContractPage, exactContractPath,
  ]);
});

test.each(['失权', '不再有记录', '记录身份改变', '记录来源改变', '签约日改变', '精读总数异常', '缺少核准信息', '引用身份重复'])(
  '最终精确回执%s时拒绝使用旧目标及同号依据', async (problem) => {
    const record = { ...contractRows[1], documents: contractDocuments };
    const ledger = ledgerWithEvidence(record);
    const pages = pagedLedger(ledger);
    open(runWithDocuments, '0005+&', true, 'newer-record', (path, options) => {
      if (path !== exactContractPath) return pages(path, options);
      if (problem === '失权') throw new ApiError(403, '合同台账权限已收回');
      if (problem === '不再有记录') return contractPage([], options, 0);
      const valid = receiptRow(record, ledger);
      if (problem === '记录身份改变') return contractPage([{ ...valid, id: 'another-record' }], options, 1);
      if (problem === '记录来源改变') return contractPage([{ ...valid, source_batch_id: 10 }], options, 1);
      if (problem === '签约日改变') return contractPage([{ ...valid, signed_business_date: '2026-12-11' }], options, 1);
      if (problem === '精读总数异常') return contractPage([valid], options, 2);
      if (problem === '缺少核准信息') return contractPage([record], options, 1);
      valid.analysis_receipt?.references.push({ document_id: 51, record_id: 'filler-198', document_version: '1' });
      return contractPage([valid], options, 1);
    });
    await userEvent.setup().click(screen.getByRole('button', { name: '运行分析' }));
    const target = within(await screen.findByRole('region', contractTarget));
    expect(target.getByText(cannotVerifyContract)).toBeVisible();
    expect(screen.queryAllByText(contractDocuments[0].filename)).toHaveLength(0);
    expect(screen.queryAllByText(contractDocuments[1].filename)).toHaveLength(0);
    expect(screen.queryAllByText(siblingDocument.filename)).toHaveLength(0);
    expect(screen.queryByRole('button', { name: '核对合同依据 · 合同第 3 份凭据' })).not.toBeInTheDocument();
  },
);

test('合同精读遇到登录失效时终止交付', async () => {
  const record = { ...contractRows[1], documents: contractDocuments };
  const pages = pagedLedger(ledgerWithEvidence(record));
  open(runWithDocuments, '0005+&', true, 'newer-record', (path, options) => {
    if (path === exactContractPath) throw new ApiError(401, '当前登录已失效');
    return pages(path, options);
  });
  await userEvent.setup().click(screen.getByRole('button', { name: '运行分析' }));
  expect(await screen.findByText('当前登录已失效')).toBeVisible();
  expect(screen.queryByRole('region', contractTarget)).not.toBeInTheDocument();
  expect(screen.queryByRole('heading', { name: '合同执行与逾期回款归因' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: /核对合同依据/ })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: '保存报告' })).not.toBeInTheDocument();
});

test.each(['改绑', '换正式依据', '旧快照', '重复依据身份'])(
  '分析生成后、台账首页前%s时，不交付原依据且保留同号有权事实', async (change) => {
    const [moved, unchanged] = contractDocuments;
    const record = { ...contractRows[1], documents: change === '改绑' ? [moved, unchanged, siblingDocument] : contractDocuments };
    const sibling = { ...contractRows[0], documents: change === '改绑' ? [] : [siblingDocument] };
    const run = {
      ...runWithDocuments,
      attribution: { row_index: 0, reason: '同号第一份合同的归因', evidence_indices: [4, 0] },
      contract_evidence_basis: [
        { evidence_id: moved.id, binding: 'a'.repeat(64) },
        { evidence_id: unchanged.id, binding: 'b'.repeat(64) },
        ...(change === '旧快照' ? [] : [{ evidence_id: siblingDocument.id, binding: 'c'.repeat(64) }]),
      ],
    };
    if (change === '重复依据身份') run.contract_evidence_basis.push({
      evidence_id: siblingDocument.id, binding: 'd'.repeat(64),
    });
    open(run, record.contract_no, true, String(record.id), (path, options) => {
      if (path !== exactContractPath) return contractPage([record, sibling], options, 2);
      const current = receiptRow(record, [record, sibling]);
      if (!current.analysis_receipt) throw new Error('应有回执');
      current.analysis_receipt.references = current.analysis_receipt.references.map((entry) => ({
        ...entry, evidence_bindings: entry.document_id === siblingDocument.id
          ? [{ evidence_id: change === '换正式依据' ? 99 : siblingDocument.id,
            binding: (change === '改绑' ? 'd' : 'c').repeat(64) }]
          : run.contract_evidence_basis.filter(({ evidence_id }) => evidence_id === entry.document_id),
      }));
      return contractPage([current], options, 1);
    });
    await userEvent.setup().click(screen.getByRole('button', { name: '运行分析' }));
    const target = within(await screen.findByRole('region', contractTarget));
    expect(target.getByText('175.01')).toBeVisible();
    expect(target.getByRole('button', { name: unchanged.filename })).toBeVisible();
    expect(target.queryByRole('button', { name: siblingDocument.filename })).not.toBeInTheDocument();
    expect(screen.queryAllByText(siblingDocument.filename)).toHaveLength(0);
    expect(screen.queryByRole('button', { name: '核对合同依据 · 合同第 3 份凭据' })).not.toBeInTheDocument();
  },
);

test('无台账查询权限时沿用场景服务返回的有权依据', async () => {
  const api = open(runWithDocuments, '0005+&', true, 'newer-record');
  await userEvent.setup().click(screen.getByRole('button', { name: '运行分析' }));
  expect(await screen.findByRole('button', { name: contractDocuments[1].filename })).toBeVisible();
  expect(api.mock.calls.some(([path]) => path.startsWith('/knowledge/contracts?'))).toBe(false);
});

test('精读在途取消后迟到回执不能交付分析及依据', async () => {
  const controller = new AbortController();
  const record = { ...contractRows[1], documents: contractDocuments };
  const ledger = ledgerWithEvidence(record);
  const pages = pagedLedger(ledger);
  let release: (() => void) | undefined;
  const api = open(runWithDocuments, '0005+&', true, 'newer-record', (path, options) => {
    if (path !== exactContractPath) return pages(path, options);
    return new Promise((resolve) => {
      release = () => resolve(contractPage([receiptRow(record, ledger)], options, 1));
    });
  }, { signal: controller.signal });
  await userEvent.setup().click(screen.getByRole('button', { name: '运行分析' }));
  const exact = api.mock.calls.find(([path]) => path === exactContractPath);
  expect(exact?.[1]?.signal?.aborted).toBe(false);
  await act(async () => {
    controller.abort();
    release?.();
  });
  expect(exact?.[1]?.signal?.aborted).toBe(true);
  expect(screen.queryByRole('region', contractTarget)).not.toBeInTheDocument();
  expect(screen.queryAllByText(contractDocuments[0].filename)).toHaveLength(0);
});

test.each(['重复来源', '断页', '重复页', '总数变化', '撤回台账权限'])('后页出现%s时保守拒绝精确归因', async (problem) => {
  const ledger = sameNumberLedger(201, 0);
  const pages: ContractPage = (path, options) => {
    if (path === firstContractPage) return contractPage(ledger.slice(0, 200), options, 201);
    expect(path).toBe(nextContractPage);
    if (problem === '重复来源') return contractPage([{ ...contractRows[1], id: 'same-source-other-id' }], options, 201);
    if (problem === '断页') return contractPage([], options, 201);
    if (problem === '重复页') return contractPage(ledger.slice(0, 1), options, 201);
    if (problem === '总数变化') {
      return contractPage([...ledger.slice(200), { ...contractRows[0], id: 'newly-visible' }], options, 202);
    }
    throw new ApiError(403, '合同台账权限已收回');
  };
  const api = open(withExactSupplement(), '0005+&', true, 'newer-record', pages);
  await userEvent.setup().click(screen.getByRole('button', { name: '运行分析' }));
  const target = within(await screen.findByRole('region', contractTarget));
  expect(target.getByText(cannotVerifyContract)).toBeVisible();
  expect(target.queryByRole('button', { name: '人工补录说明' })).not.toBeInTheDocument();
  expect(api).toHaveBeenCalledWith(nextContractPage, expect.objectContaining({ signal: expect.any(AbortSignal) }));
});

test('后页登录失效时不回退到已经读到的合同或人工依据', async () => {
  const ledger = sameNumberLedger(201, 0);
  const api = open(withExactSupplement(), '0005+&', true, 'newer-record', (path, options) => {
    if (path === firstContractPage) return contractPage(ledger.slice(0, 200), options, 201);
    expect(path).toBe(nextContractPage);
    throw new ApiError(401, '当前登录已失效');
  });
  await userEvent.setup().click(screen.getByRole('button', { name: '运行分析' }));
  expect(await screen.findByText('当前登录已失效')).toBeVisible();
  expect(screen.queryByRole('region', contractTarget)).not.toBeInTheDocument();
  expect(api).not.toHaveBeenCalledWith('/ontology/mappings/versions?limit=1', expect.anything());
});

test.each(['映射已变化', '同来源指向两条事实', '权威签约日超过业务日', '权威日缺失但独立补录精确'])('后页所选记录核对%s', async (scenario) => {
  const supplement = scenario === '权威日缺失但独立补录精确';
  let run = supplement ? withExactSupplement() : sameNumberResult;
  if (scenario === '同来源指向两条事实') {
    const item = sameNumberResult.evidence[1];
    if (item.kind !== 'raw') throw new Error('夹具缺少合同台账来源');
    run = { ...run, evidence: [...run.evidence, { ...item, fact_row_index: 0 }] };
  }
  const record = { ...contractRows[1], signed_date: '2026-W50-4_16:00:00Z', signed_business_date:
    supplement ? null : scenario === '权威签约日超过业务日' ? '2026-12-11' : '2026-12-10' };
  open(run, '0005+&', true, 'newer-record',
    pagedLedger(sameNumberLedger(201, 200, record), scenario === '映射已变化' ? 2 : 1));
  await userEvent.setup().click(screen.getByRole('button', { name: '运行分析' }));
  const target = within(await screen.findByRole('region', contractTarget));
  expect(target.queryByRole('button', { name: '合同台账 · SRC-5' })).not.toBeInTheDocument();
  if (supplement) {
    expect(target.getByText('175.01')).toBeVisible();
    expect(target.getByText('签约日待核')).toBeVisible();
    expect(target.getByRole('button', { name: '人工补录说明' })).toBeVisible();
  } else {
    expect(target.getByText(cannotVerifyContract)).toBeVisible();
  }
});

test('核验后页时取消，迟到响应不触发最终核准或回填旧详情', async () => {
  const controller = new AbortController();
  const records = sameNumberLedger(201, 0);
  let release: () => void = () => { throw new Error('第二页未开始'); };
  const pages: ContractPage = (path, options) => {
    if (path === firstContractPage) return contractPage(records.slice(0, 200), options, 201);
    expect(path).toBe(nextContractPage);
    return new Promise((resolve) => {
      release = () => resolve(contractPage(records.slice(200), options, 201));
    });
  };
  const api = open(sameNumberResult, '0005+&', true, 'newer-record', pages, { signal: controller.signal });
  await userEvent.setup().click(screen.getByRole('button', { name: '运行分析' }));
  const nextRequest = api.mock.calls.find(([path]) => path === nextContractPage);
  expect(nextRequest?.[1]?.signal?.aborted).toBe(false);
  await act(async () => {
    controller.abort();
    release();
  });
  expect(nextRequest?.[1]?.signal?.aborted).toBe(true);
  expect(api).not.toHaveBeenCalledWith(exactContractPath, expect.anything());
  expect(screen.queryByRole('region', contractTarget)).not.toBeInTheDocument();
});

test('同号不同台账记录用精确记录与原单批次核对目标行', async () => {
  const api = open(sameNumberResult, '0005+&', true, 'newer-record', contractRows);
  await userEvent.setup().click(screen.getByRole('button', { name: '运行分析' }));
  const target = within(await screen.findByRole('region', { name: '所选合同 0005+&' }));
  expect(target.getByText('175.01')).toBeVisible();
  expect(target.queryByText('73.01')).not.toBeInTheDocument();
  expect(target.getByRole('button', { name: '合同台账 · SRC-5' })).toBeVisible();
  expect(api).toHaveBeenCalledWith('/knowledge/contracts?contract_no=0005%2B%26&limit=200', expect.any(Object));
});

test('多笔合同共享同一原单标识时列出候选并保留未核实提示', async () => {
  const records = [contractRows[0], { ...contractRows[1], source_batch_id: 10 }];
  open(sameNumberResult, '0005+&', true, 'newer-record', records);
  const user = userEvent.setup();
  await user.click(screen.getByRole('button', { name: '运行分析' }));
  const target = within(await screen.findByRole('region', { name: '所选合同 0005+&' }));
  expect(target.getByText('当前业务日及权限范围内无法核实所选合同的事实。')).toBeVisible();
  expect(target.queryByRole('button', { name: '合同台账 · SRC-5' })).not.toBeInTheDocument();
  await user.click(target.getByRole('button', { name: /第 1 条.*73.01/ }));
  expect(target.getByText('同号候选事实')).toBeVisible();
  expect(target.getByText('73.01')).toBeVisible();
});

test.each([
  { label: '纯日期', signed: '2026-12-10', resolved: true },
  { label: 'ISO 周日期', signed: '2026-W50-4', resolved: true },
  { label: '压缩 ISO 周日期带时区', signed: '2026W503T16:00:00Z', resolved: true },
  { label: 'ISO 周日期跨入次日', signed: '2026-W50-4T16:00:00Z', resolved: false },
  { label: '年份不存在的第 53 周', signed: '2025-W53-1', resolved: false },
  { label: '无时区日期时间', signed: '2026-12-10 23:59:00', resolved: true },
  { label: '东八区同日零点', signed: '2026-12-10T00:00:00+08:00', resolved: true },
  { label: 'UTC 前一日跨午夜', signed: '2026-12-09T16:00:00Z', resolved: true },
  { label: 'UTC 当日换算后仍同日', signed: '2026-12-10T15:59:59Z', resolved: true },
  { label: 'UTC 当日换算为次日', signed: '2026-12-10T16:00:00Z', resolved: false },
  { label: '带偏移的时间换算后仍为原业务日', signed: '2026-12-11T01:00:00+14:00', resolved: true },
  { label: '无效日历日期', signed: '2026-02-30T10:00:00+08:00', resolved: false },
  { label: '无效时间', signed: '2026-12-09T24:30:00+08:00', resolved: false },
  { label: '无效偏移', signed: '2026-12-09T23:59:00+08:72', resolved: false },
  { label: '空字符串不能作证', signed: '', resolved: false },
  { label: '缺少签约日但有精确落仓事实', signed: null, resolved: true },
])('签约日期按业务日核对 $label', async ({ signed, resolved }) => {
  const records = [contractRows[0], { ...contractRows[1], signed_date: signed }];
  open(sameNumberResult, '0005+&', true, 'newer-record', records);
  fireEvent.change(screen.getByLabelText('业务日期'), { target: { value: sameNumberResult.business_date } });
  await userEvent.setup().click(screen.getByRole('button', { name: '运行分析' }));
  const target = within(await screen.findByRole('region', { name: '所选合同 0005+&' }));
  if (resolved) {
    if (signed === null) expect(target.getByText('签约日待核')).toBeVisible();
    else expect(target.queryByText('签约日待核')).not.toBeInTheDocument();
    expect(target.getByText('175.01')).toBeVisible();
    expect(target.getByRole('button', { name: '合同台账 · SRC-5' })).toBeVisible();
    expect(target.queryByText('73.01')).not.toBeInTheDocument();
  } else {
    expect(target.getByText('当前业务日及权限范围内无法核实所选合同的事实。')).toBeVisible();
    expect(target.queryByRole('button', { name: '合同台账 · SRC-5' })).not.toBeInTheDocument();
  }
});

test('台账读取权限收回后不得用场景同号事实替代精确合同', async () => {
  const api = open(sameNumberResult, '0005+&', true, 'newer-record', new ApiError(403, '合同台账权限已收回'));
  await userEvent.setup().click(screen.getByRole('button', { name: '运行分析' }));
  const target = within(await screen.findByRole('region', { name: '所选合同 0005+&' }));
  expect(target.getByText('当前业务日及权限范围内无法核实所选合同的事实。')).toBeVisible();
  expect(target.queryByRole('button', { name: '合同台账 · SRC-5' })).not.toBeInTheDocument();
  expect(api).toHaveBeenCalledWith('/knowledge/contracts?contract_no=0005%2B%26&limit=200', expect.any(Object));
});

test.each([
  { label: '下划线原值', signed: '2026-12-10_10:00:00', day: '2026-12-10', expected: 'resolved' },
  { label: 'ISO 周日期原值', signed: '2026-W50-4_10:00:00', day: '2026-12-10', expected: 'resolved' },
  { label: '后端归一偏移', signed: '2026-12-09T23:59:00+08:72', day: '2026-12-09', expected: 'resolved' },
  { label: '亚秒边界内', signed: '2026-12-10T15:59:59.999999Z', day: '2026-12-10', expected: 'resolved' },
  { label: '亚秒偏移跨日', signed: '2026-12-10T16:00:00+00:00:00.500000', day: '2026-12-11', expected: 'rejected' },
  { label: '权威日优先于可解析的原日期', signed: '2026-12-09', day: '2026-12-11', expected: 'rejected' },
  { label: '历史日允许', signed: '2026-12-11', day: '2026-12-09', expected: 'resolved' },
  { label: '原签约日缺失但权威日明确', signed: null, day: '2026-12-10', expected: 'resolved' },
  { label: '显式空值不回退', signed: '2026-12-10', day: null, expected: 'pending' },
  { label: '缺签约日但有独立精确原单', signed: null, day: null, expected: 'pending' },
  { label: '权威日为空但有精确补录', signed: '2026-12-10', day: null, expected: 'pending', supplement: true },
  { label: '缺签约日和独立原单', signed: null, day: null, expected: 'rejected', noSource: true },
  { label: '权威日不存在', signed: '2026-12-10', day: '2026-02-30', expected: 'rejected' },
  { label: '权威日为零年', signed: '2026-12-10', day: '0000-12-10', expected: 'rejected' },
  { label: '权威日带时间', signed: '2026-12-10', day: '2026-12-10T00:00:00Z', expected: 'rejected' },
  { label: '权威日含尾部空白', signed: '2026-12-10', day: '2026-12-10\n', expected: 'rejected' },
])('优先核对合同台账的权威签约业务日 $label', async ({ signed, day, expected, noSource, supplement }) => {
  const record = { ...contractRows[1], signed_date: signed, signed_business_date: day };
  let run = sameNumberResult;
  if (noSource) run = { ...run, evidence: run.evidence.slice(0, 1) };
  if (supplement) run = { ...run, rows: [run.rows[1]], evidence: [{
    kind: 'settlement', revision_id: 60, record_id: String(record.id), contract_no: record.contract_no,
    version: 1, username: '财务专员', created_at: run.generated_at, explanation: '已按原始回单核实。',
  }] };
  open(run, '0005+&', true, 'newer-record', [contractRows[0], record]);
  fireEvent.change(screen.getByLabelText('业务日期'), { target: { value: run.business_date } });
  await userEvent.setup().click(screen.getByRole('button', { name: '运行分析' }));
  const target = within(await screen.findByRole('region', { name: '所选合同 0005+&' }));
  if (expected === 'rejected') {
    expect(target.getByText('当前业务日及权限范围内无法核实所选合同的事实。')).toBeVisible();
    expect(target.queryByRole('button', { name: '合同台账 · SRC-5' })).not.toBeInTheDocument();
  } else {
    expect(target.getByText('175.01')).toBeVisible();
    expect(target.getByRole('button', { name: supplement ? '人工补录说明' : '合同台账 · SRC-5' })).toBeVisible();
    expect(target.queryByText('73.01')).not.toBeInTheDocument();
    if (expected === 'pending') expect(target.getByText('签约日待核')).toBeVisible();
    else expect(target.queryByText('签约日待核')).not.toBeInTheDocument();
  }
});

test('业务日没有已确认口径时提供对应配置页入口', async () => {
  open(new ApiError(409, '所选业务日没有生效指标口径，请先确认口径'), '0007+&');
  await userEvent.setup().click(screen.getByRole('button', { name: '运行分析' }));
  expect(await screen.findByRole('link', { name: '配置指标口径裁决' })).toHaveAttribute('href', '/data/metrics');
  expect(screen.queryByRole('region', { name: '所选订单 0007+&' })).not.toBeInTheDocument();
});

test('同号多行时提示并由用户明确选择，各条依据归属独立', async () => {
  const repeated: AnalysisRun = { ...result, rows: [...result.rows, {
    number: '0007+&', category: '发收有差异', facts: { '待发量': '111' },
  }] };
  open(repeated, '0007+&');
  const user = userEvent.setup();
  await user.click(screen.getByRole('button', { name: '运行分析' }));
  const target = within(await screen.findByRole('region', { name: '所选订单 0007+&' }));
  expect(target.getByText(/同号.*多条/)).toBeVisible();
  expect(target.queryByRole('button', { name: /TARGET/ })).not.toBeInTheDocument();
  await user.click(target.getByRole('button', { name: /发收有差异/ }));
  expect(target.getByText('111')).toBeVisible();
  expect(target.getByText(/暂无可定位依据/)).toBeVisible();
});
