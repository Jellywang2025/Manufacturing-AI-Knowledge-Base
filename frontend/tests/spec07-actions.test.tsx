import { App } from 'antd';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';
import { ExternalActionsPage } from '../src/features/external-actions';
import { confirmedSteps } from '../src/features/external-actions/ActionDialogs';
import { dateEnd, type Run } from '../src/features/external-actions/api';
import { ApiError, type Api } from '../src/lib/api';
import { BrowserSearchProvider } from '../src/lib/use-optional-search';
import type { PageContext } from '../src/routes/page';

const workspace = { id: 9, code: 'hx', name: '华兴精密' };
const draft: Run = {
  id: 10, version: 6, order_no: 'HX-SO-CASH-A', contract_no: 'HX-HT-CASH-A', amount: '300000',
  created_at: '2026-01-02T01:05:00Z', proposal_id: null, mode: 'controlled', status: 'compensation',
  stop_reason: null, steps: [
    { id: 51, action: 'bitable_write', status: 'succeeded', external_no: '1', receipt_no: 'rec_a', error: null,
      owner_id: null, connector_id: 3, connector_version: 2 },
    { id: 52, action: 'kingdee_draft', status: 'unknown', external_no: '2', receipt_no: null, error: '等待草稿回读',
      owner_id: 4, connector_id: 4, connector_version: 2 },
  ],
};

function context(api: Api, permissions: string[]) {
  return {
    api, workspace, wrongWorkspace: false,
    profile: { user_id: 4, is_fde_admin: false, permissions, data_scope: 'DEPT_ONLY' },
    allows: (permission: string) => permissions.includes(permission),
  } as PageContext;
}

function panel(api: Api, permissions: string[], url = '/business/external-actions') {
  return <MemoryRouter initialEntries={[url]}><BrowserSearchProvider><App>
    <ExternalActionsPage context={context(api, permissions)} />
  </App></BrowserSearchProvider></MemoryRouter>;
}

