// 父会话在独占本机生产栈运行。凭据只进入本机登录请求和浏览器会话。
/* global URL, window, document, Buffer */
import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import { request } from 'node:http';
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
assert(origin.protocol === 'http:' && origin.hostname === '127.0.0.1' && origin.pathname === '/'
  && !origin.username && !origin.password, '需要独占本机生产栈');
const { chromium } = createRequire(import.meta.url)(required('PLAYWRIGHT'));
const workspace = required('WORKSPACE');
const transferOnly = process.argv[2] === '--transfer';
const smoke = process.env.MAKB_07_MODE === 'smoke';
assert(process.argv.length === 2 || (transferOnly && process.argv.length === 3));
const buildEntry = required('BUILD_ENTRY');
assert(/^\/assets\/[^/]+\.js$/.test(buildEntry));
const report = { mode: smoke ? 'smoke' : 'sample', cold: [], first: [], region: [], pages: [], errors: [] };
const options = { executablePath: required('CHROME'), headless: true };
const pageTimeout = 30000;

function pageUrl(filters = {}) {
  const url = new URL('/business/margin', origin);
  Object.entries({ workspace, 'margin.q': 'PERF-', ...filters }).forEach(([key, value]) => url.searchParams.set(key, value));
  return url.href;
}

function fixtureSession() {
  const payload = JSON.stringify({ username: required('USER'), password: required('PASSWORD') });
  return new Promise((resolve, reject) => {
    const call = request(new URL('/api/v1/auth/login', origin), {
      method: 'POST', agent: false, timeout: pageTimeout,
      headers: { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(payload) },
    }, (response) => {
      let body = '';
      response.setEncoding('utf8');
      response.on('data', (chunk) => { body += chunk; });
      response.on('error', () => reject(new Error('夹具登录读取失败')));
      response.on('end', () => {
        try {
          const session = JSON.parse(body);
          if (response.statusCode === 200 && session.access_token && !session.must_change_password) {
            resolve(session.access_token);
          } else reject(new Error('夹具账号未就绪'));
        } catch {
          reject(new Error('夹具登录响应无效'));
        }
      });
    });
    call.on('error', () => reject(new Error('夹具登录未完成')));
    call.on('timeout', () => call.destroy());
    call.end(payload);
  });
}

async function blankContext(browser, token) {
  const context = await browser.newContext();
  assert.deepEqual(await context.cookies(), []);
  const ready = performance.now();
  await context.addInitScript(({ target, credential }) => {
    if (window.location.origin === target) {
      window.sessionStorage.setItem('makb.session', credential);
      window.performance.setResourceTimingBufferSize(2000);
    }
  }, { target: origin.origin, credential: token });
  const page = await context.newPage();
  page.setDefaultTimeout(pageTimeout);
  return { page, ready };
}

const listResponse = (response) => {
  const url = new URL(response.url());
  return url.pathname === '/api/v1/margin/orders' && !url.searchParams.has('order_no');
};

async function assertList(response, firstOrder, count) {
  assert.equal(response.status(), 200);
  const data = await response.json();
  assert.equal(data.total, count);
  assert.equal(data.items[0].order_no, firstOrder);
}

async function checkBuild(page) {
  const built = await page.evaluate((entry) => window.performance.getEntriesByType('resource')
    .some((resource) => new URL(resource.name).pathname === entry), buildEntry);
  assert(built, '当前 Chrome 未使用固定候选构建');
}

async function navigate(page, filters, firstOrder, count) {
  const response = page.waitForResponse(listResponse);
  const ready = page.getByRole('button', { name: firstOrder, exact: true }).and(page.locator('button:enabled')).waitFor();
  const start = performance.now();
  await page.goto(pageUrl(filters), { waitUntil: 'commit' });
  await ready;
  const navigation = performance.now() - start;
  await assertList(await response, firstOrder, count);
  return navigation;
}

