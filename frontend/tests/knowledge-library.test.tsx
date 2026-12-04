import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, test, vi } from 'vitest';
import { App } from '../src/app/App';

const spaceName = '生产设备交付';
const filename = '设备验收交接.pdf';
const documentsPath = '/api/v1/knowledge/spaces/11/documents';

async function openLibrary(documents: object[] = []) {
  // 固定会话和资料记录只供界面渲染，资料权限由后端真实应用的契约测试验证。
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    switch (path) {
      case '/api/v1/auth/me':
        return Response.json({
          user_id: 17, workspace_id: 1, is_fde_admin: false, username: '设备经办人',
          permissions: ['knowledge:read', 'knowledge:upload', 'knowledge:download'],
          role_ids: [1], role_names: ['设备经办人'], dept_id: 2, dept_descendants: [],
        });
      case '/api/v1/workspaces':
        return Response.json([{ id: 1, code: 'factory-a', name: '资料权限验收厂' }]);
      case '/api/v1/system/depts':
        return Response.json([{ id: 2, name: '设备部', parent_id: null, ancestors: '0' }]);
      case '/api/v1/system/users':
        return Response.json([{ id: 17, username: '设备经办人', dept_id: 2, role_ids: [1] }]);
      case '/api/v1/knowledge/spaces':
        return Response.json([{ id: 11, name: spaceName }]);
      case documentsPath:
        return Response.json(documents);
      case '/api/v1/knowledge/documents/21':
        return Response.json(documents[0]);
      default:
        throw new Error(`企业资料库测试收到未预期的请求 ${path}`);
    }
  }));
  sessionStorage.setItem('makb.session', 'library-fixture-session');
  render(<MemoryRouter initialEntries={['/analysis/overview']}><App /></MemoryRouter>);
  const user = userEvent.setup();
  await user.click(await screen.findByRole('link', { name: '企业资料库' }));
  expect(await screen.findByRole('heading', { name: '企业资料库', level: 1 })).toBeVisible();
  return user;
}

async function openUpload() {
  const user = await openLibrary();
  const upload = await within(screen.getByRole('main')).findByRole('button', {
    name: /上传(文件|资料|文档)/,
  });
  await user.click(upload);
}

test('AC-03 普通员工上传时明示并默认勾选本人可读', async () => {
  await openUpload();
  const selfRead = await screen.findByRole('checkbox', { name: /(本人|自己).*(可读|阅读)/ });
  expect(selfRead).toBeVisible();
  expect(selfRead).toBeChecked();
});

test('AC-03 上传界面用业务名称提供四种文件授权范围', async () => {
  await openUpload();
  for (const label of ['全公司', '按部门', '指定个人', '组合']) {
    expect(await screen.findByText(new RegExp(`^${label}(?:$|[（(])`))).toBeInTheDocument();
  }
});

test('AC-04 资料库对有效状态或版本不明的可读文件醒目标明取材限制', async () => {
  const user = await openLibrary([{
    id: 21, filename, version: null, status: 'UNKNOWN',
    can_read: true, can_download: true, excluded_from_formal_qa: true,
  }]);
  const main = within(screen.getByRole('main'));
  const entry = await main.findByText(filename);
  if (!screen.queryByText('未作为正式问答依据')) await user.click(entry);
  expect(await screen.findByText('未作为正式问答依据')).toBeVisible();
});