describe('Spec-07 受控外部动作工作台', () => {
  it('截止日筛选保留最后一微秒', () => {
    expect(dateEnd('2026-12-11')).toBe('2026-12-11T23:59:59.999999+08:00');
    expect(dateEnd('')).toBeUndefined();
  });

  it('回放只按指定时点确认历史连接器', async () => {
    const past = { id: 7, version: 2, name: '旧飞书', kind: 'feishu_bitable', verified: true };
    const request = vi.fn(async () => past);
    const asOf = '2026-12-10T23:30:00.000Z';
    await expect(confirmedSteps(request as unknown as Api, [{ target: past, action: 'bitable_write' }], asOf))
      .resolves.toEqual([{ connector_id: 7, connector_version: 2, action: 'bitable_write' }]);
    expect(request).toHaveBeenCalledWith('/external-actions/connectors/7/selection?as_of=2026-12-10T23%3A30%3A00.000Z');
  });

  it('同 ID 换版须重新选择，原版本不会被替换成新版', async () => {
    const original = { id: 7, version: 2, name: '飞书补录', kind: 'feishu_bitable', target_label: '旧目标' };
    const request = vi.fn(async () => ({ ...original, version: 4, target_label: '新目标' }));
    const choices = [{ target: original, action: 'bitable_write' }];
    await expect(confirmedSteps(request as unknown as Api, choices)).rejects.toThrow('版本已变化');
    expect(request).toHaveBeenCalledWith('/external-actions/connectors/7/selection');
    expect(choices[0].target.version).toBe(2);
    request.mockResolvedValue(original);
    await expect(confirmedSteps(request as unknown as Api, choices)).resolves.toEqual([
      { connector_id: 7, connector_version: 2, action: 'bitable_write' },
    ]);
  });

  it('财务只按当前版本查证待核步骤，成功后刷新回执并收起操作', async () => {
    let settled = false;
    const request = vi.fn(async (path: string, input?: Parameters<Api>[1]) => {
      if (path.endsWith('/control')) return { version: 2, mode: 'controlled', halted: false };
      if (path.endsWith('/templates')) return { items: [] };
      if (path.endsWith('/runs/10')) return settled ? { ...draft, version: 8, status: 'completed',
        steps: [draft.steps[0], { ...draft.steps[1], status: 'succeeded', receipt_no: 'TMP-KD-A', error: null }] } : draft;
      if (path.endsWith('/reconcile')) {
        expect(input?.body).toEqual({ version: 6, action: 'check' });
        settled = true;
        return { ...draft, status: 'completed' };
      }
      return { items: settled ? [] : [draft], total: settled ? 0 : 1 };
    });
    render(panel(request as unknown as Api, ['external:read', 'external:reconcile'],
      '/business/external-actions?externalTab=compensations&externalRun=10'));
    expect(await screen.findByText('rec_a')).toBeVisible();
    expect(screen.queryByRole('button', { name: '补办此步骤' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '一键全局熔断' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '按单号查证' }));
    await waitFor(() => expect(request).toHaveBeenCalledWith('/external-actions/runs/10/steps/52/reconcile',
      { method: 'POST', body: { version: 6, action: 'check' } }));
    expect(await screen.findByText('TMP-KD-A')).toBeVisible();
    expect(screen.queryByRole('button', { name: '按单号查证' })).not.toBeInTheDocument();
  });

  it('确认无效果的步骤待重新拍板时显示撤回查证，隐藏补办', async () => {
    const review: Run = {
      ...draft, status: 'stop', can_recover: true, proposal_id: 31, stop_reason: '待重新拍板',
      steps: [draft.steps[0], { ...draft.steps[1], reviewing_absence: true, can_retry: false }],
    };
    const request = vi.fn(async (path: string) => {
      if (path.endsWith('/control')) return { version: 2, mode: 'controlled', halted: false };
      if (path.endsWith('/templates')) return { items: [] };
      if (path.endsWith('/runs/10')) return review;
      return { items: [review], total: 1 };
    });
    render(panel(request as unknown as Api, ['external:read', 'external:submit', 'external:reconcile'],
      '/business/external-actions?externalTab=runs&externalRun=10'));
    expect(await screen.findByRole('button', { name: '撤回拍板并重新查证' })).toBeVisible();
    expect(screen.getByRole('button', { name: '重新核算待派发步骤' })).toBeVisible();
    expect(screen.queryByRole('button', { name: '补办此步骤' })).not.toBeInTheDocument();
  });

  it('老板一键熔断提交当前版本并重取状态', async () => {
    let halted = false;
    const request = vi.fn(async (path: string, input?: Parameters<Api>[1]) => {
      if (path.endsWith('/control')) {
        if (input?.method === 'PUT') {
          expect(input.body).toEqual({ version: 2, mode: 'controlled', halted: true });
          halted = true;
        }
        return { version: halted ? 3 : 2, mode: 'controlled', halted };
      }
      return { items: [], total: 0 };
    });
    render(panel(request as unknown as Api, ['external:read', 'external:breaker']));
    fireEvent.click(await screen.findByRole('button', { name: '一键全局熔断' }));
    expect(await screen.findByText('全局已熔断')).toBeVisible();
    expect(screen.getByRole('button', { name: '解除全局熔断' })).toBeVisible();
  });

  it('明细403时隐藏旧回执和补偿命令', async () => {
    const request = vi.fn(async (path: string) => {
      if (path.endsWith('/runs/10')) throw new ApiError(403, '当前账号无权访问此原单');
      return { items: [], total: 0 };
    });
    render(panel(request as unknown as Api, ['external:read', 'external:reconcile'],
      '/business/external-actions?externalRun=10'));
    expect(await screen.findByText('当前账号无权访问此原单')).toBeVisible();
    expect(screen.queryByText('rec_a')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '按单号查证' })).not.toBeInTheDocument();
  });
});
