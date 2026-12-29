// 在同一华兴工作空间的生产构建和真实 PostgreSQL 上执行，使用安装版 Chrome。
// 默认跑正式 100 + 100 组。显式 smoke 仅用于连通性调试，报告中单列。
/* global document, Element, MutationObserver, performance, process, requestAnimationFrame, sessionStorage, setTimeout, URL, window */
import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { randomUUID } from 'node:crypto';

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
assert(!process.env.MAKB_OTC_MODE || smoke, 'MAKB_OTC_MODE 只允许省略或指定 smoke');
const resultPath = new URL('/analysis/commitments', origin);
resultPath.searchParams.set('workspace', workspace);
const { chromium } = createRequire(import.meta.url)(env('PLAYWRIGHT'));
const browser = await chromium.launch({ executablePath: env('CHROME'), headless: true });
const tag = randomUUID().slice(0, 12);
const report = {
  mode: smoke ? 'smoke' : 'formal',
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

async function login(suffix) {
  const page = await browser.newPage();
  const started = performance.now();
  const document = await page.goto(resultPath.href);
  assert.equal(document?.status(), 200);
  await page.getByLabel('用户名', { exact: true }).fill(env(`USER_${suffix}`));
  await page.getByLabel('密码', { exact: true }).fill(env(`PASSWORD_${suffix}`));
  await button(page, '登录').click();
  await page.getByRole('heading', { name: '对外交付承诺与代付认领' }).waitFor();
  await page.getByRole('tab', { name: '第三方代付认领', exact: true }).click();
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
  assert(profile.permissions.includes('otc:claim:write'));
  report.cold.push({ session: suffix, loginAndRouteMs: performance.now() - started });
  return { page, headers };
}

const api = (path) => new URL('/api/v1/otc' + path, origin).href;

async function openClaim({ page }, number, evidence, contracts) {
  await page.getByLabel('筛选列表', { exact: true }).fill(number);
  await button(page, number).click();
  await button(page, '拆单认领').click();
  await page.getByLabel('代付委托依据', { exact: true }).fill(evidence);
  for (const [index, contract] of contracts.entries()) {
    const field = page.getByRole('combobox', { name: `合同 ${index + 1}`, exact: true });
    await field.fill(contract.contract_no);
    const choice = page.getByRole('option', { name: new RegExp(`^${contract.contract_no} · `) });
    await choice.click();
    await page.getByLabel(`分摊金额 ${index + 1}（元）`, { exact: true }).fill(contract.amount);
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
  const timing = (await reply.allHeaders())['server-timing'];
  const lock = /(?:^|,\s*)otc_receipt_lock;dur=([\d.]+)/.exec(timing ?? '');
  const measured = await page.evaluate(() => Promise.race([
    window.makbOtcMeasurement,
    new Promise((_, reject) => setTimeout(() => reject(new Error('界面未在十秒内显示结果')), 10_000)),
  ]));
  assert(lock, '缺少含数据库往返的流水行锁取得时间');
  return { ...measured, http: reply.status(), rowLockAcquisitionMs: Number(lock[1]) };
}

async function closeResult({ page }, result) {
  if (result === 'success') await button(page, '关闭').click();
  else {
    await button(page, '取消').click();
    await button(page, '舍弃').click();
  }
  await page.keyboard.press('Escape');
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

async function sample(dest, first, second, contracts, index) {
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

    const runs = [submit(first, receipt.id)];
    if (second) runs.push(submit(second, receipt.id));
    const outcomes = await Promise.allSettled(runs);
    record.measurements = outcomes.map((outcome, index) => ({
      session: index === 0 ? 'A' : 'B',
      ...(outcome.status === 'fulfilled' ? outcome.value : { error: outcome.reason.message }),
    }));
    const results = record.measurements.map((item) => [item.http, item.result]).sort();
    assert.deepEqual(results, second ? [[201, 'success'], [409, 'conflict']] : [[201, 'success']]);
    if (second) record.startSkewMs = Math.abs(record.measurements[0].startedAt - record.measurements[1].startedAt);
    await verify(first, receipt.id, contracts);
    await closeResult(first, record.measurements[0].result);
    if (second) await closeResult(second, record.measurements[1].result);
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

try {
  const first = await login('A');
  const second = await login('B');
  assert.notEqual(first.headers.Authorization, second.headers.Authorization);
  const contracts = await Promise.all([['HX-HT-CASH-A', '300000.00'], ['HX-HT-CASH-B', '200000.00']].map(
    async ([number, amount]) => {
      const matches = await checkedJson(await first.page.request.get(api(`/claim-contracts?q=${number}`),
        { headers: first.headers }), 200);
      assert.equal(matches.length, 1);
      assert.equal(matches[0].contract_no, number);
      return { ...matches[0], amount };
    },
  ));
  const count = smoke ? 1 : 100;
  if (!smoke) {
    for (let index = 1; index <= 5; index++) await sample('warmup', first, undefined, contracts, index);
    for (let index = 6; index <= 10; index++) await sample('warmup', first, second, contracts, index);
  }
  for (let index = 1; index <= count; index++) await sample('single', first, undefined, contracts, index);
  for (let index = 1; index <= count; index++) await sample('concurrent', first, second, contracts, index);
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
  report.outcome = 'pass';
} catch (error) {
  report.outcome = 'fail';
  report.errors.push({ message: error.message });
  process.exitCode = 1;
} finally {
  await save();
  await browser.close();
}
