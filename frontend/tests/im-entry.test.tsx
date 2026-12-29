import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { StrictMode } from 'react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { ImCardPage, ImOAuthCallback } from '../src/features/im/entry';
import type { Api } from '../src/lib/api';

const handle = '0123456789abcdef0123456789abcdef';

test('办公平台回跳仅签发表单授权时不会登录工作台', async () => {
  const issue = vi.fn(() => Promise.resolve({ form_path: `/im/forms/${handle}` }));
  const login = vi.fn();
  const api = issue as Api;
  render(<StrictMode><MemoryRouter initialEntries={['/im/oauth/wecom/callback']}><Routes>
    <Route path="/im/oauth/wecom/callback" element={<ImOAuthCallback api={api} platform="wecom"
      search="?authCode=platform-code&state=issued-browser-state" onLogin={login} />} />
    <Route path="/im/forms/:handle" element={<p>原卡轻表单</p>} />
  </Routes></MemoryRouter></StrictMode>);
  expect(await screen.findByText('原卡轻表单')).toBeVisible();
  expect(issue).toHaveBeenCalledExactlyOnceWith('/im/oauth/wecom/callback', {
    method: 'POST', body: { code: 'platform-code', state: 'issued-browser-state' },
  });
  expect(login).not.toHaveBeenCalled();
});

test('轻表单显示业务成功和回执失败，避免用户误以为需要再次提交', async () => {
  const read = vi.fn(() => Promise.resolve({
    reference: '销售订单 HX-872', provider: 'dingtalk', actions: ['reject', 'exception'],
    receipt: { message: '已驳回，待重新核算', refresh_status: 'failed' },
  }));
  render(<ImCardPage api={read as Api} handle={handle} />);
  expect(await screen.findByText('已驳回，待重新核算')).toBeVisible();
  expect(screen.getByText('处置已提交，原卡刷新待确认。')).toBeVisible();
  expect(screen.queryByRole('button', { name: '提交处置' })).not.toBeInTheDocument();
});

test('企微缺少凭据时引导返回原卡，重新检查后允许正常提交', async () => {
  const view = { reference: '销售订单 HX-902', provider: 'wecom', actions: ['reject'], can_request_form_code: true };
  const read = vi.fn().mockResolvedValueOnce({ ...view, needs_form_code: true })
    .mockResolvedValueOnce({ ...view, needs_form_code: false });
  render(<ImCardPage api={read as Api} handle={handle} />);
  expect(await screen.findByText('先在企微原卡点击「开启表单」')).toBeVisible();
  expect(screen.queryByRole('button', { name: '提交处置' })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: '重新检查' }));
  expect(await screen.findByRole('button', { name: '提交处置' })).toBeVisible();
});

test('企微首发卡缺码时展示可用的原单入口', async () => {
  const path = `/im/cards/${handle}/detail`;
  const read = vi.fn().mockResolvedValue({
    reference: '销售订单 HX-903', provider: 'wecom', actions: ['reject'],
    needs_form_code: true, can_request_form_code: false, detail_path: path,
  });
  render(<MemoryRouter><ImCardPage api={read as Api} handle={handle} /></MemoryRouter>);
  expect(await screen.findByRole('link', { name: '查看原单与证据' })).toHaveAttribute('href', path);
  expect(screen.queryByText('先在企微原卡点击「开启表单」')).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: '提交处置' })).not.toBeInTheDocument();
});

test('企微轻表单跳到同一原单后，暂时授权失败可重新发起', async () => {
  const formPath = `/im/forms/${handle}`;
  const detailPath = `/im/cards/${handle}/detail`;
  const start = vi.fn().mockRejectedValueOnce(new Error('原单授权暂时不可用'))
    .mockImplementationOnce(() => new Promise(() => {}));
  const api = vi.fn((path: string) => path === formPath ? Promise.resolve({
    reference: '销售订单 HX-903', provider: 'wecom', actions: ['reject'],
    needs_form_code: true, can_request_form_code: false, detail_path: detailPath,
  }) : start(path));
  function CurrentCard() {
    return <ImCardPage key={handle} api={api as Api} handle={handle} detail={useLocation().pathname === detailPath} />;
  }
  render(<MemoryRouter initialEntries={[formPath]}><CurrentCard /></MemoryRouter>);
  fireEvent.click(await screen.findByRole('link', { name: '查看原单与证据' }));
  expect(await screen.findByText('暂时无法连接，请重试')).toBeVisible();
  expect(screen.queryByText('原单授权暂时不可用')).not.toBeInTheDocument();
  expect(screen.queryByText('原卡刷新凭证不可用')).not.toBeInTheDocument();
  const retry = await screen.findByRole('button', { name: /^(?:loading\s*)?用办公平台授权$/ });
  expect(retry).toBeEnabled();
  fireEvent.click(retry);
  await waitFor(() => expect(start.mock.calls).toEqual([[`${detailPath}/start`], [`${detailPath}/start`]]));
  expect(screen.queryByText('暂时无法连接，请重试')).not.toBeInTheDocument();
});
