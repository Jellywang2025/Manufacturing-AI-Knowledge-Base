"""Chrome 页面内的无替身取证。计时与 DOM 观察共用页面的单调时钟。"""

PROBE = r"""
const LEDGER_ROOT = '/api/v1/external-actions/';
const TABLE = '.external-actions .business-table';
const LEDGER_HARD_MS = 5000;
const LEDGER_SQL_LIMIT = 35;

function quantiles(rows, key) {
  const values = rows.map(row => row[key]).sort((a, b) => a - b);
  return {
    p95: values[Math.ceil(values.length * 0.95) - 1],
    p99: values[Math.ceil(values.length * 0.99) - 1],
    max: values.at(-1),
  };
}

function exceeds({ p95, p99, max }) {
  return p95 > 2000 || p99 > 3000 || max > LEDGER_HARD_MS;
}

function sameRequest(route, params, group) {
  return route === group.route && [...params].length === 4
    && params.get('q') === group.q && params.get('status') === group.status
    && params.get('limit') === '20' && params.get('offset') === String(group.offset);
}

function newCommit(marker, before, busy, parsedAt, observedAt) {
  return !!marker && marker !== before && !busy && parsedAt !== null && parsedAt <= observedAt;
}

function fromCommit(rows, stamp) {
  return rows.length > 0 && rows.every(row => row.stamp === stamp);
}

function timingFailure(attempts, http, updated) {
  if (attempts !== 1) return attempts ? 'duplicate-request' : 'missing-request';
  if (http > LEDGER_HARD_MS || updated > LEDGER_HARD_MS) return 'hard-limit';
  if (http === null || updated === null || http < 0 || updated < http) return 'timing-incomplete';
  return null;
}

function ledgerHeaderFailure(source, sql, server) {
  if (source !== 'warehouse') return 'ledger-source';
  return Number.isSafeInteger(sql) && sql > 0 && sql <= LEDGER_SQL_LIMIT
    && Number.isFinite(server) && server >= 0 ? null : 'ledger-headers';
}

function inspectPayload(body, group, record) {
  if (!body || !Array.isArray(body.items)) return 'invalid-json';
  record.total = Number.isSafeInteger(body.total) ? body.total : null;
  record.rows = body.items.length;
  if (record.total !== 100000 || body.limit !== 20 || body.offset !== group.offset || record.rows !== 20) {
    return 'wrong-page';
  }
  if (body.items.some((row, index) => {
    const number = group.start - group.offset - index;
    return !row || row.status !== group.status || row.order_no !== 'SA-S1-LOAD-' + String(number).padStart(6, '0')
      || !Number.isSafeInteger(row.id) || row.id <= 0;
  })) return 'wrong-orders';
  record.run_ids = body.items.map(row => row.id);
  record.orders = body.items.map(row => row.order_no);
  const steps = body.items.map(row => Array.isArray(row.steps) && row.steps.length === 1 ? row.steps[0] : null);
  if (steps.some((step, index) => !step || !Number.isSafeInteger(step.id) || step.id <= 0
    || step.status !== 'succeeded' || step.action !== 'webhook_notify' || step.owner_id !== null
    || step.receipt_no !== 'fixture-' + record.run_ids[index] || !/^[a-f0-9]{32}$/.test(step.external_no ?? ''))
    || new Set(record.run_ids).size !== 20 || new Set(steps.map(step => step.id)).size !== 20
    || new Set(steps.map(step => step.external_no)).size !== 20) return 'wrong-steps';
  record.step_ids = steps.map(step => step.id);
  return null;
}

function inspectDom(dom, group, record) {
  if (!dom) return 'missing-dom';
  const page = group.offset / 20 + 1;
  record.dom_total = dom.total;
  record.dom_page = dom.page;
  record.dom_limit = dom.limit;
  record.dom_rows = dom.rows.length;
  record.loading_ended = true;
  record.last_page_visible = dom.lastPage;
  if (dom.total !== 100000 || dom.page !== page || dom.limit !== 20 || !dom.lastPage
    || dom.rows.length !== 20 || dom.keyword !== group.q || dom.tab !== group.tab
    || (group.route === 'runs' && dom.status !== group.label)) return 'wrong-dom-page';
  if (dom.rows.some((row, index) => row.id !== String(record.run_ids[index]) || row.order !== record.orders[index]
    || row.status !== group.label || row.steps !== 1)) return 'wrong-dom-rows';
  record.dom_match = true;
  return null;
}

function installProbe() {
  performance.setResourceTimingBufferSize(10000);
  const tracked = new WeakMap();
  const originalFetch = window.fetch;
  const originalJson = Response.prototype.json;
  let active;
  let unexpected = 0;
  let profile;
  const root = () => document.querySelector('.external-actions');

  function snapshot(element, table) {
    const text = node => node?.textContent.trim() ?? '';
    return {
      total: Number(element.dataset.ledgerTotal),
      page: Number(text(table.querySelector('.ant-pagination-item-active'))),
      limit: Number(/^\d+/.exec(text(table.querySelector('.ant-pagination-options-size-changer')))?.[0]),
      lastPage: !!table.querySelector('.ant-pagination-item-5000'),
      keyword: table.querySelector('input[aria-label="筛选列表"]')?.value,
      status: text(table.querySelector('[aria-label="动作状态"]')?.closest('.ant-select')
        ?.querySelector('.ant-select-selection-item')),
      tab: text(element.querySelector('[role="tab"][aria-selected="true"]')),
      rows: Array.from(table.querySelectorAll('tbody tr[data-row-key]'), row => ({
        id: row.getAttribute('data-row-key'),
        order: text(row.cells[0]?.querySelector('button')),
        stamp: row.cells[0]?.querySelector('button')?.dataset.ledgerResult,
        status: text(row.cells[2]?.querySelector('.ant-tag')),
        steps: row.querySelectorAll('[aria-label="动作步骤"] .ant-tag').length,
      })),
    };
  }

  function finish(sample) {
    clearTimeout(sample.timeout);
    clearTimeout(sample.deadline);
    sample.complete();
  }

  function fail(sample, code) {
    sample.failure ??= code;
    finish(sample);
  }

  function verifyCommit() {
    const sample = active;
    const flight = sample?.flight;
    if (!flight || sample.failure || flight.dom || flight.parsedAt === null) return;
    const element = root();
    const table = element?.querySelector('.business-table');
    if (!table) return;
    const stamp = element.dataset.ledgerResult;
    const busy = element.getAttribute('aria-busy') !== 'false' || !!table.querySelector('.ant-spin-spinning');
    const observedAt = performance.now();
    if (!newCommit(stamp, sample.before, busy, flight.parsedAt, observedAt)) return;
    const [route, revision, query] = stamp.split(':');
    if (route !== flight.route || query !== flight.url.search.slice(1)
      || revision !== String(sample.revision)) {
      fail(sample, 'wrong-commit');
      return;
    }
    const dom = snapshot(element, table);
    if (!fromCommit(dom.rows, stamp)) return;
    flight.domAt = observedAt;
    flight.dom = dom;
    finish(sample);
  }

  new MutationObserver(verifyCommit).observe(document, {
    subtree: true, childList: true, attributes: true, characterData: true,
    attributeFilter: ['data-ledger-result', 'data-ledger-total', 'aria-busy', 'class', 'aria-selected'],
  });

  window.fetch = function (...args) {
    const [input, init] = args;
    const url = new URL(input instanceof Request ? input.url : input, location.href);
    const sameOrigin = url.origin === location.origin;
    const route = sameOrigin && url.pathname.startsWith(LEDGER_ROOT) ? url.pathname.slice(LEDGER_ROOT.length) : '';
    if (route === 'runs' || route === 'compensations') {
      const sample = active;
      if (!sample) {
        unexpected++;
      } else if (++sample.attempts !== 1) {
        fail(sample, 'duplicate-request');
      } else {
        const method = init?.method ?? (input instanceof Request ? input.method : 'GET');
        const headers = new Headers(init?.headers ?? (input instanceof Request ? input.headers : undefined));
        const flight = { route, url, parsedAt: null, domAt: null, dom: null, sentAt: performance.now() };
        sample.flight = flight;
        const promise = Reflect.apply(originalFetch, this, args);
        sample.deadline = setTimeout(() => {
          flight.deadlineMs = performance.now() - flight.sentAt;
          fail(sample, 'hard-limit');
        }, LEDGER_HARD_MS);
        if (method !== 'GET' || !sameRequest(route, url.searchParams, sample.group)
          || headers.get('X-Workspace-Id') !== String(sample.workspace) || !headers.has('Authorization')) {
          fail(sample, 'wrong-request');
        } else {
          sample.requestVerified = true;
          promise.then(response => {
            flight.status = response.status;
            const source = response.headers.get('X-Ledger-Source');
            flight.source = source === 'warehouse' ? source : null;
            const count = response.headers.get('X-Ledger-Sql-Count');
            flight.sql = /^\d+$/.test(count ?? '') && Number.isSafeInteger(Number(count)) ? Number(count) : null;
            const timing = response.headers.get('Server-Timing');
            const duration = timing?.split(',').filter(value => /^\s*ledger\s*(?:;|$)/.test(value));
            const metric = duration?.length === 1 && /(?:^|;)\s*dur=(\d+(?:\.\d+)?)(?=\s*(?:;|$))/.exec(duration[0]);
            flight.server = metric && Number.isFinite(Number(metric[1])) ? Number(metric[1]) : null;
            tracked.set(response, flight);
            if (response.redirected || response.status !== 200) fail(sample, 'http-status');
            else {
              const issue = ledgerHeaderFailure(flight.source, flight.sql, flight.server);
              if (issue) fail(sample, issue);
            }
          }, () => fail(sample, 'fetch-failed'));
        }
        return promise;
      }
    }
    const promise = Reflect.apply(originalFetch, this, args);
    if (sameOrigin && url.pathname === '/api/v1/auth/me') {
      promise.then(response => tracked.set(response, 'profile'), () => {});
    }
    return promise;
  };

  Response.prototype.json = function (...args) {
    const promise = Reflect.apply(originalJson, this, args);
    const flight = tracked.get(this);
    if (flight === 'profile') {
      promise.then(value => { profile = value; }, () => {});
    } else if (flight && active?.flight === flight) {
      const sample = active;
      promise.then(value => {
        flight.parsedAt = performance.now();
        flight.payload = {};
        const failure = inspectPayload(value, sample.group, flight.payload);
        if (failure) fail(sample, failure);
      }, () => fail(sample, 'json-failed'));
    }
    return promise;
  };

  window.ledgerEvidence = {
    arm({group, workspace, transition}) {
      if (active || unexpected) return false;
      const before = root()?.dataset.ledgerResult;
      if (transition !== 'login' && !before) return false;
      const previous = before ? Number(before.split(':')[1]) : 0;
      let complete;
      const completed = new Promise(resolve => { complete = resolve; });
      active = {
        group, workspace, before, revision: previous + Number(transition === 'refresh'),
        attempts: 0, completed, complete,
      };
      const current = active;
      current.timeout = setTimeout(() => fail(current, current.flight ? 'update-timeout' : 'request-timeout'), 12000);
      return true;
    },
    async close(actor, actionFailed) {
      const sample = active;
      if (actionFailed) fail(sample, 'ui-action');
      await sample.completed;
      const { flight, group } = sample;
      const result = {
        attempts: sample.attempts,
        request_verified: sample.requestVerified === true,
        http_status: flight?.status ?? null,
        source: flight?.source ?? null,
        deadline_ms: flight?.deadlineMs ?? null,
        sql_count: flight?.sql ?? null,
        server_ms: flight?.server ?? null,
        http_ms: null,
        updated_ms: null,
        dispatched: !!flight,
        ...flight?.payload,
      };
      if (flight) {
        const entries = performance.getEntriesByName(flight.url.href, 'resource')
          .filter(entry => entry.initiatorType === 'fetch' && entry.startTime >= flight.sentAt - 0.1);
        if (entries.length === 1 && entries[0].requestStart > 0) {
          const entry = entries[0];
          result.network_start_ms = entry.requestStart - entry.startTime;
          result.request_at_ms = entry.startTime;
          result.json_at_ms = flight.parsedAt;
          result.dom_at_ms = flight.domAt;
          if (flight.parsedAt !== null) result.http_ms = flight.parsedAt - entry.startTime;
          if (flight.domAt !== null) result.updated_ms = flight.domAt - entry.startTime;
        }
      }
      result.profile_verified = profile?.user_id === actor && profile.workspace_id === sample.workspace
        && profile.is_fde_admin === false && profile.dept_id > 0 && profile.data_scope === 'DEPT_ONLY'
        && profile.role_names?.length === 1 && profile.role_names[0] === '财务专员'
        && profile.permissions?.includes('external:read') === true;
      result.failure = sample.failure
        ?? timingFailure(sample.attempts, result.http_ms, result.updated_ms)
        ?? (!result.profile_verified ? 'wrong-role' : null)
        ?? inspectDom(flight.dom, group, result);
      active = undefined;
      return result;
    },
    unexpected: () => unexpected,
  };
}
"""
