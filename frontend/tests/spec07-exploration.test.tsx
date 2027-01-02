import { fireEvent, render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';
import { WorkbenchTheme } from '../src/theme/WorkbenchTheme';
import { KnowledgeChat } from '../src/features/knowledge/chat/KnowledgeChat';
import type { LibraryTransfer } from '../src/features/knowledge/library/api';
import type { Api } from '../src/lib/api';

const prepared = {
  plan: [{ tool: 'draft_stop', label: '核对原单并预览 STOP 提案' }],
  limitations: [], follow_up: 'planned',
};
const draft = { order_no: 'SO-001', action: 'pause_shipment', fact_version: 'v1', idempotency_key: 'once' };

describe('统一对话查证', () => {
  it('空计划不能发起未确认的查证', async () => {
    const api = vi.fn(async () => ({ plan: [], limitations: ['计划超时，请重试。'], follow_up: null }));
    render(<MemoryRouter><WorkbenchTheme><KnowledgeChat api={api as Api}
      transfer={{} as LibraryTransfer} stream={vi.fn()} hasWorkspace canRead={false}
      canExplore workspaceId={42} /></WorkbenchTheme></MemoryRouter>);
    fireEvent.change(screen.getByLabelText('问题'), { target: { value: '请核对经营数据。' } });
    fireEvent.click(screen.getByRole('button', { name: '查看查证计划' }));
    await screen.findByText('计划超时，请重试。');
    expect(screen.queryByRole('button', { name: '开始查证' })).not.toBeInTheDocument();
    expect(api).toHaveBeenCalledTimes(1);
  });

  it('先显示计划，明确提交之前只预览 STOP 提案', async () => {
    const api = vi.fn(async (path: string) => {
      if (path === '/exploration/plan') return prepared;
      if (path === '/exploration/query') return {
        ...prepared, status: 'ok', answer: '原单可核验。', limitations: ['仅看当前权限。'],
        metrics: [], evidence: [], follow_up: null, draft,
      };
      if (path === '/exploration/drafts') return { proposal_id: 12, status: 'pending', version: 1, fact_version: 'v1' };
      if (path === '/harness/proposals/12') return {
        proposal_id: 12, version: 1, workspace_id: 42, risk: 'commitment', status: 'pending',
        fact_version: 'v1', facts: {}, impact: {}, options: [], actions: ['approve'],
      };
      throw Error(path);
    });
    render(<MemoryRouter><WorkbenchTheme><KnowledgeChat api={api as Api}
      transfer={{} as LibraryTransfer} stream={vi.fn()} hasWorkspace canRead={false}
      canExplore workspaceId={42} /></WorkbenchTheme></MemoryRouter>);
    fireEvent.change(screen.getByLabelText('问题'), { target: { value: '请起草 SO-001 暂停发货提案。' } });
    fireEvent.click(screen.getByRole('button', { name: '查看查证计划' }));
    await screen.findByText('核对原单并预览 STOP 提案');
    expect(api.mock.calls.map(([path]) => path)).toEqual(['/exploration/plan']);
    fireEvent.click(screen.getByRole('button', { name: '开始查证' }));
    const card = await screen.findByRole('region', { name: 'STOP 提案草稿' });
    expect(api.mock.calls.map(([path]) => path)).toEqual(['/exploration/plan', '/exploration/query']);
    fireEvent.click(within(card).getByRole('button', { name: '提交责任人确认' }));
    expect(await screen.findByRole('link', { name: '查看待人工确认的提案' })).toHaveAttribute(
      'href', '/business/inbox?proposal=12&workspace=42',
    );
    await screen.findByRole('button', { name: '批准' });
    expect(api.mock.calls.map(([path]) => path)).toEqual([
      '/exploration/plan', '/exploration/query', '/exploration/drafts', '/harness/proposals/12',
    ]);
  });
});
