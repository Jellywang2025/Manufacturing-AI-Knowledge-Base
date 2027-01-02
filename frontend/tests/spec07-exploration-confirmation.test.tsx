import { readFileSync } from 'node:fs';
import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { WorkbenchTheme } from '../src/theme/WorkbenchTheme';
import { KnowledgeChat } from '../src/features/knowledge/chat/KnowledgeChat';
import type { LibraryTransfer } from '../src/features/knowledge/library/api';
import { ApiError, type Api } from '../src/lib/api';

const plan = { plan: [{ tool: 'documents', label: '查阅合同原文' }], limitations: [], follow_up: 'planned' };
const source = {
  source: 'document', space_id: 2, document_id: 18, evidence_id: 36,
  filename: '采购合同.pdf', page_no: 3, bbox: [.12, .24, .6, .31],
  excerpt: '交付复核凭证号 AC-7；付款复核凭证号 RC-10。',
  context: '上版记载的验收签字不实。交付复核凭证号 AC-7；付款复核凭证号 RC-10。',
  document_version: 'v2', contract: 'PACT-017', certificates: ['AC-7', 'RC-10'], confirmable: true,
};
const result = {
  ...plan, status: 'partial', answer: '找到授权原文，请人工核对。', follow_up: 'retrieved',
  evidence: [{ source: 'contracts', record_id: 7, contract_no: 'PACT-017' }, source],
  metrics: [], draft: null, saveable: [],
};
const confirmation = {
  actor_id: 12, actor_name: '合同经办人', confirmed_at: '2027-01-01T05:15:00Z',
  contract: 'PACT-017', certificate: 'AC-7', matter: '交付复核', source,
};
const asset = { id: 31, guide_id: 85, kind: 'guide', title: '交付复核指导书', status: 'pending', version: 1 };

function mockApi(reply: (path: string, options: Parameters<Api>[1]) => unknown) {
  return vi.fn(async (path: string, options?: Parameters<Api>[1]) => {
    if (path === '/exploration/plan') return plan;
    if (path === '/exploration/query') return result;
    return reply(path, options);
  });
}

function page(api: Api, transfer: LibraryTransfer, canSave = true) {
  return <MemoryRouter><WorkbenchTheme><KnowledgeChat api={api} transfer={transfer} stream={vi.fn()}
    hasWorkspace canRead={false} canExplore canSaveExploration={canSave} workspaceId={42} /></WorkbenchTheme></MemoryRouter>;
}

function previewTransfer() {
  const preview = vi.fn<LibraryTransfer['preview']>().mockResolvedValue({ blob: new Blob(), pages: 3, bounds: undefined });
  const transfer: LibraryTransfer = { preview, upload: vi.fn(), download: vi.fn() };
  return transfer;
}

async function search() {
  fireEvent.change(screen.getByLabelText('问题'), { target: { value: '查 PACT-017 的 AC-7 原文' } });
  fireEvent.click(screen.getByRole('button', { name: '查看查证计划' }));
  fireEvent.click(await screen.findByRole('button', { name: '开始查证' }));
  await screen.findByText(result.answer);
}

async function openSource() {
  fireEvent.click(screen.getByRole('button', { name: /采购合同.pdf.*第 3 页/ }));
  return screen.findByRole('dialog', { name: '引用原文' });
}

function enterConfirmation(drawer: HTMLElement) {
  const form = within(drawer);
  fireEvent.click(form.getByRole('radio', { name: 'AC-7' }));
  fireEvent.change(form.getByLabelText('凭证事项'), { target: { value: '交付复核' } });
  fireEvent.click(form.getByRole('checkbox', { name: /我已核对原文/ }));
  return form.getByRole('button', { name: '确认凭证归属' });
}

