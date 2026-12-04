import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../src/app/App';

const api = '/api/v1';
const space = `${api}/knowledge/spaces/11`;
const documentPath = `${api}/knowledge/documents/21`;
const file = '设备交付核对样本.pdf';
const png = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aT9sAAAAASUVORK5CYII=';

function source(page_no: number, text: string, bbox: number[]) {
  return { page_no, text, bbox };
}

const dateLine = source(3, '2037年3月7日前供货完毕。', [0.08, 0.116, 0.58, 0.149]);
const deliveryTitle = source(2, '第七条 交货条款', [0.08, 0.888, 0.42, 0.92]);
const parameter11 = source(2, '11. 调试时应保持设备通电。', [0.41, 0.296, 0.92, 0.329]);
const parameter12 = source(3, '12. 连续通电后检查输出。', [0.41, 0.24, 0.92, 0.273]);

function reviewRows(titleOnly: boolean) {
  return [{
    id: 31, document_id: 21, filename: file, field: 'parameter_continuation', label: '产品参数续行',
    kind: 'PENDING', status: 'PENDING', reason: '跨页参数相接，货物归属待核对',
    evidence: [parameter12], context: [parameter11], value: null,
    continuation_confirmed: false, goods_owner: null,
  }, {
    id: 32, document_id: 21, filename: file, field: 'delivery_date', label: '首批备件交货日',
    kind: 'SAMPLE', status: 'READY', reason: '清晰交货日典型抽查',
    evidence: [source(2, '首批备件应于2031年4月18日交货。', [0.08, 0.49, 0.72, 0.523])],
    context: [], value: '2031-04-18',
  }, {
    id: 33, document_id: 21, filename: file, field: 'completion_deadline', label: '全部供货截止时间',
    kind: 'PENDING', status: 'PENDING', reason: titleOnly ? '只找到条款标题' : '疑难日期原行已定位',
    evidence: titleOnly ? [] : [dateLine], context: [deliveryTitle], value: null,
  }];
}

const logs = [
  { id: 41, operation_id: 'calibration-1', field: 'contract_total', label: '合同总金额',
    actor_kind: 'HUMAN', actor_id: 17, actor_name: '设备经办人',
    old_value: '780000', new_value: '180000', created_at: '2031-03-08T09:10:11+08:00' },
  { id: 42, operation_id: 'calibration-1', field: 'advance_rate', label: '预付款比例',
    actor_kind: 'HUMAN', actor_id: 17, actor_name: '设备经办人',
    old_value: '0.20', new_value: '0.30', created_at: '2031-03-08T09:10:11+08:00' },
  { id: 43, operation_id: 'calibration-1', field: 'advance_payment', label: '预付款',
    actor_kind: 'SYSTEM', actor_id: null, actor_name: null,
    old_value: '156000', new_value: '54000', created_at: '2031-03-08T09:10:12+08:00' },
];

