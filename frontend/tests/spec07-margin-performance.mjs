// 由父会话在独占生产栈与已布数据夹具中运行。结果只写计时及状态。
/* global URL, window */
import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { join } from 'node:path';
import { performance } from 'node:perf_hooks';
import process from 'node:process';

function required(key) {
  const value = process.env['MAKB_MARGIN_' + key];
  assert(value, '缺少 MAKB_MARGIN_' + key);
  return value;
}

const origin = new URL(required('ORIGIN'));
assert(origin.hostname === '127.0.0.1' && origin.pathname === '/', '需要独占本机生产栈');
const { chromium } = createRequire(import.meta.url)(required('PLAYWRIGHT'));
const workspace = required('WORKSPACE');
const buildEntry = required('BUILD_ENTRY');
assert(/^\/assets\/[^/]+\.js$/.test(buildEntry));
const report = { cold: [], first: [], region: [], pages: [], errors: [] };
const options = { executablePath: required('CHROME'), headless: true };
const pageTimeout = 30000;

function pageUrl(filters = {}) {
  const url = new URL('/business/margin', origin);
  Object.entries({ workspace, 'margin.q': 'PERF-', ...filters }).forEach(([key, value]) => url.searchParams.set(key, value));
  return url.href;
}

async function authenticate(browser) {
  const page = await browser.newPage();
  page.setDefaultTimeout(pageTimeout);
  await page.goto(new URL('/analysis/overview', origin).href);
  await page.getByLabel('用户名', { exact: true }).fill(required('USER'));
  await page.getByLabel('密码', { exact: true }).fill(required('PASSWORD'));
  await page.getByRole('button', { name: '登录', exact: true }).click();
  await page.getByRole('link', { name: /订单毛利/ }).waitFor();
  return page;
}

async function timed(page, filters, firstOrder, orderCount) {
  const started = performance.now();
  const [response] = await Promise.all([
    page.waitForResponse((item) => item.url().includes('/api/v1/margin/orders?')),
    page.goto(pageUrl(filters)),
  ]);
  assert.equal(response.status(), 200);
  const data = await response.json();
  assert.equal(data.total, orderCount);
  assert.equal(data.items[0].order_no, firstOrder);
  await page.getByRole('button', { name: firstOrder, exact: true }).waitFor();
  const entries = await page.evaluate(() => window.performance.getEntriesByType('resource').map((entry) => new URL(entry.name).pathname));
  assert(entries.includes(buildEntry), '当前 Chrome 未使用固定候选构建');
  return Math.round(performance.now() - started);
}

function p(values, percentile) {
  return [...values].sort((a, b) => a - b)[Math.ceil(percentile * values.length) - 1];
}

try {
  for (let index = 0; index < 20; index += 1) {
    const cold = performance.now();
    const browser = await chromium.launch(options);
    try {
      const ready = performance.now() - cold;
      const page = await authenticate(browser);
      report.cold.push({ ready, navigation: await timed(page, {}, 'PERF-000000', 50000) });
    } finally {
      await browser.close();
    }
  }
  const browser = await chromium.launch(options);
  try {
    const page = await authenticate(browser);
    for (const [group, filters, first, count] of [
      ['first', {}, 'PERF-000000', 50000],
      ['region', { 'margin.region': '华东' }, 'PERF-000000', 25000],
      ['pages', { 'margin.page': '51' }, 'PERF-004000', 50000],
    ]) {
      for (let index = 0; index < 105; index += 1) {
        const time = await timed(page, filters, first, count);
        if (index >= 5) report[group].push(time);
      }
    }
  } finally {
    await browser.close();
  }
  const cold = report.cold.map((entry) => entry.navigation);
  for (const [values, limits] of [[cold, [3000, 4000, 5000]], ...['first', 'region', 'pages'].map(
    (group) => [report[group], [800, 950, 1000]],
  )]) {
    assert(p(values, 0.95) <= limits[0] && p(values, 0.99) <= limits[1] && Math.max(...values) <= limits[2]);
  }
} catch (error) {
  report.errors.push({ name: error.name });
  throw error;
} finally {
  await writeFile(join(required('ARTIFACTS'), 'spec07-margin-browser-perf.json'), JSON.stringify(report, null, 2));
}