describe('合同凭证原文核对', () => {
  beforeEach(() => vi.stubGlobal('URL', class extends URL {
    static createObjectURL() { return 'blob:certificate-source'; }
    static revokeObjectURL() {}
  }));
  afterEach(() => vi.unstubAllGlobals());

  it.skip('延期 e1285 · 从同一证据人工选号码并填事项，确认后另存指导书，实时回读确认详情', async () => {
    const api = mockApi((path) => {
      if (path === '/exploration/confirmations') return { follow_up: 'confirmed', confirmation };
      if (path === '/exploration/assets') return { id: 31, version: 1, status: 'pending', guide_id: 85 };
      if (path.startsWith('/exploration/assets?')) return { items: [asset], total: 1 };
      if (path === '/exploration/assets/31') return { ...asset, confirmation: { ...confirmation, actor_name: '详情确认人' } };
      throw new Error(path);
    });
    const transfer = previewTransfer();
    render(page(api as Api, transfer));
    await search();
    expect(screen.queryByRole('button', { name: '保存为指导书' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '保存为监控卡片' })).not.toBeInTheDocument();

    const drawer = await openSource();
    const form = within(drawer);
    await form.findByRole('img', { name: '采购合同.pdf，第 3 页' });
    expect(transfer.preview).toHaveBeenCalledWith(18, 3, expect.any(AbortSignal));
    expect(form.getByLabelText('原文高亮')).toBeVisible();
    expect(form.getByText(source.excerpt)).toBeVisible();
    expect(form.getByText(source.context)).toBeVisible();
    expect(form.getByRole('radio', { name: 'AC-7' })).not.toBeChecked();
    expect(form.getByRole('radio', { name: 'RC-10' })).not.toBeChecked();
    expect(form.getByLabelText('凭证事项')).toHaveValue('');
    expect(form.getByRole('checkbox', { name: /我已核对原文/ })).not.toBeChecked();
    expect(form.getByRole('button', { name: '确认凭证归属' })).toBeDisabled();
    fireEvent.click(enterConfirmation(drawer));

    const saveButton = await screen.findByRole('button', { name: '保存已确认的指导书' });
    expect(api.mock.calls.filter(([path]) => path === '/exploration/confirmations')).toEqual([
      ['/exploration/confirmations', expect.objectContaining({ method: 'POST', body: {
        follow_up: 'retrieved', evidence_index: 1, contract: 'PACT-017',
        certificate: 'AC-7', matter: '交付复核', confirmed: true,
      } })],
    ]);
    expect(api.mock.calls.some(([path]) => path.startsWith('/exploration/assets'))).toBe(false);
    fireEvent.click(saveButton);
    const save = within(await screen.findByRole('dialog', { name: '保存指导书' }));
    fireEvent.change(save.getByLabelText('名称'), { target: { value: '交付复核指导书' } });
    fireEvent.click(save.getByRole('button', { name: '保存' }));

    const detail = within(await screen.findByRole('dialog', { name: '查证资产详情' }));
    expect(await detail.findByText('详情确认人')).toBeVisible();
    expect(detail.getByText(source.excerpt)).toBeVisible();
    expect(detail.getByText(source.context)).toBeVisible();
    expect(detail.getByText(/采购合同.pdf.*第 3 页/)).toBeVisible();
    expect(detail.getByText('交付复核')).toBeVisible();
    expect(detail.getByText((_, element) => element?.tagName === 'TIME')).toHaveAttribute('datetime', '2027-01-01T05:15:00Z');
    expect(api.mock.calls).toContainEqual(['/exploration/assets', expect.objectContaining({ method: 'POST',
      body: { kind: 'guide', title: '交付复核指导书', follow_up: 'confirmed' },
    })]);
  });

  it.skip('延期 e1285 · 取消会丢弃已填内容，返回原件需重新选择、填写和勾选', async () => {
    const api = mockApi((path) => { throw new Error(path); });
    render(page(api as Api, previewTransfer()));
    await search();

    const drawer = await openSource();
    await within(drawer).findByRole('img', { name: '采购合同.pdf，第 3 页' });
    enterConfirmation(drawer);
    fireEvent.click(within(drawer).getByRole('button', { name: '取消确认' }));

    const reopened = within(await openSource());
    await reopened.findByRole('img', { name: '采购合同.pdf，第 3 页' });
    expect(reopened.getByRole('radio', { name: 'AC-7' })).not.toBeChecked();
    expect(reopened.getByLabelText('凭证事项')).toHaveValue('');
    expect(reopened.getByRole('checkbox', { name: /我已核对原文/ })).not.toBeChecked();
    expect(reopened.getByRole('button', { name: '确认凭证归属' })).toBeDisabled();
    expect(api.mock.calls.map(([path]) => path)).toEqual(['/exploration/plan', '/exploration/query']);
  });

  it.each([
    { canSave: false, confirmable: true },
    { canSave: true, confirmable: false },
  ])('原文仍可核对，缺少保存权或确认标志时不提供人工确认', async ({ canSave, confirmable }) => {
    const api = vi.fn(async (path: string) => {
      if (path === '/exploration/plan') return plan;
      if (path === '/exploration/query') return { ...result, evidence: [{ ...source, confirmable }] };
      throw new Error(path);
    });
    render(page(api as Api, previewTransfer(), canSave));
    await search();
    const drawer = within(await openSource());
    await drawer.findByRole('img', { name: '采购合同.pdf，第 3 页' });
    expect(drawer.getByText(source.context)).toBeVisible();
    expect(drawer.queryByRole('button', { name: '确认凭证归属' })).not.toBeInTheDocument();
    expect(api.mock.calls.map(([path]) => path)).toEqual(['/exploration/plan', '/exploration/query']);
  });

  it.skip('延期 e1285 · 切换用户时丢弃上一用户延迟返回的确认', async () => {
    let complete!: (value: unknown) => void;
    const delayed = new Promise((resolve) => { complete = resolve; });
    const first = mockApi((path) => {
      if (path === '/exploration/confirmations') return delayed;
      throw new Error(path);
    });
    const second = mockApi((path) => { throw new Error(path); });
    const transfer = previewTransfer();
    const view = render(page(first as Api, transfer));
    await search();
    const drawer = await openSource();
    await within(drawer).findByRole('img', { name: '采购合同.pdf，第 3 页' });
    fireEvent.click(enterConfirmation(drawer));
    const call = first.mock.calls.find(([path]) => path === '/exploration/confirmations');
    expect(call?.[1]?.signal?.aborted).toBe(false);
    view.rerender(page(second as Api, transfer));
    expect(call?.[1]?.signal?.aborted).toBe(true);
    await act(async () => { complete({ follow_up: 'previous-user', confirmation }); });
    expect(screen.queryByText(result.answer)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '保存已确认的指导书' })).not.toBeInTheDocument();
    expect(screen.queryByRole('dialog', { name: '引用原文' })).not.toBeInTheDocument();
    expect(second).not.toHaveBeenCalled();
  });

  it('原件预览发现撤权时收回原文、确认入口和旧回答', async () => {
    const api = mockApi((path) => { throw new Error(path); });
    const transfer = previewTransfer();
    vi.mocked(transfer.preview).mockRejectedValue(new ApiError(403, '当前原件已无访问权限'));
    render(page(api as Api, transfer));
    await search();
    fireEvent.click(screen.getByRole('button', { name: /采购合同.pdf.*第 3 页/ }));
    expect(await screen.findByText('当前原件已无访问权限')).toBeVisible();
    expect(screen.queryByText(source.excerpt)).not.toBeInTheDocument();
    expect(screen.queryByText(source.context)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '确认凭证归属' })).not.toBeInTheDocument();
    expect(api.mock.calls.map(([path]) => path)).toEqual(['/exploration/plan', '/exploration/query']);
  });

  it.skip('延期 e1285 · 确认标识过期时清除旧确认，不能继续保存', async () => {
    const api = mockApi((path) => {
      if (path === '/exploration/confirmations') return { follow_up: 'confirmed', confirmation };
      if (path === '/exploration/assets') throw new ApiError(409, '确认已失效，请重新查证。');
      throw new Error(path);
    });
    render(page(api as Api, previewTransfer()));
    await search();
    const drawer = await openSource();
    await within(drawer).findByRole('img', { name: '采购合同.pdf，第 3 页' });
    fireEvent.click(enterConfirmation(drawer));
    fireEvent.click(await screen.findByRole('button', { name: '保存已确认的指导书' }));
    const save = within(await screen.findByRole('dialog', { name: '保存指导书' }));
    fireEvent.change(save.getByLabelText('名称'), { target: { value: '交付复核指导书' } });
    fireEvent.click(save.getByRole('button', { name: '保存' }));
    expect(await screen.findByText('确认已失效，请重新查证。')).toBeVisible();
    expect(screen.queryByRole('dialog', { name: '保存指导书' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '保存已确认的指导书' })).not.toBeInTheDocument();
    expect(screen.queryByText(result.answer)).not.toBeInTheDocument();
  });

  it.skip('延期 e1285 · 新一轮追问仍使用查询标识，新的确认标识只用于保存指导书', async () => {
    const api = mockApi((path) => {
      if (path === '/exploration/confirmations') return { follow_up: 'confirmed', confirmation };
      throw new Error(path);
    });
    render(page(api as Api, previewTransfer()));
    await search();
    const drawer = await openSource();
    await within(drawer).findByRole('img', { name: '采购合同.pdf，第 3 页' });
    fireEvent.click(enterConfirmation(drawer));
    await screen.findByRole('button', { name: '保存已确认的指导书' });
    expect(screen.queryByRole('button', { name: '保存为监控卡片' })).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('问题'), { target: { value: '再查其他条款' } });
    fireEvent.click(screen.getByRole('button', { name: '查看查证计划' }));
    await screen.findByRole('button', { name: '开始查证' });
    expect(api.mock.calls.at(-1)).toEqual(['/exploration/plan', expect.objectContaining({ body: expect.objectContaining({
      question: '再查其他条款', follow_up: 'retrieved',
    }) })]);
    expect(screen.queryByRole('button', { name: '保存已确认的指导书' })).not.toBeInTheDocument();
  });

  it.skip('延期 e1285 · 打开已保存路径中的资产详情并刷新后，隐藏已失效的确认依据', async () => {
    let valid = true;
    const api = mockApi((path) => {
      if (path.startsWith('/exploration/assets?')) return { items: [asset], total: 1 };
      if (path === '/exploration/assets/31') return valid ? { ...asset, confirmation } : asset;
      throw new Error(path);
    });
    render(page(api as Api, previewTransfer()));
    fireEvent.click(screen.getByRole('button', { name: '已保存路径' }));
    fireEvent.click(await screen.findByRole('button', { name: '查证资产详情' }));
    const detail = within(await screen.findByRole('dialog', { name: '查证资产详情' }));
    expect(await detail.findByText(confirmation.actor_name)).toBeVisible();
    expect(detail.getByText(source.excerpt)).toBeVisible();

    valid = false;
    fireEvent.click(detail.getByRole('button', { name: '刷新详情' }));
    expect(await detail.findByText(asset.title)).toBeVisible();
    expect(detail.queryByText(confirmation.actor_name)).not.toBeInTheDocument();
    expect(detail.queryByText(source.excerpt)).not.toBeInTheDocument();
    expect(detail.queryByRole('button', { name: '打开确认依据原页' })).not.toBeInTheDocument();
  });

  it('旧响应即使带有确认标志，有保存权的用户也只能查阅原件', async () => {
    const api = mockApi((path) => { throw new Error(path); });
    render(page(api as Api, previewTransfer()));
    await search();
    const drawer = within(await openSource());
    await drawer.findByRole('img', { name: '采购合同.pdf，第 3 页' });
    expect(drawer.getByText(source.context)).toBeVisible();
    expect(drawer.getByText(source.excerpt)).toBeVisible();
    expect(drawer.queryByRole('button', { name: '确认凭证归属' })).not.toBeInTheDocument();
    expect(drawer.queryByLabelText('凭证事项')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '保存为指导书', hidden: true })).not.toBeInTheDocument();
    expect(api.mock.calls.map(([path]) => path)).toEqual(['/exploration/plan', '/exploration/query']);
  });

  it('已保存的旧记录只显示延期状态和历史，不展示确认内容', async () => {
    const legacy = { ...asset, status: 'deferred', guide_id: null };
    const api = mockApi((path) => {
      if (path.startsWith('/exploration/assets?')) return { items: [legacy], total: 1 };
      if (path === '/exploration/assets/31') return { ...legacy, confirmation };
      throw new Error(path);
    });
    render(page(api as Api, previewTransfer()));
    fireEvent.click(screen.getByRole('button', { name: '已保存路径' }));
    expect(await screen.findByRole('button', { name: '历史' })).toBeVisible();
    expect(screen.queryByRole('link', { name: '指导书详情' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '查证资产详情' }));
    const detail = within(await screen.findByRole('dialog', { name: '查证资产详情' }));
    expect(await detail.findByText('仅供历史查阅')).toBeVisible();
    expect(detail.queryByText(confirmation.actor_name)).not.toBeInTheDocument();
    expect(detail.queryByText(source.excerpt)).not.toBeInTheDocument();
    expect(detail.queryByRole('button', { name: '打开确认依据原页' })).not.toBeInTheDocument();
  });

  it('普通合同完整条款即使状态为 ok，仍只可回看 PDF 原页', async () => {
    const clause = '未按节点交付的，逾期违约金按逾期日数计付，日标准万分之七。';
    const answer = `${clause} 原文仅供查阅，请人工核对。`;
    const ordinary = {
      ...source, document_id: 42, filename: 'PACT-874.pdf', page_no: 2, excerpt: clause,
      context: clause, document_version: '签署版', contract: 'PACT-874', certificates: [],
      confirmable: false, read_only: true,
    };
    const api = vi.fn(async (path: string) => {
      if (path === '/exploration/plan') return plan;
      if (path === '/exploration/query') return {
        ...result, status: 'ok', answer, evidence: [ordinary], saveable: [],
      };
      throw new Error(path);
    });
    const transfer = previewTransfer();
    render(page(api as Api, transfer));
    fireEvent.change(screen.getByLabelText('问题'), { target: { value: '查 PACT-874 的违约金条款原文' } });
    fireEvent.click(screen.getByRole('button', { name: '查看查证计划' }));
    fireEvent.click(await screen.findByRole('button', { name: '开始查证' }));

    expect(await screen.findByText(answer)).toBeVisible();
    expect(screen.queryByRole('button', { name: '保存为指导书' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '保存为监控卡片' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /PACT-874.pdf.*第 2 页/ }));
    const drawer = within(await screen.findByRole('dialog', { name: '引用原文' }));
    await drawer.findByRole('img', { name: 'PACT-874.pdf，第 2 页' });
    expect(transfer.preview).toHaveBeenCalledWith(42, 2, expect.any(AbortSignal));
    expect(drawer.getByLabelText('原文高亮')).toBeVisible();
    expect(drawer.getByText(/版本 签署版/)).toBeVisible();
    expect(drawer.getByRole('blockquote')).toHaveTextContent(clause);
    expect(drawer.queryByRole('button', { name: '确认凭证归属' })).not.toBeInTheDocument();
    expect(api.mock.calls.map(([path]) => path)).toEqual(['/exploration/plan', '/exploration/query']);
  });

  it('结果列表与原文抽屉按原有空格和换行呈现引文', async () => {
    const excerpt = '交接编号  AB-07；\n应交数量   18 件。';
    const api = vi.fn(async (path: string) => {
      if (path === '/exploration/plan') return plan;
      if (path === '/exploration/query') return { ...result, evidence: [{ ...source, excerpt }] };
      throw new Error(path);
    });
    const style = document.createElement('style');
    // Vitest 默认清空 CSS 导入，直接用生产样式核对两个出口的计算值。
    style.textContent = readFileSync('src/features/knowledge/chat/knowledge-chat.css', 'utf8');
    document.head.append(style);
    try {
      render(page(api as Api, previewTransfer()));
      await search();
      const resultQuote = within(screen.getByRole('region', { name: '查证依据' })).getByRole('blockquote');
      expect(resultQuote.textContent).toBe(excerpt);
      expect(getComputedStyle(resultQuote).whiteSpace).toBe('pre-wrap');

      const drawer = within(await openSource());
      const drawerQuote = await drawer.findByRole('blockquote');
      expect(drawerQuote.textContent).toBe(excerpt);
      expect(getComputedStyle(drawerQuote).whiteSpace).toBe('pre-wrap');
    } finally {
      style.remove();
    }
  });

  it('混合查证仍可单独保存已核实的其他工具，且使用原查询标识', async () => {
    const margin = { tool: 'margin', label: '核对毛利' };
    const api = vi.fn(async (path: string, options?: Parameters<Api>[1]) => {
      if (path === '/exploration/plan') return { ...plan, plan: [...plan.plan, margin] };
      if (path === '/exploration/query') return {
        ...result, plan: [...plan.plan, margin], evidence: [{ ...source, read_only: true }],
        saveable: ['margin'],
      };
      if (path === '/exploration/assets' && options?.method === 'POST') return { id: 32, version: 1, status: 'active', guide_id: null };
      if (path.startsWith('/exploration/assets?')) return { items: [], total: 0 };
      throw new Error(path);
    });
    render(page(api as Api, previewTransfer()));
    await search();
    expect(screen.getByText('可保存的查证步骤：核对毛利')).toBeVisible();
    expect(screen.queryByText(/可保存的查证步骤：.*查阅合同原文/)).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '保存为指导书' })).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: '保存为监控卡片' }));
    const save = within(await screen.findByRole('dialog', { name: '保存监控卡片' }));
    fireEvent.change(save.getByLabelText('名称'), { target: { value: '毛利查证' } });
    fireEvent.click(save.getByRole('button', { name: '保存' }));
    expect(await screen.findByText('监控卡片已保存。')).toBeVisible();
    expect(api.mock.calls).toContainEqual(['/exploration/assets', expect.objectContaining({
      method: 'POST', body: { kind: 'monitor', title: '毛利查证', follow_up: 'retrieved' },
    })]);
    expect(api.mock.calls.some(([path]) => path === '/exploration/confirmations')).toBe(false);
  });
});
