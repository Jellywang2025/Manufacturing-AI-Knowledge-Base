import { cleanup, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../../../app/App';

// 由后端契约测试启动真实的独占实例，前端单测任务没有后端时显式跳过这组联测。
const origin = process.env.MAKB_S2_UI_ORIGIN;
const password = process.env.MAKB_S2_UI_PASSWORD;
const live = test.runIf(Boolean(origin && password));
const fulfillment = '产销履约与延期风险排查';
const receivables = '合同执行与逾期回款归因';
const restrictedNotice = '另有受限关联文件，您当前无查阅权限，本次分析未纳入其条款';
const privateDetails = /仅董事长核价单-KJ827|核价专线仅供董事会核对|827[,，]?461\.35/;

function bridgeApi() {
  const networkFetch = globalThis.fetch.bind(globalThis);
  vi.stubGlobal('fetch', (request: RequestInfo | URL, options?: RequestInit) => {
    const url = new URL(String(request), origin);
    if (url.origin !== origin || !url.pathname.startsWith('/api/v1/')) {
      return Promise.reject(new Error('联测只访问本地独占应用的公开接口'));
    }
    return networkFetch(url, options);
  });
}

async function enter(account: string, path: '/analysis/otc' | '/analysis/reports') {
  cleanup();
  sessionStorage.clear();
  render(<MemoryRouter initialEntries={[path]}><App /></MemoryRouter>);
  const user = userEvent.setup();
  await user.type(screen.getByLabelText('用户名'), account);
  await user.type(screen.getByLabelText('密码'), password!);
  await user.click(screen.getByRole('button', { name: '登录' }));
  const title = path === '/analysis/otc' ? 'OTC 场景分析' : '分析报告库';
  await screen.findByRole('heading', { name: title, level: 1 }, { timeout: 10_000 });
  const nav = within(screen.getByRole('navigation', { name: '工作台导航' }));
  expect(nav.getByRole('link', { name: title })).toHaveAttribute('href', path);
  return user;
}

async function analyze(user: ReturnType<typeof userEvent.setup>, name: string) {
  const main = within(screen.getByRole('main'));
  const option = await main.findByText(name, { exact: true });
  const select = option.closest('select');
  if (select) await user.selectOptions(select, name);
  else await user.click(option);
  await user.click(main.getByRole('button', { name: /运行分析|开展分析|开始分析/ }));
  await main.findByText('建议按合同核对责任人和下次跟进日期。', {}, { timeout: 10_000 });
  return main;
}

live('AC-03 员工在正式工作台查阅合法回款事实和中性提示，再切换到履约分析', async () => {
  bridgeApi();
  const user = await enter('otc_employee', '/analysis/otc');
  const main = await analyze(user, receivables);
  expect(await main.findByText(restrictedNotice, { exact: true })).toBeVisible();
  expect(main.getAllByText(/HT-88/).length).toBeGreaterThan(0);
  expect(screen.getByRole('main')).not.toHaveTextContent(privateDetails);
  expect(main.getAllByText(/金额冲突/).some((element) => element.getAttribute('hidden') === null)).toBe(true);
  const assumption = main.getByText('假设与限制', { exact: true });
  const details = assumption.closest('details');
  const toggle = assumption.closest('button');
  if (details) {
    expect(details.open).toBe(false);
    await user.click(assumption);
    expect(details.open).toBe(true);
  } else {
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    await user.click(assumption);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
  }
  await analyze(user, fulfillment);
  expect(main.getAllByText(/SH-102/).length).toBeGreaterThan(0);
  expect(main.queryByText(/SH-10[13]/)).toBeNull();
  expect(main.getAllByText(/自洽校验/).length).toBeGreaterThan(0);
  const chart = main.getByRole('img', { name: /趋势|结构|履约/ });
  expect(chart).toBeVisible();
  expect(chart.matches('canvas, svg') || chart.querySelector('canvas, svg')).toBeTruthy();
}, 30_000);

live('AC-03 有权账号通过原文依据可打开定位并读到正式合同条款', async () => {
  bridgeApi();
  const user = await enter('otc_chair', '/analysis/otc');
  const main = await analyze(user, receivables);
  const anchor = await main.findByText(/仅董事长核价单-KJ827/);
  await user.click(anchor);
  expect(await screen.findByText(/第\s*1\s*页/)).toBeVisible();
  expect(await screen.findByText(/827[,，]?461\.35/)).toBeVisible();
}, 30_000);

live('AC-04 员工可从真实导航进入本人报告库并获取私有空列表', async () => {
  bridgeApi();
  await enter('otc_employee', '/analysis/reports');
  expect(await screen.findByText(/暂无.*报告|还没有.*报告|没有可查阅.*报告/)).toBeVisible();
  expect(screen.getByRole('main')).not.toHaveTextContent(privateDetails);
}, 30_000);

live('AC-04 从工作台留档后本人可导出，员工需经指定分享和风险确认才可查看', async () => {
  bridgeApi();
  const chair = await enter('otc_chair', '/analysis/otc');
  const main = await analyze(chair, receivables);
  await chair.click(main.getByRole('button', { name: /保存.*报告|保存.*快照/ }));
  const form = screen.queryByRole('dialog');
  if (form) {
    const dialog = within(form);
    const title = dialog.queryByRole('textbox', { name: /报告名称|报告标题/ });
    if (title) await chair.type(title, '场景验收留档');
    await chair.click(dialog.getByRole('button', { name: /保存|确认/ }));
  }
  await chair.click(screen.getByRole('link', { name: '分析报告库' }));
  await screen.findByRole('heading', { name: '分析报告库', level: 1 });
  const saved = await screen.findByRole('button', { name: /场景验收留档|合同执行与逾期回款归因/ });
  const title = saved.textContent?.trim() ?? '';
  expect(title).toBeTruthy();
  await chair.click(saved);
  expect(await screen.findByRole('button', { name: /导出/ })).toBeVisible();
  expect(screen.getAllByText(/口径|生成时间|数据批次/).length).toBeGreaterThan(0);

  await enter('otc_employee', '/analysis/reports');
  expect(await screen.findByText(/暂无.*报告|还没有.*报告|没有可查阅.*报告/)).toBeVisible();
  expect(screen.getByRole('main')).not.toHaveTextContent(privateDetails);
  const owner = await enter('otc_chair', '/analysis/reports');
  await owner.click(await screen.findByRole('button', { name: title }));
  await owner.click(screen.getByRole('button', { name: /分享/ }));
  const share = within(await screen.findByRole('dialog'));
  const person = share.queryByRole('checkbox', { name: /otc_employee/ });
  if (person) await owner.click(person);
  else await owner.selectOptions(share.getByRole('combobox', { name: /指定人员|分享对象/ }), 'otc_employee');
  await owner.click(share.getByRole('button', { name: /分享/ }));
  expect(await screen.findByText(/受限合同|受限条款/)).toBeVisible();
  await owner.click(screen.getByRole('button', { name: /确认分享|确认风险/ }));

  await enter('otc_employee', '/analysis/reports');
  expect(await screen.findByRole('button', { name: title })).toBeVisible();
  await enter('otc_manager', '/analysis/reports');
  expect(await screen.findByText(/暂无.*报告|还没有.*报告|没有可查阅.*报告/)).toBeVisible();
}, 45_000);
