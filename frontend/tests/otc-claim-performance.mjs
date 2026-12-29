// 在同一华兴工作空间的生产构建和真实 PostgreSQL 上执行，使用安装版 Chrome。
// 默认跑正式 100 + 100 组。显式 smoke 仅用于连通性调试，报告中单列。
/* global document, Element, MutationObserver, performance, process, requestAnimationFrame, sessionStorage, setTimeout, URL, window */
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { writeFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { randomUUID } from 'node:crypto';
import { createInterface } from 'node:readline';
import { setTimeout as delay } from 'node:timers/promises';
import { clearTimeout } from 'node:timers';

const env = (name) => {
  const value = process.env[`MAKB_OTC_${name}`];
  assert(value, `缺少 MAKB_OTC_${name}`);
  return value;
};
const origin = new URL(env('ORIGIN'));
assert(origin.hostname === '127.0.0.1' && origin.pathname === '/', '需要本机生产 Web 服务');
const requiredEntry = env('BUILD_ENTRY');
assert(/^\/assets\/[^/]+\.js$/.test(requiredEntry), '需要本轮生产构建的入口脚本路径');
const workspace = env('WORKSPACE');
const dedicatedDirectory = env('ARTIFACTS');
const smoke = process.env.MAKB_OTC_MODE === 'smoke';
const journey = process.env.MAKB_OTC_MODE === 'journey';
assert(!process.env.MAKB_OTC_MODE || smoke || journey, 'MAKB_OTC_MODE 只允许省略、smoke 或 journey');
const resultPath = new URL('/analysis/commitments', origin);
resultPath.searchParams.set('workspace', workspace);
const { chromium } = createRequire(import.meta.url)(env('PLAYWRIGHT'));
const browser = await chromium.launch({ executablePath: env('CHROME'), headless: true });
const tag = randomUUID().slice(0, 12);
const report = {
  mode: journey ? 'journey' : smoke ? 'smoke' : 'formal',
  workspace, tag, buildEntry: requiredEntry, cold: [], warmup: [], single: [], concurrent: [],
  thresholds: { single: [1000, 1500, 2000], concurrent: [2000, 3000, 5000] },
  errors: [],
};

const save = () => writeFile(`${dedicatedDirectory}/otc-performance-${tag}.json`, JSON.stringify(report, null, 2));
const button = (page, name) => page.getByRole('button', { name, exact: true });
const checkedJson = async (response, status) => {
  assert.equal(response.status(), status, `HTTP ${response.status()}，预期 ${status}`);
  return response.json();
};

async function login(suffix, tab = '第三方代付认领', permission = 'otc:claim:write') {
  const page = await browser.newPage();
  const started = performance.now();
  const document = await page.goto(resultPath.href);
  assert.equal(document?.status(), 200);
  await page.getByLabel('用户名', { exact: true }).fill(env(`USER_${suffix}`));
  await page.getByLabel('密码', { exact: true }).fill(env(`PASSWORD_${suffix}`));
  await button(page, '登录').click();
  await page.getByRole('heading', { name: '对外交付承诺与代付认领' }).waitFor();
  await page.getByRole('tab', { name: tab, exact: true }).click();
  await page.getByLabel('筛选列表', { exact: true }).waitFor();
  const initial = await page.evaluate(() => performance.getEntriesByType('resource').map((entry) => new URL(entry.name).pathname));
  assert(initial.includes(requiredEntry), 'Chrome 未加载本轮生产入口');
  const auth = await page.evaluate(() => ({
    Authorization: `Bearer ${sessionStorage.getItem('makb.session')}`,
  }));
  assert.notEqual(auth.Authorization, 'Bearer null');
  const headers = { ...auth, 'X-Workspace-Id': workspace };
  const profile = await checkedJson(await page.request.get(new URL('/api/v1/auth/me', origin).href, { headers }), 200);
  assert.equal(String(profile.workspace_id), workspace);
  assert(profile.permissions.includes(permission));
  report.cold.push({ session: suffix, loginAndRouteMs: performance.now() - started });
  return { page, headers };
}

const api = (path) => new URL('/api/v1/otc' + path, origin).href;

function observeLocks() {
  env('OBSERVE_DATABASE_URL');
  const child = spawn(env('PROBE_PYTHON'), ['-B', env('PROBE_SCRIPT')], {
    stdio: ['ignore', 'pipe', 'ignore'], windowsHide: true,
  });
  const byReceipt = new Map();
  const lines = createInterface({ input: child.stdout });
  let ready = false;
  let failed = false;
  lines.on('line', (line) => {
    const entry = JSON.parse(line);
    if (entry.type === 'ready') ready = true;
    if (entry.type === 'wait') byReceipt.set(entry.receipt, entry);
    if (entry.type === 'error') failed = true;
  });
  child.once('error', () => { failed = true; });
  child.once('exit', () => { failed = true; });
  return {
    async ready() {
      const expires = Date.now() + 5000;
      while (!ready && !failed && Date.now() < expires) await delay(20);
      assert(ready && !failed, '真实 PostgreSQL 行锁观察器未就绪');
    },
    async evidence(receipt, started, replied) {
      const expires = Date.now() + 500;
      while (!byReceipt.has(receipt) && !failed && Date.now() < expires) await delay(10);
      const observation = byReceipt.get(receipt);
      assert(!failed && observation && observation.blockers.length, '缺少该流水的真实 PostgreSQL 等锁证据');
      assert(observation.observedAt >= started && observation.observedAt <= replied,
        '数据库等锁证据不在两个浏览器请求的重叠区间');
      return observation;
    },
    close() { lines.close(); child.kill(); },
  };
}

async function pairedRequests(first, second, receiptId) {
  const url = api(`/bank-receipts/${receiptId}/claims`);
  const arrivals = [];
  let release;
  let releasedAt;
  const both = new Promise((resolve) => { release = resolve; });
  const timeout = setTimeout(() => release(false), 8000);
  const route = async (requestRoute) => {
    if (requestRoute.request().method() !== 'POST') return requestRoute.continue();
    arrivals.push(Date.now());
    if (arrivals.length === 2) {
      releasedAt = Date.now();
      release(true);
    }
    if (await both) await requestRoute.continue();
    else await requestRoute.abort();
  };
  await Promise.all([first.page.route(url, route), second.page.route(url, route)]);
  return {
    evidence() {
      assert.equal(arrivals.length, 2, '两个浏览器请求未同时就绪');
      return { arrivals, releasedAt };
    },
    async close() {
      clearTimeout(timeout);
      release(false);
      await Promise.all([first.page.unroute(url, route), second.page.unroute(url, route)]);
    },
  };
}

async function openClaim({ page }, number, evidence, contracts, amounts = contracts.map((contract) => contract.amount)) {
  await page.getByLabel('筛选列表', { exact: true }).fill(number);
  await button(page, number).click();
  await button(page, '拆单认领').click();
  const drawer = page.getByRole('dialog', { name: '第三方代付拆单认领', exact: true });
  assert(Math.abs(await drawer.evaluate((element) => element.getBoundingClientRect().width) - 720) <= 0.5, '认领抽屉宽度应为 720 ± 0.5 CSS px');
  await page.getByLabel('代付委托依据', { exact: true }).fill(evidence);
  for (const [index, contract] of contracts.entries()) {
    const field = page.getByRole('combobox', { name: `合同 ${index + 1}`, exact: true });
    await field.fill(contract.contract_no);
    const choice = page.getByRole('option', { name: new RegExp(`^${contract.contract_no} · `) });
    await choice.click();
    await page.locator(`[data-otc-contract="合同 ${index + 1}"][data-otc-contract-id="${contract.contract_id}"]`)
      .waitFor();
    await page.getByLabel(`分摊金额 ${index + 1}（元）`, { exact: true }).fill(amounts[index]);
  }
  // 同一 Chrome 文档内由提交点击触发，待界面提交结果后再采下一帧。
  await page.evaluate(() => {
    window.makbOtcMeasurement = new Promise((resolve) => {
      document.addEventListener('click', function observeClick(event) {
        const target = event.target instanceof Element && event.target.closest('button');
        if (!target || target.textContent.trim() !== '提交拆单认领') return;
        document.removeEventListener('click', observeClick, true);
        const start = performance.now();
        const observer = new MutationObserver(() => {
          const result = document.querySelector('[data-otc-result]');
          if (!result) return;
          observer.disconnect();
          requestAnimationFrame(() => requestAnimationFrame(() => resolve({
            result: result.getAttribute('data-otc-result'),
            startedAt: performance.timeOrigin + start,
            elapsedMs: performance.now() - start,
          })));
        });
        observer.observe(document.body, { childList: true, subtree: true, attributes: true });
      }, true);
    });
  });
}

async function submit({ page }, receiptId) {
  const response = page.waitForResponse((reply) => reply.url() === api(`/bank-receipts/${receiptId}/claims`)
    && reply.request().method() === 'POST', { timeout: 10_000 });
  const [reply] = await Promise.all([response, button(page, '提交拆单认领').click()]);
  const repliedAt = Date.now();
  const timing = (await reply.allHeaders())['server-timing'];
  const lock = /(?:^|,\s*)otc_receipt_lock;dur=([\d.]+)/.exec(timing ?? '');
  const measured = await page.evaluate(() => Promise.race([
    window.makbOtcMeasurement,
    new Promise((_, reject) => setTimeout(() => reject(new Error('界面未在十秒内显示结果')), 10_000)),
  ]));
  assert(lock, '缺少含数据库往返的流水行锁取得时间');
  return { ...measured, repliedAt, http: reply.status(), rowLockAcquisitionMs: Number(lock[1]) };
}

async function closeResult({ page }, result, number) {
  if (result === 'success') {
    await page.getByRole('dialog', { name: '第三方代付拆单认领', exact: true })
      .locator('button.ant-drawer-close').click();
  } else {
    await button(page, '取消').click();
    await button(page, '舍弃').click();
  }
  await page.getByRole('dialog', { name: number, exact: true }).locator('button.ant-drawer-close').click();
  await page.getByRole('dialog').waitFor({ state: 'hidden' });
}

async function verify({ page, headers }, receiptId, contracts) {
  const list = await checkedJson(await page.request.get(api(`/bank-receipts/${receiptId}/claims`), { headers }), 200);
  assert.equal(list.length, 1);
  const [group] = list;
  assert.equal(group.allocations.length, 2);
  const receipt = await checkedJson(await page.request.get(api(`/bank-receipts/${receiptId}`), { headers }), 200);
  assert.equal(receipt.status, 'claimed');
  assert.equal(receipt.claimed_amount, '500000.00');
  assert.equal(receipt.unallocated_amount, '0.00');
  for (const contract of contracts) {
    const lines = await checkedJson(
      await page.request.get(api(`/contracts/${encodeURIComponent(contract.contract_id)}/claims`), { headers }), 200,
    );
    const thisReceipt = lines.filter((line) => line.receipt_id === receiptId);
    assert.equal(thisReceipt.length, 1);
    assert.equal(thisReceipt[0].amount, contract.amount);
    assert.equal(thisReceipt[0].claim_id, group.id);
  }
}

async function sample(dest, first, second, contracts, index, observer) {
  const number = `PERF-${tag}-${dest}-${index}`;
  const record = { number, measurements: [] };
  report[dest].push(record);
  try {
    const receipt = await checkedJson(await first.page.request.post(api('/bank-receipts'), {
      headers: first.headers, data: {
        bank_transaction_no: number, received_on: env('BUSINESS_DATE'),
        received_amount: '500000.00', payer_name: '华兴样例客户乙关联付款公司',
        payer_relationship: 'affiliated_company', evidence_reference: `性能联验电子回单 ${number}`,
      },
    }), 201);
    if (second) await Promise.all([
      openClaim(first, number, `${number} 委托 A`, contracts),
      openClaim(second, number, `${number} 委托 B`, contracts),
    ]);
    else await openClaim(first, number, `${number} 委托 A`, contracts);

    const paired = second ? await pairedRequests(first, second, receipt.id) : undefined;
    let outcomes;
    try {
      const runs = [submit(first, receipt.id)];
      if (second) runs.push(submit(second, receipt.id));
      outcomes = await Promise.allSettled(runs);
      if (paired) record.barrier = paired.evidence();
    } finally {
      await paired?.close();
    }
    record.measurements = outcomes.map((outcome, index) => ({
      session: index === 0 ? 'A' : 'B',
      ...(outcome.status === 'fulfilled' ? outcome.value : { error: outcome.reason.message }),
    }));
    const results = record.measurements.map((item) => [item.http, item.result]).sort();
    assert.deepEqual(results, second ? [[201, 'success'], [409, 'conflict']] : [[201, 'success']]);
    if (second) {
      record.startSkewMs = Math.abs(record.measurements[0].startedAt - record.measurements[1].startedAt);
      const bothWaitingUntil = Math.min(...record.measurements.map((item) => item.repliedAt));
      record.wait = await observer.evidence(receipt.id, record.barrier.releasedAt, bothWaitingUntil);
    }
    await verify(first, receipt.id, contracts);
    await closeResult(first, record.measurements[0].result, number);
    if (second) await closeResult(second, record.measurements[1].result, number);
  } catch (error) {
    record.error = error.message;
    report.errors.push({ number, message: error.message });
    for (const session of [first, second].filter(Boolean)) await session.page.reload();
  }
  await save();
}

function summarize(records, label, sampleSize) {
  const values = records.flatMap((row) => row.measurements)
    .filter((row) => row.session === label);
  const durations = values.filter((row) => !row.error).map((row) => row.elapsedMs).sort((a, b) => a - b);
  if (durations.length !== sampleSize) return { samples: values.length, timed: durations.length, complete: false };
  return {
    complete: true, samples: durations.length, success: values.filter((row) => row.http === 201).length,
    conflicts: values.filter((row) => row.http === 409).length,
    p95: durations[Math.ceil(durations.length * .95) - 1],
    p99: durations[Math.ceil(durations.length * .99) - 1], max: durations.at(-1),
  };
}

async function orderSearchDoesNotSubmit({ page }) {
  await button(page, '登记交付承诺').click();
  const drawer = page.getByRole('dialog', { name: '登记交付承诺', exact: true });
  await drawer.getByRole('combobox', { name: '签约合同', exact: true }).fill('HX-HT-DELIVERY');
  await page.getByRole('option', { name: /^HX-HT-DELIVERY · / }).click();
  await drawer.getByLabel('销售订单', { exact: true }).selectOption('HX-SO-DELIVERY');
  await drawer.getByLabel('客户收货承诺日', { exact: true }).fill(env('BUSINESS_DATE'));
  await drawer.getByLabel('付款主体', { exact: true }).fill('华兴样例客户甲');
  await drawer.getByLabel('联系人或经办人', { exact: true }).fill('华兴样例采购人');
  await drawer.getByLabel('生效日', { exact: true }).fill(env('BUSINESS_DATE'));
  await drawer.getByLabel('计划量 1', { exact: true }).fill('10');
  const search = drawer.getByLabel('搜索关联订单', { exact: true });
  await search.evaluate((input) => {
    const observed = { submissions: 0, compositionStarts: 0, enterDuringComposition: false };
    window.makbOrderSearchEvents = observed;
    input.closest('form').addEventListener('submit', () => { observed.submissions += 1; });
    input.addEventListener('compositionstart', () => { observed.compositionStarts += 1; });
    input.addEventListener('keydown', (event) => {
      if (event.key === 'Enter' && event.isComposing) observed.enterDuringComposition = true;
    });
  });
  const cdp = await page.context().newCDPSession(page);
  try {
    await search.focus();
    await cdp.send('Input.imeSetComposition', { text: '华', selectionStart: 1, selectionEnd: 1 });
    await search.press('Enter');
    await cdp.send('Input.imeSetComposition', { text: '', selectionStart: 0, selectionEnd: 0 });
  } finally {
    await cdp.detach();
  }
  const composition = await page.evaluate(() => window.makbOrderSearchEvents);
  report.orderSearch = { composition };
  assert(composition.compositionStarts > 0 && composition.enterDuringComposition,
    'Chrome 未观测到输入法组合状态下的回车');
  assert.equal(composition.submissions, 0, '输入法确认触发了登记表单提交');
  await search.fill('HX-SO-DELIVERY');
  const response = page.waitForResponse((reply) => {
    const target = new URL(reply.url());
    return target.pathname.endsWith('/orders') && target.searchParams.get('q') === 'HX-SO-DELIVERY';
  }, { timeout: 10_000 });
  await search.press('Enter');
  await checkedJson(await response, 200);
  report.orderSearch.afterSearch = await page.evaluate(() => window.makbOrderSearchEvents.submissions);
  assert.equal(report.orderSearch.afterSearch, 0, '订单搜索回车触发了登记表单提交');

  const explicit = page.waitForResponse((reply) => reply.url() === api('/commitments')
    && reply.request().method() === 'POST', { timeout: 10_000 });
  const save = button(drawer, '保存承诺');
  await save.focus();
  await save.press('Enter');
  assert.equal((await explicit).status(), 409, '显式保存须真实提交，并触发已有承诺的防重');
  report.orderSearch.afterExplicitSubmit = await page.evaluate(() => window.makbOrderSearchEvents.submissions);
  assert.equal(report.orderSearch.afterExplicitSubmit, 1, '保存按钮应响应一次键盘提交');
  await drawer.getByRole('alert').filter({ hasText: '已有交付承诺' }).waitFor();
  await button(drawer, '取消').click();
  await button(page, '舍弃').click();
  await drawer.waitFor({ state: 'hidden' });
}

async function salesJourney({ page, headers }) {
  assert.equal(await page.getByRole('tab', { name: '第三方代付认领', exact: true }).count(), 0);
  for (const title of ['供应商确认交期', '工厂预计完工日', '物流在途日', '客户收货承诺日']) {
    await page.getByRole('columnheader', { name: title, exact: true }).waitFor();
  }
  await orderSearchDoesNotSubmit({ page });
  await button(page, 'HX-SO-DELIVERY').click();
  await button(page, '登记协商改期').click();
  const day = new Date(env('BUSINESS_DATE'));
  day.setUTCDate(day.getUTCDate() + 12);
  const next = day.toISOString().slice(0, 10);
  const letter = `华兴采购协商改期书面函 ${tag}`;
  await page.getByLabel('新客户收货承诺日', { exact: true }).fill(next);
  await page.getByLabel('客户书面依据', { exact: true }).fill(letter);
  await button(page, '保存').click();
  await page.getByText(letter, { exact: true }).waitFor();
  const first = page.getByRole('row').filter({ has: page.getByRole('cell', { name: '01', exact: true }) });
  await first.getByRole('button', { name: '录入进度', exact: true }).click();
  await page.getByLabel('已发量', { exact: true }).fill('35');
  await page.getByLabel('已签收量', { exact: true }).fill('25');
  await page.getByLabel('签收或发货依据', { exact: true }).fill(`华兴签收材料 ${tag}`);
  await button(page, '保存').click();
  await first.getByRole('cell', { name: '35', exact: true }).waitFor();
  assert.equal(await first.getByRole('cell', { name: '25', exact: true }).count(), 2);
  const list = await checkedJson(await page.request.get(api('/commitments?q=HX-SO-DELIVERY'), { headers }), 200);
  assert.equal(list.length, 1);
  const detail = await checkedJson(await page.request.get(api(`/commitments/${list[0].id}`), { headers }), 200);
  assert.equal(detail.customer_promised_receipt_date, next);
  assert.equal(detail.reschedules.at(-1).evidence_reference, letter);
  assert.equal(detail.is_breached, false);
  assert.equal(detail.segments[0].pending_quantity, 25);
  await page.screenshot({ path: `${dedicatedDirectory}/otc-delivery-${tag}.png` });
  report.salesJourney = 'pass';
  await save();
}

async function financeJourney(first, contracts) {
  const { page, headers } = first;
  assert.equal(await page.getByRole('tab', { name: '对外交付承诺', exact: true }).count(), 0);
  const number = 'HX-BANK-500000';
  const rows = await checkedJson(await page.request.get(api(`/bank-receipts?bank_transaction_no=${number}`),
    { headers }), 200);
  assert.equal(rows.length, 1);
  const [receipt] = rows;
  assert.equal(receipt.status, 'unclaimed');
  await openClaim(first, number, '华兴代付书面委托 · 超额对照', contracts, ['300000.00', '200000.01']);
  const rejected = await submit(first, receipt.id);
  assert.equal(rejected.http, 409);
  assert.equal(rejected.result, 'conflict');
  assert.deepEqual(await checkedJson(await page.request.get(api(`/bank-receipts/${receipt.id}/claims`),
    { headers }), 200), []);
  await closeResult(first, rejected.result, number);
  await openClaim(first, number, '华兴集团代付书面委托', contracts);
  const accepted = await submit(first, receipt.id);
  assert.equal(accepted.http, 201);
  assert.equal(accepted.result, 'success');
  await verify(first, receipt.id, contracts);
  await page.screenshot({ path: `${dedicatedDirectory}/otc-claim-${tag}.png` });
  await closeResult(first, accepted.result, number);
  await button(page, '登记银行流水').click();
  await page.getByLabel('银行流水号', { exact: true }).fill(number);
  await page.getByLabel('到账日期', { exact: true }).fill(env('BUSINESS_DATE'));
  await page.getByLabel('实到金额（元）', { exact: true }).fill('500000.00');
  await page.getByLabel('付款主体', { exact: true }).fill('华兴样例客户乙关联付款公司');
  await page.getByLabel('银行回单依据', { exact: true }).fill('重复导入对照回单');
  const result = page.waitForResponse((reply) => reply.url() === api('/bank-receipts')
    && reply.request().method() === 'POST', { timeout: 10_000 });
  await button(page, '保存银行流水').click();
  assert.equal((await result).status(), 409);
  await page.getByRole('alert').filter({ hasText: '该银行流水号已登记' }).waitFor();
  await verify(first, receipt.id, contracts);
  report.financeJourney = 'pass';
  await save();
}

let observer;
try {
  const first = await login('A');
  const contracts = await Promise.all([['HX-HT-CASH-A', '300000.00'], ['HX-HT-CASH-B', '200000.00']].map(
    async ([number, amount]) => {
      const matches = await checkedJson(await first.page.request.get(api(`/claim-contracts?q=${number}`),
        { headers: first.headers }), 200);
      assert.equal(matches.length, 1);
      assert.equal(matches[0].contract_no, number);
      return { ...matches[0], amount };
    },
  ));
  if (journey) {
    const sales = await login('SALES', '对外交付承诺', 'otc:commitment:write');
    await salesJourney(sales);
    await financeJourney(first, contracts);
  } else {
    const second = await login('B');
    assert.notEqual(first.headers.Authorization, second.headers.Authorization);
    observer = observeLocks();
    await observer.ready();
    const count = smoke ? 1 : 100;
    if (!smoke) {
      for (let index = 1; index <= 5; index++) await sample('warmup', first, undefined, contracts, index);
      for (let index = 6; index <= 10; index++) await sample('warmup', first, second, contracts, index, observer);
    }
    for (let index = 1; index <= count; index++) await sample('single', first, undefined, contracts, index);
    for (let index = 1; index <= count; index++) await sample('concurrent', first, second, contracts, index, observer);
    report.summary = {
      single: summarize(report.single, 'A', count),
      concurrentA: summarize(report.concurrent, 'A', count),
      concurrentB: summarize(report.concurrent, 'B', count),
    };
    assert.equal(report.errors.length, 0, '至少一笔失败，详见原始样本');
    if (!smoke) {
      for (const [group, summary] of Object.entries(report.summary)) {
        const limits = report.thresholds[group === 'single' ? 'single' : 'concurrent'];
        assert(summary.complete && summary.p95 <= limits[0] && summary.p99 <= limits[1] && summary.max <= limits[2],
          `${group} 未满足正式性能门槛`);
      }
    }
  }
  report.outcome = 'pass';
} catch (error) {
  report.outcome = 'fail';
  report.errors.push({ message: error.message });
  process.exitCode = 1;
} finally {
  observer?.close();
  await save();
  await browser.close();
}
