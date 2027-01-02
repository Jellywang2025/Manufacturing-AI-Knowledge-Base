"""沿用生产验收的 Node Playwright 与安装版 Chrome 参数。"""

DRIVER = r"""
const { readFileSync, appendFileSync, writeFileSync } = require('node:fs');
const { join } = require('node:path');

function probeSource() {
  return [
    'const LEDGER_ROOT = ' + JSON.stringify(LEDGER_ROOT) + ';',
    'const LEDGER_HARD_MS = ' + LEDGER_HARD_MS + ';',
    'const LEDGER_SQL_LIMIT = ' + LEDGER_SQL_LIMIT + ';',
    ...[sameRequest, newCommit, fromCommit, timingFailure, ledgerHeaderFailure, inspectPayload, inspectDom, installProbe]
      .map(fn => fn.toString()),
    'installProbe();',
  ].join('\n');
}

async function operate(page, transition, group) {
  const ledger = page.locator(TABLE);
  if (transition === 'login') {
    await page.getByRole('button', { name: '登录', exact: true }).click();
  } else if (transition === 'tab') {
    await page.getByRole('tab', { name: group.tab, exact: true }).click();
  } else if (transition === 'jump') {
    const jumper = ledger.locator('.ant-pagination-options-quick-jumper input');
    await jumper.fill(String(group.offset / 20 + 1));
    await jumper.press('Enter');
  } else if (transition === 'filter') {
    await ledger.getByRole('textbox', { name: '筛选列表' }).fill(group.q);
  } else {
    await ledger.locator('.ant-pro-table-list-toolbar [aria-label="reload"]').click();
  }
}

async function main() {
  const { origin, folder, workspace, actor, username, password, groups, warm, formal, preflight } =
    JSON.parse(readFileSync(0, 'utf8'));
  const summary = {
    workspace, actor, role: '财务专员', scope: 'DEPT_ONLY', preflight, failure: 'browser-startup',
    groups: groups.map(group => ({
      group: group.name, request: { route: group.route, q: group.q, status: group.status, limit: 20,
        offset: group.offset },
      planned_warm: warm, planned_formal: formal, attempted_warm: 0, attempted_formal: 0,
      sent_warm: 0, sent_formal: 0, remaining_warm: warm, remaining_formal: formal,
    })),
  };
  let browser;
  let page;
  const network = [];
  let writes = 0;
  let accounted = 0;
  try {
    const { chromium } = require(process.env.MAKB_07_PLAYWRIGHT);
    browser = await chromium.launch({ executablePath: process.env.MAKB_07_CHROME, headless: true });
    summary.chrome_version = browser.version();
    const context = await browser.newContext({ viewport: { width: 1440, height: 960 }, locale: 'zh-CN' });
    await context.addInitScript({ content: probeSource() });
    page = await context.newPage();
    page.setDefaultTimeout(8000);
    page.on('request', request => {
      const url = new URL(request.url());
      if (url.origin === origin && url.pathname.startsWith(LEDGER_ROOT)) {
        const route = url.pathname.slice(LEDGER_ROOT.length);
        if (route === 'runs' || route === 'compensations') {
          network.push({ route, params: url.searchParams, method: request.method() });
        }
        if (request.method() !== 'GET') writes++;
      }
    });
    summary.failure = 'login-page';
    const link = new URL('/business/external-actions', origin);
    link.searchParams.set('workspace', String(workspace));
    link.searchParams.set('external.' + workspace + '.runs.status', 'completed');
    await page.goto(link.href);
    const productionEntry = await page.locator('script[type="module"][src^="/assets/"]').first().getAttribute('src');
    if (!/^\/assets\/[^/]+\.js$/.test(productionEntry ?? '')) return false;
    summary.production_entry = productionEntry;
    await page.getByLabel('用户名', { exact: true }).fill(username);
    await page.getByLabel('密码', { exact: true }).fill(password);

    for (const [groupIndex, group] of groups.entries()) {
      const state = summary.groups[groupIndex];
      const rows = [];
      for (let index = 0; index < warm + formal; index++) {
        const transition = index === 0 ? group.transition : 'refresh';
        const isWarm = index < warm;
        const phase = isWarm ? 'warm' : 'formal';
        const record = { group: group.name, index, warm: isWarm, transition };
        summary.failure = 'probe-operation';
        state['attempted_' + phase]++;
        const started = network.length;
        let armed = false;
        let actionFailed = false;
        try {
          if (writes || started !== accounted) {
            record.failure = writes ? 'unexpected-write' : 'unmeasured-request';
          } else {
            armed = await page.evaluate(config => window.ledgerEvidence.arm(config), {
              group, workspace, transition,
            });
            if (!armed) {
              record.failure = 'probe-unarmed';
            } else {
              try {
                await operate(page, transition, group);
              } catch {
                actionFailed = true;
              }
              Object.assign(record, await page.evaluate(
                ({ actor, actionFailed }) => window.ledgerEvidence.close(actor, actionFailed),
                { actor, actionFailed },
              ));
            }
          }
        } catch {
          record.failure = 'probe-operation';
        } finally {
          const attempts = network.slice(started);
          record.network_attempts = attempts.length;
          accounted = network.length;
          if (record.network_attempts > 0) {
            state['sent_' + phase]++;
            state['remaining_' + phase]--;
          }
          if (writes || record.network_attempts !== 1) {
            record.failure ??= writes ? 'unexpected-write' : 'network-attempts';
          } else if (attempts[0].method !== 'GET' || !sameRequest(attempts[0].route, attempts[0].params, group)) {
            record.failure ??= 'network-request';
          }
          record.ok = !record.failure;
          appendFileSync(join(folder, group.name + '.jsonl'), JSON.stringify(record) + '\n');
        }
        if (!record.ok) {
          summary.failure = record.failure;
          summary.first_failure = { group: group.name, index, warm: isWarm };
          return false;
        }
        if (!isWarm) rows.push(record);
      }
      if (preflight) continue;
      if (rows.length !== formal || state.sent_formal !== formal || state.sent_warm !== warm) {
        summary.failure = 'sample-count';
        return false;
      }
      state.http_ms = quantiles(rows, 'http_ms');
      state.updated_ms = quantiles(rows, 'updated_ms');
      if (exceeds(state.http_ms) || exceeds(state.updated_ms)) {
        summary.failure = 'group-percentile';
        summary.first_failure = { group: group.name, index: null };
        return false;
      }
    }
    summary.failure = null;
    return true;
  } catch {
    return false;
  } finally {
    await browser?.close().catch(() => {});
    summary.network_attempts = network.length;
    summary.unmeasured_requests = network.length - accounted;
    summary.unexpected_writes = writes;
    if (summary.unmeasured_requests || writes) summary.failure ??= 'unmeasured-traffic';
    writeFileSync(join(folder, 'chrome-summary.json'), JSON.stringify(summary, null, 2) + '\n', { flag: 'wx' });
    if (summary.failure) process.exitCode = 1;
  }
}

// Playwright 和应用异常可能包含登录信息。只输出预定义故障代码与合成数据证据。
main().then(ok => {
  if (!ok) process.exitCode = 1;
}, () => { process.exitCode = 1; });
"""
