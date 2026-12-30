/* global process, URL, sessionStorage, location, performance */
// 由 backend/tests/spec07_production.py 在同一华兴空间调用，只使用登录后的公开界面。
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { join } from 'node:path';

const { chromium } = createRequire(import.meta.url)(process.env.MAKB_07_PLAYWRIGHT);
const origin = new URL(process.env.MAKB_07_URL);
assert.equal(origin.hostname, '127.0.0.1');
assert.equal(origin.protocol, 'http:');
const { workspace, token, space, terms, question } = JSON.parse(readFileSync(0, 'utf8'));
const folder = process.argv[2];
const browser = await chromium.launch({ executablePath: process.env.MAKB_07_CHROME, headless: true });
const page = await browser.newPage({ viewport: { width: 1440, height: 960 }, locale: 'zh-CN' });
const timings = {};
const button = (name) => page.getByRole('button', { name, exact: typeof name === 'string' });
const capture = (name) => page.screenshot({ path: join(folder, name + '.png'), fullPage: true });
const post = async (path, code, act) => {
  const [response] = await Promise.all([
    page.waitForResponse((result) => result.url() === origin.origin + '/api/v1' + path
      && result.request().method() === 'POST'), act(),
  ]);
  assert.equal(response.status(), code, path + ' 返回 ' + response.status());
  return response.json();
};

try {
  page.setDefaultTimeout(18000);
  await page.addInitScript(({ host, value }) => {
    if (location.origin === host) sessionStorage.setItem('makb.session', value);
  }, { host: origin.origin, value: token });
  const url = new URL('/knowledge/chat', origin);
  url.searchParams.set('workspace', String(workspace));
  await page.goto(url.href);
  await page.getByRole('combobox', { name: '知识空间' }).selectOption(String(space));
  await page.getByPlaceholder(/例如，华东上月毛利/).fill(question);
  const planStart = performance.now();
  const plan = await post('/exploration/plan', 200, () => button('查看查证计划').click());
  await button('开始查证').waitFor();
  timings.plan = performance.now() - planStart;
  assert.deepEqual(plan.plan.map((item) => item.tool).sort(), ['documents', 'draft_stop', 'margin']);
  const queryStart = performance.now();
  const result = await post('/exploration/query', 200, () => button('开始查证').click());
  await page.getByRole('region', { name: 'STOP 提案草稿' }).getByText(/HX-SO-CASH-A.*暂停发货/).waitFor();
  timings.query = performance.now() - queryStart;
  assert(['ok', 'partial'].includes(result.status));
  assert(result.answer.includes('加急'));
  const metric = result.metrics.filter((row) => row.code === 'margin_change');
  assert.equal(metric.length, 1);
  assert.match(metric[0].value, /^-45000(?:\.0+)?$/);
  assert(result.evidence.some((row) => row.document_id === terms && row.page_no > 0 && row.bbox?.length === 4
    && row.excerpt?.includes('万分之五')));
  await capture('mixed');
  for (const [kind, label] of [['guide', '指导书'], ['monitor', '监控卡片']]) {
    const title = '华兴 · 华东损耗复核' + label;
    await button('保存为' + label).click();
    const form = page.getByRole('dialog', { name: '保存' + label, exact: true });
    await form.getByRole('textbox', { name: '名称', exact: true }).fill(title);
    if (kind === 'monitor') await form.getByRole('checkbox', { name: /委托系统每日/ }).check();
    const started = performance.now();
    const asset = await post('/exploration/assets', 201, () => form.getByRole('button', { name: /^保\s*存$/ }).click());
    const detail = await page.request.get(new URL('/api/v1/exploration/assets/' + asset.id, origin).href, {
      headers: { Authorization: 'Bearer ' + token, 'X-Workspace-Id': String(workspace) },
    });
    assert.equal(detail.status(), 200);
    assert.equal((await detail.json()).title, title);
    timings[kind] = performance.now() - started;
  }
  const receipt = await post('/exploration/drafts', 201, () => button('提交责任人确认').click());
  const proposal = receipt.proposal_id;
  assert(Number.isInteger(proposal));
  await page.getByRole('link', { name: '查看待人工确认的提案' }).click();
  await page.waitForURL((current) => current.pathname === '/business/inbox'
    && current.searchParams.get('proposal') === String(proposal));
  const approve = page.getByRole('region', { name: '拍板处置' }).getByRole('button', { name: /^批\s*准$/ });
  await approve.waitFor();
  assert.equal(new URL(page.url()).searchParams.get('proposal'), String(proposal));
  await capture('pending');
  const decision = await post('/harness/proposals/' + proposal + '/decisions', 200,
    () => approve.click());
  assert.equal(decision.status, 'approved');
  assert(decision.event_id);
  await page.getByText(/已批准|已通过|已处置/).first().waitFor();
  await capture('approved');
  process.stdout.write(JSON.stringify({ workspace, proposal, approved: true, event: decision.event_id, timings }));
} catch (error) {
  await capture('failure').catch(() => {});
  throw error;
} finally {
  await browser.close();
}
