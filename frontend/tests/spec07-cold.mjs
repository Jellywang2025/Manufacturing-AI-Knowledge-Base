/* global location, sessionStorage, URL */
// 四个入口独立计时。登录与建厂已由本机 HTTP 驱动完成，Chrome 全新启动。
import assert from 'node:assert/strict';
import { appendFileSync, readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { join } from 'node:path';
import { performance } from 'node:perf_hooks';
import process from 'node:process';

const { chromium } = createRequire(import.meta.url)(process.env.MAKB_07_PLAYWRIGHT);
const { workspace, chair, fde, samples } = JSON.parse(readFileSync(0, 'utf8'));
const origin = new URL(process.env.MAKB_07_URL);
assert(origin.protocol === 'http:' && origin.hostname === '127.0.0.1' && !origin.username && !origin.password);
assert([1, 20].includes(samples) && Number.isInteger(workspace) && chair && fde);
const output = join(process.argv[2], 'cold.jsonl');
const entrypoints = [
  ['chat', '/knowledge/chat', '已保存路径', '/knowledge/spaces'],
  ['actions', '/business/external-actions', /一键全局熔断|解除全局熔断/, '/external-actions/control'],
  ['margin', '/business/margin', 'SO-001', '/margin/orders'],
  ['transfer', '/system/settings?settings.tab=transfer', '导入到当前工厂', '/transfer-pack/history'],
];

async function measure([name, path, label, endpoint], number) {
  const result = { name, number, samples };
  const url = new URL(path, origin);
  url.searchParams.set('workspace', workspace);
  const start = performance.now();
  let browser;
  try {
    browser = await chromium.launch({ executablePath: process.env.MAKB_07_CHROME, headless: true });
    const context = await browser.newContext({ locale: 'zh-CN', viewport: { width: 1440, height: 960 } });
    assert.deepEqual(await context.cookies(), []);
    result.ready = performance.now() - start;
    await context.addInitScript(({ target, token }) => {
      if (location.origin === target) sessionStorage.setItem('makb.session', token);
    }, { target: origin.origin, token: name === 'transfer' ? fde : chair });
    const page = await context.newPage();
    page.setDefaultTimeout(12000);
    const check = page.waitForResponse((r) => r.request().method() === 'GET'
      && new URL(r.url()).pathname === '/api/v1' + endpoint);
    const control = page.getByRole('button', { name: label, exact: typeof label === 'string' })
      .and(page.locator('button:enabled'));
    const startNavigation = performance.now();
    const [, response] = await Promise.all([
      page.goto(url.href, { waitUntil: 'commit' }), check,
      control.waitFor({ state: 'visible' }).then(() => { result.navigation = performance.now() - startNavigation; }),
    ]);
    assert.equal(response.status(), 200);
    assert.equal(new URL(page.url()).pathname, url.pathname);
    result.entry = await page.locator('script[type=module][src^="/assets/"]').first().getAttribute('src');
    assert.match(result.entry, /^\/assets\/[^/]+\.js$/);
    if (number === 1) await page.screenshot({ path: join(process.argv[2], name + '.png'), fullPage: true });
    return result;
  } catch (error) {
    result.error = error.name;
    throw error;
  } finally {
    appendFileSync(output, JSON.stringify(result) + '\n');
    await browser?.close();
  }
}

const summaries = [];
let entry;
for (const spec of entrypoints) {
  const rows = [];
  for (let number = 1; number <= samples; number++) {
    const result = await measure(spec, number);
    entry ??= result.entry;
    assert.equal(result.entry, entry);
    rows.push(result.navigation);
    if (samples === 20) assert(result.navigation <= 5000, spec[0] + ' 冷启动超过单笔上限');
  }
  rows.sort((a, b) => a - b);
  const quantile = (p) => rows[Math.ceil(p * rows.length) - 1];
  const summary = { group: spec[0], n: rows.length, p95: quantile(0.95), p99: quantile(0.99), max: rows.at(-1) };
  summaries.push(summary);
  if (samples === 20) assert(summary.p95 <= 3000 && summary.p99 <= 4000, spec[0] + ' 冷启动分位超限');
}
process.stdout.write(JSON.stringify({ entry, summaries }));
