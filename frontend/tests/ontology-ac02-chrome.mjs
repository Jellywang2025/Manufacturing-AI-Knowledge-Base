/* global window, document, performance, MutationObserver, requestAnimationFrame, setTimeout, clearTimeout */
import assert from 'node:assert/strict';
import { mkdir, writeFile } from 'node:fs/promises';
import { resolve, join } from 'node:path';
import process from 'node:process';
import { pathToFileURL } from 'node:url';

const required = (key) => {
  assert(process.env[key], `正式 Chrome 缺少 ${key}`);
  return process.env[key];
};
const origin = required('MAKB_AC02_ORIGIN');
const output = resolve(required('MAKB_E2E_ARTIFACTS'));
const mode = required('MAKB_AC02_MODE');
await mkdir(output, { recursive: true });
const runtime = await import(pathToFileURL(resolve(required('MAKB_E2E_PLAYWRIGHT'))).href);
const browser = await runtime.chromium.launch({ executablePath: required('MAKB_E2E_CHROME'), headless: true });
const evidence = { mode, chrome: browser.version(), samples: {}, checkpoints: [] };

async function signIn(role, path) {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.setDefaultTimeout(15_000);
  const response = await page.goto(`${origin}${path}`);
  assert.equal(response.status(), 200);
  await page.getByLabel('用户名', { exact: true }).fill(required(`MAKB_AC02_${role}`));
  await page.getByLabel('密码', { exact: true }).fill(required(`MAKB_AC02_${role}_PASSWORD`));
  await page.getByRole('button', { name: '登录', exact: true }).click();
  await page.getByRole('button', { name: '个人中心' }).waitFor();
  await page.getByText(required('MAKB_AC02_WORKSPACE'), { exact: true }).first().waitFor();
  return page;
}

async function selectMetrics(page, labels) {
  const selection = page.getByRole('combobox', { name: '已签字裁决卡' });
  for (const label of labels) {
    await selection.click();
    await page.getByRole('option', { name: label, exact: true }).click();
  }
  await selection.press('Escape');
}

async function startOnClick(page, caption) {
  await page.evaluate((label) => {
    window.ac02Started = undefined;
    const observe = (event) => {
      if (event.target.closest('button')?.innerText.trim() !== label) return;
      window.ac02Started = performance.now();
      document.removeEventListener('click', observe, true);
    };
    document.addEventListener('click', observe, true);
  }, caption);
}

async function measureTrend(page, expected, strict = false) {
  const button = page.getByRole('button', { name: '查询趋势', exact: true });
  const plotSelector = '[aria-label="指标趋势结果"] .analysis-chart-canvas svg';
  await startOnClick(page, '查询趋势');
  const observed = page.evaluate((selector) => new Promise((resolve, reject) => {
    const prior = document.querySelector(selector);
    const timer = setTimeout(() => { observer.disconnect(); reject(new Error('趋势图未完成绘制')); }, 15_000);
    const observer = new MutationObserver(() => {
      const plot = document.querySelector(selector);
      if (window.ac02Started === undefined || !plot || plot === prior || !plot.querySelector('path')) return;
      observer.disconnect();
      clearTimeout(timer);
      requestAnimationFrame(() => {
        if (plot.getBoundingClientRect().height <= 0) { reject(new Error('趋势图不可见')); return; }
        resolve(performance.now() - window.ac02Started);
      });
    });
    observer.observe(document.body, { childList: true, subtree: true });
  }), plotSelector).then((milliseconds) => ({ milliseconds }), (error) => ({ error }));
  const reply = page.waitForResponse((response) => response.url().endsWith('/ontology/metrics/series')
    && response.request().method() === 'POST', { timeout: 15_000 });
  await button.click();
  const response = await reply;
  assert.equal(response.status(), 200);
  const series = await response.json();
  assert.deepEqual(series.map((item) => item.name), expected);
  if (strict) {
    const cents = (value) => {
      const [whole, fraction = ''] = value.split('.');
      return BigInt(whole) * 100n + BigInt(fraction.padEnd(2, '0'));
    };
    const sums = series.map((item) => item.points.reduce((total, point) => total + cents(point.value), 0n));
    const totals = expected.length === 1 ? [20_000_000n] : [1_500_050_000n, 1_000_050_000n];
    assert.deepEqual(sums, totals);
  }
  const rendered = await observed;
  if (rendered.error) throw rendered.error;
  return rendered.milliseconds;
}

async function measureLayout(page, count, edges) {
  const canvas = page.getByLabel('业务对象关系画布');
  await page.waitForFunction(({ count, edges }) => {
    const graph = document.querySelector('[data-layout-revision]');
    return graph?.querySelectorAll('.react-flow__node').length === count
      && graph.querySelectorAll('.react-flow__edge').length === edges;
  }, { count, edges });
  assert.equal(await canvas.locator('.react-flow__node').count(), count);
  assert.equal(await canvas.locator('.react-flow__edge').count(), edges);
  const initial = await canvas.locator('.react-flow__node').evaluateAll((nodes) => nodes.map((node) => node.style.transform));
  const prior = await canvas.getAttribute('data-layout-revision');
  await startOnClick(page, '自动排布');
  await page.getByRole('button', { name: '自动排布', exact: true }).click();
  const rendered = await page.waitForFunction(({ prior, count, initial }) => {
    const canvas = document.querySelector('[data-layout-revision]');
    if (!canvas || canvas.dataset.layoutRevision === prior || window.ac02Started === undefined) return false;
    const nodes = [...canvas.querySelectorAll('.react-flow__node')];
    return nodes.length === count && nodes.every((node) => node.classList.contains('draggable'))
      && nodes.some((node, index) => node.style.transform !== initial[index]) && performance.now() - window.ac02Started;
  }, { prior, count, initial }, { timeout: 15_000 });
  return rendered.jsonValue();
}