async function openDocument({ titleOnly = false, canReview = true } = {}) {
  const rows = reviewRows(titleOnly);
  const decisions: unknown[] = [];
  const item = {
    id: 21, space_id: 11, filename: file, version: '交付版 1', status: 'ACTIVE', can_read: true,
    can_manage: canReview, can_review: canReview, can_download: false, allow_download: false,
  };
  let imageNumber = 0;
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL() { return `blob:synthetic-delivery-page-${++imageNumber}`; }
    static revokeObjectURL() {}
  });
  const fetcher = vi.fn(async (path: string, request?: RequestInit) => {
    switch (path) {
      case `${api}/auth/login`:
        expect(request?.method).toBe('POST');
        return Response.json({ access_token: 'fixture-session', must_change_password: false });
      case `${api}/auth/me`:
        return Response.json({
          user_id: 17, workspace_id: 1, is_fde_admin: false, username: '设备经办人',
          permissions: canReview ? ['knowledge:read', 'knowledge:manage'] : ['knowledge:read'],
          role_ids: [1], role_names: [canReview ? '设备经办' : '设备阅读'], dept_id: 2, dept_descendants: [],
        });
      case `${api}/workspaces`:
        return Response.json([{ id: 1, code: 'factory-a', name: '设备交付验收厂' }]);
      case `${api}/knowledge/spaces`:
        return Response.json([{ id: 11, name: '设备交付' }]);
      case `${space}/documents`:
        return Response.json([item]);
      case documentPath:
        return Response.json(item);
      case `${space}/review-items`:
        return Response.json(rows);
      case `${documentPath}/calibration-logs`:
        return Response.json(logs);
      case `${documentPath}/review-decisions`:
        expect(request?.method).toBe('POST');
        decisions.push(JSON.parse(String(request?.body)));
        rows[0].continuation_confirmed = true;
        return new Response(null, { status: 204 });
      default:
        if ([1, 2, 3].some((page) => path === `${documentPath}/preview?page=${page}`)) {
          return new Response(Uint8Array.from(atob(png), (character) => character.charCodeAt(0)), {
            headers: { 'Content-Type': 'image/png', 'X-Page-Count': '3' },
          });
        }
        for (const row of rows) {
          if (path === `${documentPath}/review-items/${row.id}`) return Response.json(row);
        }
        throw new Error(`资料核对测试收到未预期的请求 ${path}`);
    }
  });
  vi.stubGlobal('fetch', fetcher);
  render(<MemoryRouter initialEntries={['/analysis/overview']}><App /></MemoryRouter>);
  const user = userEvent.setup();
  await user.type(screen.getByLabelText('用户名'), 'fixture_reviewer');
  await user.type(screen.getByLabelText('密码'), 'Fixture-only-example');
  await user.click(screen.getByRole('button', { name: '登录' }));
  await user.click(await screen.findByRole('link', { name: '企业资料库' }));
  expect(await screen.findByRole('heading', { name: '企业资料库', level: 1 })).toBeVisible();
  await user.click(await screen.findByRole('link', { name: new RegExp(file.replace('.', '\\.')) }));
  expect(await screen.findByRole('heading', { name: file })).toBeVisible();
  return { user, fetcher, decisions };
}

async function openReview(options?: Parameters<typeof openDocument>[0]) {
  const setup = await openDocument(options);
  await setup.user.click(await screen.findByText(/^(待核对清单|待复核清单|资料复核)$/));
  const list = await screen.findByRole('region', { name: /(待核对|待复核|资料复核)清单/ });
  return { ...setup, list };
}

async function pageImage(page: number, container: HTMLElement = screen.getByRole('main')) {
  const image = await within(container).findByRole('img', { name: new RegExp(`第\\s*${page}\\s*页`) });
  expect(image).toBeVisible();
  return image;
}

test('AC-05 已发布资料详情能打开受控整页预览并翻到第 3 页', async () => {
  const { user, fetcher } = await openDocument();
  await user.click(screen.getByRole('button', { name: '在线预览' }));
  await pageImage(1);
  await user.click(screen.getByRole('button', { name: '下一页' }));
  const secondPage = (await pageImage(2)).getAttribute('src');
  await user.click(screen.getByRole('button', { name: '下一页' }));
  expect((await pageImage(3)).getAttribute('src')).not.toBe(secondPage);
  expect(fetcher.mock.calls.map(([path]) => path)).toContain(`${documentPath}/preview?page=3`);
});

test('AC-07 正常清单同时列出疑难和清晰抽查，并提供原因、页码和原框', async () => {
  const { user, list } = await openReview();
  for (const text of ['产品参数续行', '跨页参数相接，货物归属待核对', '首批备件交货日', '清晰交货日典型抽查']) {
    expect(within(list).getByText(text)).toBeVisible();
  }
  await user.click(within(list).getByText('首批备件交货日'));
  const original = await screen.findByRole('region', { name: /原件|原页/ });
  await pageImage(2, original);
  expect(within(original).getByLabelText('原文高亮')).toBeInTheDocument();
  const review = within(await screen.findByRole('region', { name: /字段核对|核对内容/ }));
  expect(review.getByText('清晰交货日典型抽查')).toBeVisible();
  expect(review.getByRole('button', { name: /^确认/ })).toBeEnabled();
});

