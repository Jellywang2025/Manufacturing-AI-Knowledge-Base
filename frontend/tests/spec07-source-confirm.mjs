/* global process, URL, sessionStorage, location */
// 只在合成回环应用中执行。实际浏览器点击，服务端另核对资产与审计。
import assert from 'node:assert/strict';
import { readFileSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { join } from 'node:path';

const { chromium } = createRequire(import.meta.url)(process.env.MAKB_07_PLAYWRIGHT);
const origin = new URL(process.env.MAKB_07_URL);
assert.equal(origin.hostname, '127.0.0.1');
assert.equal(origin.protocol, 'http:');
const { token, reader, workspace, space } = JSON.parse(readFileSync(0, 'utf8'));
const dir = process.argv[2];
const browser = await chromium.launch({ executablePath: process.env.MAKB_07_CHROME, headless: true });
const page = await browser.newPage({ viewport: { width: 1440, height: 1000 }, locale: 'zh-CN' });
const button = (name) => page.getByRole('button', { name, exact: typeof name === 'string' });
const capture = (file) => page.screenshot({ path: join(dir, file + '.png'), animations: 'disabled' });
const api = origin.origin + '/api/v1/exploration/';
const writes = [];
page.on('request', (r) => {
  if (r.method() === 'POST' && [api + 'confirmations', api + 'assets'].includes(r.url())) {
    writes.push(r.url().slice(api.length));
  }
});
async function observe(path, trigger, status = 200) {
  const [response] = await Promise.all([
    page.waitForResponse((r) => r.url() === api + path), trigger.click(),
  ]);
  assert.equal(response.status(), status, path);
  return response.json();
}

try {
  page.setDefaultTimeout(16000);
  await page.addInitScript(({ host, value }) => {
    if (location.origin === host) sessionStorage.setItem('makb.session', value);
  }, { host: origin.origin, value: token });
  await page.goto(new URL('/knowledge/chat?workspace=' + workspace, origin).href);
  await page.getByRole('combobox', { name: '知识空间' }).selectOption(String(space));
  await page.getByPlaceholder(/例如，华东上月毛利/).fill('查 PACT-049 的凭证号 RV-3 原文');
  await observe('plan', button('查看查证计划'));
  const result = await observe('query', button('开始查证'));
  assert.equal(result.status, 'partial');
  assert(!result.saveable.includes('documents'));
  const quote = page.locator('.exploration-evidence li').filter({ hasText: '到货交接复核' })
    .getByRole('button', { name: /PACT-049.*第 1 页/ });
  assert(result.evidence.every((entry) => !entry.confirmable));
  assert(!result.confirmation);
  for (const label of ['review', 'reopened']) {
    await quote.click();
    const panel = page.getByRole('dialog', { name: '引用原文' });
    const context = panel.getByRole('region', { name: '原文上下文' });
    await context.getByText(/旧记载有误.*更正/s).waitFor();
    await panel.getByRole('img', { name: 'PACT-049.md，第 1 页' }).waitFor();
    await panel.getByLabel('原文高亮').waitFor();
    assert.equal(await page.getByRole('button', { name: /确认凭证归属|保存已确认|保存为指导书|保存为监控卡片/, includeHidden: true }).count(), 0);
    assert.equal(await panel.getByLabel('凭证事项').count(), 0);
    await capture(label);
    await page.keyboard.press('Escape');
    await panel.waitFor({ state: 'hidden' });
    assert.deepEqual(writes, []);
  }
  // 独立浏览器上下文。销售总监能阅读规则，没有这份指定个人原件的权限。
  const other = await browser.newPage({ viewport: { width: 1440, height: 1000 }, locale: 'zh-CN' });
  await other.addInitScript(({ host, value }) => {
    if (location.origin === host) sessionStorage.setItem('makb.session', value);
  }, { host: origin.origin, value: reader });
  await other.goto(new URL('/knowledge/chat?workspace=' + workspace, origin).href);
  await other.getByRole('combobox', { name: '知识空间' }).selectOption(String(space));
  await other.getByPlaceholder(/例如，华东上月毛利/).fill('查 PACT-049 的凭证号 RV-3 原文');
  await other.getByRole('button', { name: '查看查证计划' }).click();
  const [unavailable] = await Promise.all([
    other.waitForResponse((r) => r.url() === api + 'query'),
    other.getByRole('button', { name: '开始查证' }).click(),
  ]);
  assert.equal(unavailable.status(), 200);
  const hidden = await unavailable.json();
  assert(['restricted', 'missing'].includes(hidden.status));
  assert.deepEqual(hidden.evidence, []);
  assert(!hidden.follow_up && !hidden.saveable?.includes('documents'));
  await other.locator('.exploration-result').getByText(hidden.answer, { exact: true }).first().waitFor();
  assert(!/到货交接复核|ZXREV49|PACT-049\.md|收货凭证人工复核/.test(await other.locator('body').innerText()));
  await other.screenshot({ path: join(dir, 'reader.png'), animations: 'disabled' });
  await other.close();
  writeFileSync(join(dir, 'browser.json'), JSON.stringify({
    browser: browser.version(), query: result.status, writes, reopened: true,
    reader_isolated: true, reader_result: hidden.status,
  }));
} catch (error) {
  await capture('failed');
  throw error;
} finally {
  await browser.close();
}