async function navigateTransfer(page) {
  const url = new URL('/system/settings', origin);
  url.searchParams.set('workspace', workspace);
  url.searchParams.set('settings.tab', 'transfer');
  const history = page.waitForResponse((response) => new URL(response.url()).pathname === '/api/v1/transfer-pack/history');
  const ready = page.getByRole('button', { name: '导入到当前工厂', exact: true }).and(page.locator('button:enabled')).waitFor();
  const start = performance.now();
  await page.goto(url.href, { waitUntil: 'commit' });
  await ready;
  const navigation = performance.now() - start;
  assert.equal((await history).status(), 200);
  return navigation;
}

async function refreshList(page, firstOrder, count) {
  const threshold = await page.evaluate(() => window.performance.now());
  const response = page.waitForResponse(listResponse);
  await page.locator('.business-table').getByRole('img', { name: 'reload' }).click();
  const measured = await page.waitForFunction(({ after, order }) => {
    const request = window.performance.getEntriesByType('resource').find((entry) => {
      const url = new URL(entry.name);
      return entry.startTime >= after && url.pathname === '/api/v1/margin/orders'
        && !url.searchParams.has('order_no');
    });
    if (!request || document.querySelector('.business-table .ant-spin-spinning')) return false;
    const button = [...document.querySelectorAll('.business-table tbody button')]
      .find((item) => item.textContent === order && !item.disabled && item.getClientRects().length > 0);
    return button ? window.performance.now() - request.startTime : false;
  }, { after: threshold, order: firstOrder }, { timeout: pageTimeout, polling: 'raf' });
  const elapsed = await measured.jsonValue();
  await measured.dispose();
  await assertList(await response, firstOrder, count);
  return elapsed;
}

function percentile(values, quantile) {
  return [...values].sort((a, b) => a - b)[Math.ceil(quantile * values.length) - 1];
}

const groups = [
  ['first', {}, 'PERF-000000', 50000],
  ['region', { 'margin.region': '华东' }, 'PERF-000000', 25000],
  ['pages', { 'margin.page': '51' }, 'PERF-004000', 50000],
];

try {
  // 单独在 Node 请求中建立真实本地会话。冷态 Chrome 从空 Profile 起，不预访业务站点。
  const token = await fixtureSession();
  for (let index = 0; index < (smoke ? 1 : 20); index += 1) {
    const start = performance.now();
    let browser;
    try {
      browser = await chromium.launch(options);
      const { page, ready } = await blankContext(browser, token);
      const navigation = transferOnly ? await navigateTransfer(page) : await navigate(page, {}, 'PERF-000000', 50000);
      await checkBuild(page);
      report.cold.push({ ready: ready - start, navigation });
    } catch (error) {
      report.errors.push({ group: 'cold', index, name: error.name });
    } finally {
      await browser?.close();
    }
  }
  if (!transferOnly) {
    const browser = await chromium.launch(options);
    try {
      const { page } = await blankContext(browser, token);
      for (const [group, filters, first, count] of groups) {
        await navigate(page, filters, first, count);
        await checkBuild(page);
        for (let index = 0; index < (smoke ? 1 : 105); index += 1) {
          try {
            const time = await refreshList(page, first, count);
            if (smoke || index >= 5) report[group].push(time);
          } catch (error) {
            report.errors.push({ group, index, name: error.name });
          }
        }
      }
    } finally {
      await browser.close();
    }
  }
  const cold = report.cold.map((entry) => entry.navigation);
  assert.equal(report.errors.length, 0);
  for (const [values, count, limits] of [[cold, 20, [3000, 4000, 5000]], ...(transferOnly ? [] : groups).map(
    ([group]) => [report[group], 100, [800, 950, 1000]],
  )]) {
    assert.equal(values.length, smoke ? 1 : count);
    if (smoke) continue;
    assert(percentile(values, 0.95) <= limits[0] && percentile(values, 0.99) <= limits[1] && Math.max(...values) <= limits[2]);
  }
} finally {
  await writeFile(join(required('ARTIFACTS'), transferOnly ? 'spec07-transfer-browser-perf.json' : 'spec07-margin-browser-perf.json'), JSON.stringify(report, null, 2));
}