test('AC-05/07 跨页设备核对能放大和连续翻页，确认续接仍可保留归属待核', async () => {
  const { user, list, decisions, fetcher } = await openReview();
  await user.click(within(list).getByText('产品参数续行'));
  const original = await screen.findByRole('region', { name: /原件|原页/ });
  const preview = within(original);
  const review = within(await screen.findByRole('region', { name: /字段核对|核对内容/ }));
  await pageImage(3, original);
  expect(preview.getByLabelText('原文高亮')).toBeInTheDocument();
  const zoom = preview.getByLabelText('缩放比例').textContent;
  const previousPercent = Number(zoom?.match(/(\d+)\s*%/)?.[1]);
  expect(previousPercent).toBeGreaterThan(0);
  await user.click(preview.getByRole('button', { name: /放大/ }));
  const currentPercent = Number(preview.getByLabelText('缩放比例').textContent?.match(/(\d+)\s*%/)?.[1]);
  expect(currentPercent).toBeGreaterThan(previousPercent);
  await user.click(preview.getByRole('button', { name: '上一页' }));
  await pageImage(2, original);
  expect(preview.getByLabelText('原文高亮')).toBeInTheDocument();
  await user.click(preview.getByRole('button', { name: '下一页' }));
  await pageImage(3, original);
  expect(fetcher.mock.calls.map(([path]) => path)).toEqual(expect.arrayContaining([
    `${documentPath}/preview?page=2`, `${documentPath}/preview?page=3`,
  ]));

  expect(review.getByText(parameter11.text)).toBeVisible();
  expect(review.getByText(parameter12.text)).toBeVisible();
  await user.click(review.getByRole('checkbox', { name: /确认.*(续接|相接)/ }));
  await user.click(review.getByRole('button', { name: '保留待核对' }));
  await waitFor(() => expect(decisions).toEqual([{ items: [{
    item_id: 31, action: 'KEEP_PENDING', continuation_confirmed: true, goods_owner: null,
  }] }]));
  expect(review.getByText(/归属待核对/)).toBeVisible();
});

test.each([
  { titleOnly: false, expectedPage: 3, expectedNotice: '疑难日期原行已定位' },
  { titleOnly: true, expectedPage: 2, expectedNotice: '只找到条款标题' },
])('AC-05/07 从截止日期条目区分原行与标题定位（$expectedNotice）', async (
  { titleOnly, expectedPage, expectedNotice },
) => {
  const { user, list } = await openReview({ titleOnly });
  await user.click(within(list).getByText('全部供货截止时间'));
  const original = await screen.findByRole('region', { name: /原件|原页/ });
  const preview = within(original);
  const review = within(await screen.findByRole('region', { name: /字段核对|核对内容/ }));
  await pageImage(expectedPage, original);
  expect(review.getByText(expectedNotice)).toBeVisible();
  if (titleOnly) {
    expect(review.queryByText(dateLine.text)).not.toBeInTheDocument();
  } else {
    expect(review.getByText(dateLine.text)).toBeVisible();
    expect(preview.getByLabelText('原文高亮')).toBeInTheDocument();
    await user.click(preview.getByRole('button', { name: '上一页' }));
    await pageImage(2, original);
  }
  expect(review.getByText(deliveryTitle.text)).toBeVisible();
  expect(review.getByRole('button', { name: '保留待核对' })).toBeEnabled();
});

test('AC-07 仅具备阅读操作的员工可以打开原件但看不到校准写入控制', async () => {
  const { user, list } = await openReview({ canReview: false });
  await user.click(within(list).getByText('产品参数续行'));
  const original = await screen.findByRole('region', { name: /原件|原页/ });
  await pageImage(3, original);
  const review = within(await screen.findByRole('region', { name: /字段核对|核对内容/ }));
  expect(review.getByText(parameter12.text)).toBeVisible();
  for (const label of [/^确认/, /^改正|^纠正/, /保留待核对/]) {
    expect(review.queryByRole('button', { name: label })).not.toBeInTheDocument();
  }
});

test('AC-08 资料详情逐项展示人工更正、系统重算、旧新值和时间', async () => {
  const { user } = await openDocument();
  await user.click(await screen.findByText(/^校准日志$/));
  const log = within(await screen.findByRole('region', { name: '校准日志' }));
  const amount = await log.findByText('合同总金额');
  expect(amount).toBeVisible();
  expect(log.getByText('预付款比例')).toBeVisible();
  expect(log.getByText('预付款', { exact: true })).toBeVisible();
  expect(log.getAllByText(/设备经办人/).length).toBeGreaterThanOrEqual(2);
  expect(log.getByText(/系统重算/)).toBeVisible();
  expect(log.getByText(/78(?:0[,.]?000|\s*万)/)).toBeVisible();
  expect(log.getByText(/18(?:0[,.]?000|\s*万)/)).toBeVisible();
  for (const entry of logs) {
    expect([...log.getAllByRole('time')].some((time) =>
      Date.parse(time.getAttribute('datetime') ?? '') === Date.parse(entry.created_at),
    )).toBe(true);
  }
});