const nearestRank = (sorted, percentile) => sorted[Math.ceil(sorted.length * percentile) - 1];

async function sampleGroup(name, operation, limits) {
  const group = { cold: null, warmup: [], formal: [], limits, firstFailure: null };
  evidence.samples[name] = group;
  async function sample(phase, index) {
    try {
      const milliseconds = await operation();
      return { milliseconds, overHardLimit: milliseconds > limits[2] };
    } catch (error) {
      const failure = { phase, index, error: String(error) };
      group.firstFailure ??= failure;
      return failure;
    }
  }
  group.cold = await sample('cold', 1);
  for (let i = 1; i <= 5; i += 1) group.warmup.push(await sample('warmup', i));
  for (let i = 1; i <= 100; i += 1) {
    group.formal.push(await sample('formal', i));
    if ([group.cold, ...group.warmup, ...group.formal].filter((entry) => entry.error).length >= 3) break;
  }
  const sorted = group.formal.map((item) => item.milliseconds ?? Infinity).sort((a, b) => a - b);
  group.p95 = nearestRank(sorted, .95);
  group.p99 = nearestRank(sorted, .99);
  group.max = sorted.at(-1);
  group.pass = group.formal.length === 100 && group.p95 <= limits[0] && group.p99 <= limits[1] && group.max <= limits[2];
}

try {
  if (mode === 'performance') {
    const graph = await signIn('ADMIN', '/data/mapping');
    await sampleGroup('graph-100-200', async () => {
      await graph.reload();
      return measureLayout(graph, 100, 200);
    }, [1000, 1500, 2000]);
    const metrics = await signIn('CHAIR', '/data/metrics');
    await selectMetrics(metrics, ['负载交付数量（件）']);
    await sampleGroup('delivery-100000', () => measureTrend(metrics, ['交付数量'], true), [3000, 4000, 5000]);
    await metrics.reload();
    await selectMetrics(metrics, ['负载签约额（元）', '负载净回款额（元）']);
    await sampleGroup('contract-receipts-100000', () => measureTrend(metrics, ['签约额', '净回款额'], true), [3000, 4000, 5000]);
    assert(Object.values(evidence.samples).every((group) => group.pass), '性能样本未满足冻结门槛');
  } else {
    const graph = await signIn('ADMIN', '/data/mapping');
    const canvas = graph.getByLabel('业务对象关系画布');
    const node = canvas.locator('.react-flow__node').filter({ hasText: '发票台账复核记录' });
    await node.waitFor();
    const original = await node.getAttribute('style');
    await node.hover();
    const bounds = await node.boundingBox();
    assert(bounds);
    await graph.mouse.move(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2);
    await graph.mouse.down();
    await graph.mouse.move(bounds.x + bounds.width / 2 + 35, bounds.y + bounds.height / 2 + 20, { steps: 5 });
    await graph.mouse.up();
    assert.notEqual(await node.getAttribute('style'), original);
    await measureLayout(graph, 10, 9);
    evidence.checkpoints.push('画布拖拽与自动排布');
    await graph.screenshot({ path: join(output, 'ac02-graph.png') });
    const finance = await signIn('FINANCE', '/data/forms');
    await finance.getByRole('button', { name: '填写', exact: true }).click();
    await finance.getByLabel('发票编号', { exact: true }).fill('HX-INV01');
    await finance.getByLabel('复核金额（元）', { exact: true }).fill('1200000.00');
    await finance.getByLabel('复核日期', { exact: true }).fill(new Date().toLocaleDateString('sv-SE', { timeZone: 'Asia/Shanghai' }));
    await finance.getByLabel('复核结果', { exact: true }).click();
    await finance.getByRole('option', { name: '一致', exact: true }).click();
    await finance.getByRole('button', { name: '提交补录', exact: true }).click();
    await finance.getByText('补录已登记', { exact: true }).waitFor();
    await finance.getByRole('button', { name: '补录历史', exact: true }).click();
    await finance.getByRole('button', { name: '查看详情', exact: true }).click();
    await finance.getByText('HX-INV01', { exact: true }).waitFor();
    evidence.checkpoints.push('财务专员真实轻表单补录与回查');
    await finance.screenshot({ path: join(output, 'ac02-form.png') });
    const metrics = await signIn('CHAIR', '/data/metrics');
    await selectMetrics(metrics, ['华兴签约额（元）', '华兴净回款额（元）']);
    await measureTrend(metrics, ['签约额', '净回款额']);
    evidence.checkpoints.push('华兴同一工作空间签约额和净回款双曲线');
    await metrics.screenshot({ path: join(output, 'ac02-metrics.png') });
  }
} catch (error) {
  evidence.failure = String(error);
  throw error;
} finally {
  await writeFile(join(output, `ac02-${mode}-evidence.json`), JSON.stringify(evidence, null, 2));
  await browser.close();
}
