import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, it, vi } from 'vitest';
import type { Api } from '../../lib/api';
import type { Proposal } from './api';
import { StopCard } from './StopCard';

const card: Proposal = {
  kind: 'proposal', workspace_id: 1, proposal_id: 42, version: 2, fact_version: 'from-source',
  risk: 'commitment', object_id: '51', assignee_id: 3, status: 'pending', level: 'high',
  facts: { summary: '重点订单 SO-001 签收不足', 原单: '/analysis/commitments?commitment=51' },
  impact: { 原单数: 1, 待签收件数: 150 }, options: [{ label: '落实交付跟进', action: 'approve' }],
  actions: ['approve', 'reject', 'exception', 'transfer', 'snooze'],
};
const approveName = /^批\s*准$/;

it('从对话卡提交当前版本，服务端确认后才呈现批准', async () => {
  const api = vi.fn(async () => ({ status: 'approved', message: '批准已生效', version: 3 })) as unknown as Api;
  const done = vi.fn();
  render(<StopCard card={card} api={api} channel="assistant" onReceipt={done} />);
  expect(screen.getByText('重点订单 SO-001 签收不足')).toBeVisible();
  expect(screen.getByText('落实交付跟进')).toBeVisible();
  await userEvent.click(screen.getByRole('button', { name: approveName }));
  await waitFor(() => expect(done).toHaveBeenCalledWith('批准已生效'));
  expect(api).toHaveBeenCalledWith('/harness/assistant/proposals/42/decisions', {
    method: 'POST', body: { action: 'approve', version: 2, fact_version: 'from-source' },
  });
});

it('没有处置权的已升级抄送卡只显示可读内容', () => {
  render(<StopCard card={{ ...card, actions: [] }} api={vi.fn() as unknown as Api} channel="web" onReceipt={vi.fn()} />);
  expect(screen.queryByRole('button', { name: approveName })).not.toBeInTheDocument();
  expect(screen.getByRole('link', { name: '查看原单' })).toBeVisible();
});

it('事实版本刷新会关闭旧驳回窗并丢弃旧理由', async () => {
  const api = vi.fn() as unknown as Api;
  const saved = vi.fn();
  const view = render(<StopCard card={card} api={api} channel="assistant" onReceipt={saved} />);
  const user = userEvent.setup();
  await user.click(screen.getByRole('button', { name: '驳回重算' }));
  await user.type(await screen.findByLabelText('理由'), '旧事实的备注');
  view.rerender(<StopCard card={{ ...card, version: 3, fact_version: 'changed' }}
    api={api} channel="assistant" onReceipt={saved} />);
  await waitFor(() => expect(screen.queryByLabelText('理由')).toBeNull());
  await user.click(screen.getByRole('button', { name: '驳回重算' }));
  expect(await screen.findByLabelText('理由')).toHaveValue('');
  expect(api).not.toHaveBeenCalled();
});
