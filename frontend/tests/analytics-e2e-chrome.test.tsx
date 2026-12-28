import { mkdirSync, writeFileSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { createRequire } from 'node:module';
import { join } from 'node:path';
import { afterAll, beforeAll, describe, expect, test } from 'vitest';

// 由后端同一业务用例提供本机 Chrome、Playwright 及真实回环地址。
// 默认前端单测环境没有该浏览器，单独登记跳过。
type Locator = {
  click(options?: { timeout?: number; position?: { x: number; y: number } }): Promise<void>;
  hover(options?: { timeout?: number }): Promise<void>;
  fill(value: string): Promise<void>;
  getAttribute(name: string, options?: { timeout?: number }): Promise<string | null>;
  getByRole(role: string, options: { name: string; exact?: boolean }): Locator;
  getByText(text: string, options?: { exact: boolean }): Locator;
  locator(selector: string): Locator;
  filter(options: { has: Locator }): Locator;
  evaluate<R>(callback: (element: Element) => R): Promise<R>;
  isChecked(): Promise<boolean>;
  selectOption(value: string): Promise<void>;
  count(): Promise<number>;
  first(): Locator;
  innerText(): Promise<string>;
  press(key: string): Promise<void>;
  waitFor(options?: { state?: 'visible' | 'hidden'; timeout?: number }): Promise<void>;
};
type Page = {
  goto(url: string): Promise<BrowserResponse | null>;
  reload(): Promise<unknown>;
  close(): Promise<void>;
  setDefaultTimeout(timeout: number): void;
  getByRole: Locator['getByRole'];
  getByLabel(label: string, options?: { exact: boolean }): Locator;
  getByText(text: string | RegExp, options?: { exact: boolean }): Locator;
  locator(selector: string): Locator;
  screenshot(options: { path: string; fullPage: boolean }): Promise<unknown>;
  evaluate<R>(callback: () => R | Promise<R>): Promise<R>;
  waitForFunction<A, R>(callback: (argument: A) => R, argument: A, options: { timeout: number }):
    Promise<{ jsonValue(): Promise<Exclude<R, null>> }>;
  waitForResponse(predicate: (response: BrowserResponse) => boolean): Promise<BrowserResponse>;
  waitForURL(predicate: (url: URL) => boolean, options: { timeout: number }): Promise<void>;
  request: { get(url: string): Promise<BrowserResponse> };
};
type BrowserResponse = {
  status(): number;
  body(): Promise<Buffer>;
  url(): string;
  request(): { method(): string; postDataJSON(): unknown };
};
type Browser = {
  newPage(options: { viewport: { width: number; height: number } }): Promise<Page>;
  close(): Promise<void>;
  version(): string;
};
type Playwright = {
  chromium: {
    launch(options: { executablePath: string; headless: true }): Promise<Browser>;
  };
};
type Geometry = Awaited<ReturnType<typeof geometry>> & { detailPlacement: Awaited<ReturnType<typeof drawerPlacement>> | null };
type Reading = { step: string; geometry: Geometry };
type Build = { index: string; entry: string; script: string };
type ReportCase = { id: number; title: string };

function required(key: string) {
  const value = process.env[key];
  if (!value) throw new Error(`Chrome 联测缺少 ${key}`);
  return value;
}

const origin = process.env.MAKB_E2E_ORIGIN;
const phase = { red: '红灯', yellow: '黄灯', green: '绿灯' } as const;
type Phase = keyof typeof phase;
const widths = [1440, 960, 760];
const actionTimeout = 12_000;
const overview = '/analysis/overview';
const reportsPath = '/analysis/reports';
const governance = '治理令牌与待确认草案';
const restricted = '另有受限关联文件，您当前无查阅权限，本次分析未纳入其条款';

const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true });
const heading = (page: Page, name: string) => page.getByRole('heading', { name, exact: true });
const link = (page: Page, name: string) => page.getByRole('link', { name, exact: true });
const dialog = (page: Page, name: string) => page.getByRole('dialog', { name, exact: true });
const visible = (page: Page, copy: string) => page.getByText(copy, { exact: true }).waitFor();
const deniedMaterial = /KJ827|827[,.]?461|核价专线/;

async function compactMenuLink(page: Page, width: number, group: string, name: string, remaining?: () => number) {
  if (width < 860) await button(page, '打开导航').click();
  const navigation = page.getByRole('navigation', { name: '工作台导航', exact: true });
  const parent = navigation.locator('.ant-menu-submenu-title').filter({ has: page.getByText(group, { exact: true }) });
  await parent.waitFor({ timeout: remaining?.() });
  const menuId = await parent.getAttribute('aria-controls', { timeout: remaining?.() });
  expect(menuId).toMatch(/^\S+$/u);
  if (width >= 860) await parent.hover({ timeout: remaining?.() });
  else if (await parent.getAttribute('aria-expanded') !== 'true') await parent.click();
  const menu = page.locator(`[id=${JSON.stringify(menuId)}]`);
  const destination = menu.getByRole('link', { name, exact: true });
  await destination.waitFor({ timeout: remaining?.() });
  return { destination, menu, menuId };
}

async function navigateMediumReports(page: Page, width: number, group: string, name: string) {
  const deadline = performance.now() + actionTimeout;
  const remaining = () => {
    const timeout = Math.floor(deadline - performance.now());
    if (timeout <= 0) throw new Error('中屏报告导航已用尽原点击时限');
    return timeout;
  };
  await page.getByRole('group', { name: '首页置顶视角', exact: true }).waitFor({ timeout: remaining() });
  const { destination, menuId } = await compactMenuLink(page, width, group, name, remaining);
  const target = await page.waitForFunction(({ id, label, pathname }) => {
    const menu = id === null ? null : document.getElementById(id);
    const popup = menu?.closest('.ant-menu-submenu-popup');
    if (!menu || !popup || popup.getAnimations({ subtree: true })
      .some((motion) => motion.pending || motion.playState === 'running')) {
      return null;
    }
    const matches = [...menu.querySelectorAll<HTMLAnchorElement>('a[href]')].filter((entry) =>
      entry.textContent?.trim() === label && entry.origin === location.origin && entry.pathname === pathname);
    if (matches.length !== 1) return null;
    const [entry] = matches;
    const rect = entry.getBoundingClientRect();
    const border = getComputedStyle(entry);
    const startX = rect.left + Number.parseFloat(border.borderLeftWidth);
    const startY = rect.top + Number.parseFloat(border.borderTopWidth);
    const left = Math.max(0, startX);
    const top = Math.max(0, startY);
    const right = Math.min(innerWidth, rect.right - Number.parseFloat(border.borderRightWidth));
    const bottom = Math.min(innerHeight, rect.bottom - Number.parseFloat(border.borderBottomWidth));
    if (right <= left || bottom <= top) return null;
    const x = (left + right) / 2;
    const y = (top + bottom) / 2;
    return entry.contains(document.elementFromPoint(x, y)) ? { x: x - startX, y: y - startY } : null;
  }, { id: menuId, label: name, pathname: reportsPath }, { timeout: remaining() });
  const position = await target.jsonValue();
  await destination.click({ position, timeout: remaining() });
  await page.waitForURL((url) => url.origin === origin && url.pathname === reportsPath, { timeout: remaining() });
  await heading(page, name).waitFor({ timeout: remaining() });
}

async function navigate(page: Page, width: number, group: string, name: string) {
  if (width === 960 && group === '业务中心' && name === '分析报告库') {
    await navigateMediumReports(page, width, group, name);
    return;
  }
  const destination = width < 1180 ? (await compactMenuLink(page, width, group, name)).destination : link(page, name);
  await destination.click();
}

async function activeNavigationWeight(page: Page, width: number, group: string, name: string) {
  if (width >= 1180) return undefined;
  const { destination, menu } = await compactMenuLink(page, width, group, name);
  expect(await destination.getAttribute('aria-current')).toBe('page');
  const weight = await destination.evaluate((entry) => getComputedStyle(entry).fontWeight);
  if (width < 860) {
    await destination.press('Escape');
    await page.getByRole('dialog', { name: '工作台导航', exact: true }).waitFor({ state: 'hidden' });
  } else {
    await button(page, '个人中心').hover();
    await menu.waitFor({ state: 'hidden' });
  }
  return weight;
}

async function reportResponse(page: Page, id: number, suffix: string, method: string, action: () => Promise<void>) {
  const observed = page.waitForResponse((response) => {
    const url = new URL(response.url());
    return url.origin === origin && url.pathname === `/api/v1/analysis/reports/${id}${suffix}`
      && response.request().method() === method;
  });
  const [response] = await Promise.all([observed, action()]);
  return response;
}

function digest(body: Buffer) { return createHash('sha256').update(body).digest('hex'); }

async function signIn(page: Page, role: 'CHAIR' | 'EMPLOYEE' | 'ADMIN', build: Build) {
  const document = await page.goto(`${origin}${overview}`);
  expect(document?.status(), '浏览器需要加载本轮生产首页').toBe(200);
  expect(digest(await document!.body()), '浏览器实际首页哈希').toBe(build.index);
  expect(await page.evaluate(() => performance.getEntriesByType('resource').map((item) => new URL(item.name).pathname)))
    .toContain(build.entry);
  const script = await page.request.get(`${origin}${build.entry}`);
  expect(script.status()).toBe(200);
  expect(digest(await script.body()), '浏览器实际脚本哈希').toBe(build.script);
  await page.getByLabel('用户名', { exact: true }).fill(required(`MAKB_E2E_${role}`));
  const kind = role === 'ADMIN' ? 'ADMIN' : 'EMPLOYEE';
  await page.getByLabel('密码', { exact: true }).fill(required(`MAKB_E2E_${kind}_PASSWORD`));
  await button(page, '登录').click();
  await button(page, '个人中心').waitFor();
  if (role === 'ADMIN') {
    const workspaces = await page.evaluate(async () => {
      const response = await fetch('/api/v1/workspaces', {
        headers: { Authorization: `Bearer ${sessionStorage.getItem('makb.session')}` },
      });
      if (!response.ok) throw new Error(`读取可用企业工作空间失败，HTTP ${response.status}`);
      return await response.json() as Array<{ id: number; name: string }>;
    });
    const target = workspaces.find(({ id }) => String(id) === required('MAKB_E2E_WORKSPACE'));
    expect(target, '联测指定企业工作空间可访问').toBeDefined();
    const select = page.getByRole('combobox', { name: '企业工作空间' });
    if (workspaces.length > 1) {
      await select.press('ArrowDown');
      await page.getByRole('option', { name: target!.name, exact: true }).click();
    } else {
      await visible(page, target!.name);
    }
  }
}

async function overviewFirst(page: Page, expected: string) {
  const titles = await page.evaluate(() => {
    return [...document.querySelectorAll('.overview-lists .panel-heading h2')]
      .map((node) => ({ title: node.textContent?.trim(), top: node.getBoundingClientRect().top }));
  });
  expect(titles.map(({ title }) => title)).toEqual(
    expected === '订单跟进' ? ['订单跟进', '回款催收'] : ['回款催收', '订单跟进'],
  );
  expect(titles[0].top).toBeLessThan(titles[1].top);
}

async function geometry(page: Page) {
  return page.evaluate(async () => {
    await document.fonts.ready;
    await new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve())));
    const viewport = document.documentElement.clientWidth;
    const nodes = [...document.querySelectorAll<HTMLElement>(
      'main, main *, header, header *, nav, nav *, [role="dialog"], [role="dialog"] *',
    )];
    const visibleText = nodes.flatMap((node) => {
      const style = getComputedStyle(node);
      if (!node.getClientRects().length || style.visibility !== 'visible') return [];
      const copy = [...node.childNodes].filter((child) => child.nodeType === Node.TEXT_NODE)
        .map((child) => child.textContent?.trim()).filter(Boolean).join(' ');
      return copy ? [{ weight: style.fontWeight, copy }] : [];
    });
    const overflow = [...document.querySelectorAll<HTMLElement>('main, main > *, header, nav')]
      .filter((node) => {
        if (!node.getClientRects().length) return false;
        const rect = node.getBoundingClientRect();
        return rect.right > viewport + 1 || rect.left < -1;
      }).map((node) => ({ tag: node.tagName, width: Math.round(node.getBoundingClientRect().width) }));
    const devCopy = visibleText.flatMap(({ copy }) => copy.match(
      /\b(?:mock|placeholder|fixture|TODO)\b|原型占位|开发中|(?:版本|Spec)[\s-]*0\.0\.3|\bv0\.0\.3\b/giu,
    ) ?? []);
    function font(selector: string) {
      const node = [...document.querySelectorAll(selector)].find((element) => element.getClientRects().length);
      return node ? getComputedStyle(node).fontWeight : null;
    }
    return {
      viewport: innerWidth,
      documentWidth: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth),
      overflow,
      weights: [...new Set(visibleText.map(({ weight }) => weight))].sort(),
      invalidWeightExamples: visibleText.filter(({ weight }) => !['400', '500', '600'].includes(weight))
        .slice(0, 8).map(({ weight, copy }) => ({ weight, copy: copy.slice(0, 55) })),
      devCopy,
      roleWeights: {
        title: font('main h1'),
        body: font('main p.muted, main table td, main blockquote, main .governance-fields dd, main .governance-state'),
        activeNavigation: font('nav a[aria-current=page]'),
      },
    };
  });
}

function drawerPlacement(drawer: Locator) {
  return drawer.evaluate((node) => {
    const rect = node.getBoundingClientRect();
    const stack = node.querySelector('.overview-detail-stack');
    return {
      left: Math.round(rect.left), rightGap: Math.round(window.innerWidth - rect.right), width: Math.round(rect.width),
      columns: stack ? getComputedStyle(stack).gridTemplateColumns.split(' ').length : null,
    };
  });
}

describe.skipIf(process.env.MAKB_E2E_CHILD_MODE === undefined && !origin)('AC-07 实际 Chrome 与正式业务入口', () => {
  let browser: Browser;
  let output: string;
  let current: Phase;
  let runId: string;
  let build: Build;
  let reports: ReportCase[];
  let drafts: string[];

  beforeAll(async () => {
    expect(required('MAKB_E2E_CHILD_MODE')).toBe('chrome');
    expect(new URL(required('MAKB_E2E_ORIGIN')).hostname).toBe('127.0.0.1');
    const requested = required('MAKB_E2E_PHASE');
    if (!Object.hasOwn(phase, requested)) throw new Error('正式 Chrome 阶段必须为 red、yellow 或 green');
    current = requested as Phase;
    runId = required('MAKB_E2E_RUN_ID');
    expect(runId).toMatch(/^[a-f0-9]{32}$/);
    build = JSON.parse(required('MAKB_E2E_BUILD')) as Build;
    expect(build.index).toMatch(/^[a-f0-9]{64}$/);
    expect(build.entry).toMatch(/^\/assets\/[^/]+\.js$/);
    expect(build.script).toMatch(/^[a-f0-9]{64}$/);
    reports = JSON.parse(required('MAKB_E2E_REPORTS')) as ReportCase[];
    drafts = JSON.parse(required('MAKB_E2E_DRAFT_URLS')) as string[];
    const requiredCount = current === 'yellow' ? widths.length : 0;
    expect(new Set(reports.map(({ id }) => id)).size).toBe(requiredCount);
    expect(new Set(reports.map(({ title }) => title)).size).toBe(requiredCount);
    expect(new Set(drafts).size).toBe(requiredCount);
    expect(reports).toHaveLength(requiredCount);
    expect(drafts).toHaveLength(requiredCount);
    output = required('MAKB_E2E_ARTIFACTS');
    mkdirSync(output, { recursive: true });
    const load = createRequire(import.meta.url);
    const { chromium } = load(required('MAKB_E2E_PLAYWRIGHT')) as Playwright;
    browser = await chromium.launch({ executablePath: required('MAKB_E2E_CHROME'), headless: true });
    expect(browser.version()).toMatch(/^\d+\.\d+\.\d+\.\d+$/);
  }, 45_000);

  afterAll(async () => { await browser?.close(); });

  test.each(widths)('%ipx 的正式页面、业务动作、字重与溢出', async (width) => {
    const readings: Reading[] = [];
    const failures: { step: string; error: string }[] = [];
    const checkpoints: string[] = [];
    const shareDecisions: string[] = [];
    const pages: Page[] = [];

    async function login(role: 'CHAIR' | 'EMPLOYEE' | 'ADMIN') {
      const page = await browser.newPage({ viewport: { width, height: 900 } });
      pages.push(page);
      page.setDefaultTimeout(actionTimeout);
      const agent = await page.evaluate(() => navigator.userAgent);
      expect(agent).toContain(`HeadlessChrome/${browser.version().split('.')[0]}.`);
      await signIn(page, role, build);
      return page;
    }

    async function record(page: Page, step: string, activeNavigation?: string, detail?: Locator) {
      if (detail) {
        await expect.poll(async () => {
          const placement = await drawerPlacement(detail);
          return placement.rightGap === 0 && placement.width === 720;
        }, { timeout: 12_000 }).toBe(true);
      }
      const observation = { ...await geometry(page), detailPlacement: detail ? await drawerPlacement(detail) : null };
      if (activeNavigation !== undefined) observation.roleWeights.activeNavigation = activeNavigation;
      readings.push({ step, geometry: observation });
      await page.screenshot({ path: join(output, `${current}-${width}-${step}.png`), fullPage: true });
    }

    async function step(name: string, operation: () => Promise<void>) {
      try {
        await operation();
      } catch (error) {
        failures.push({ step: name, error: error instanceof Error ? error.message : String(error) });
      }
    }

    try {
      await step('publication', async () => {
        const page = await login(current === 'red' ? 'ADMIN' : 'CHAIR');
        await navigate(page, width, '开放与权限', 'MCP 服务发布');
        await heading(page, 'MCP 服务发布').waitFor();
        await visible(page, phase[current]);
        await visible(page, current === 'red' ? '未发布' : '已发布');
        checkpoints.push(`publication:${current}`);
        const weight = await activeNavigationWeight(page, width, '开放与权限', 'MCP 服务发布');
        await record(page, 'publication', weight);
      });

      if (current === 'yellow') {
        await step('overview', async () => {
          const page = await login('CHAIR');
          await heading(page, '经营预警概览').waitFor();
          await button(page, '订单跟进优先').click();
          await expect.poll(() => button(page, '订单跟进优先').getAttribute('aria-pressed')).toBe('true');
          await overviewFirst(page, '订单跟进');
          await button(page, '回款催收优先').click();
          await expect.poll(() => button(page, '回款催收优先').getAttribute('aria-pressed')).toBe('true');
          await overviewFirst(page, '回款催收');
          await page.reload();
          await page.locator('button[aria-pressed=true]').waitFor();
          expect(await button(page, '回款催收优先').getAttribute('aria-pressed')).toBe('true');
          await overviewFirst(page, '回款催收');
          checkpoints.push('overview:order-then-receivable-and-reload');
          const weight = await activeNavigationWeight(page, width, '业务中心', '经营预警概览');
          const detail = dialog(page, '经营单据明细');
          await button(page, '0019').click();
          await visible(page, '缺签收凭据本身不判延期。');
          await record(page, 'order-detail', weight, detail);
          await detail.getByRole('button', { name: '关闭', exact: true }).click();
          await detail.waitFor({ state: 'hidden' });
          await button(page, 'HT-77').click();
          await page.getByText(/人工补录说明 ·/).waitFor();
          await button(page, '补录历史').click();
          await visible(page, '客户确认了修订后的回款日期。');
          await record(page, 'receipt-history', weight, detail);
        });

        await step('analysis', async () => {
          const page = await login('EMPLOYEE');
          await navigate(page, width, '业务中心', 'OTC 场景分析');
          await heading(page, 'OTC 场景分析').waitFor();
          const weight = await activeNavigationWeight(page, width, '业务中心', 'OTC 场景分析');
          await page.getByLabel('分析场景').selectOption('receivables');
          await button(page, '运行分析').click();
          await visible(page, restricted);
          await page.locator('main figure svg').first().waitFor();
          expect(await page.locator('main figure svg').count()).toBeGreaterThanOrEqual(2);
          await visible(page, '假设与限制');
          expect(await page.locator('main details[open]').count()).toBe(0);
          await page.getByText('假设与限制', { exact: true }).click();
          await button(page, '海川合同.pdf').click();
          const evidence = dialog(page, '原始依据');
          await evidence.getByRole('heading', { name: '合同原文定位', exact: true }).waitFor();
          await evidence.getByRole('button', { name: '查看整页原件定位', exact: true }).click();
          const original = evidence.getByRole('region', { name: '整页原件', exact: true });
          await original.getByRole('img', { name: '海川合同.pdf，第 1 页', exact: true }).waitFor();
          await original.locator('[aria-label="原文高亮"]').waitFor();
          await expect.poll(() => original.evaluate((node) => {
            const image = node.querySelector<HTMLImageElement>('img');
            const anchor = node.querySelector('[aria-label="原文高亮"]')?.getBoundingClientRect();
            const pageBox = image?.getBoundingClientRect();
            return Boolean(image?.complete && image.naturalWidth > 0 && anchor && pageBox
              && anchor.width > 0 && anchor.height > 0 && anchor.left >= pageBox.left
              && anchor.right <= pageBox.right && anchor.top >= pageBox.top && anchor.bottom <= pageBox.bottom);
          }), { timeout: 10_000 }).toBe(true);
          checkpoints.push('analysis:official-page-and-anchor');
          expect(deniedMaterial.test(await page.locator('main').innerText())).toBe(false);
          expect(deniedMaterial.test(await evidence.innerText())).toBe(false);
          await record(page, 'analysis-evidence', weight);
        });

        await step('report', async () => {
          const report = reports[widths.indexOf(width)];
          const recipient = await login('EMPLOYEE');
          await navigate(recipient, width, '业务中心', '分析报告库');
          await heading(recipient, '分析报告库').waitFor();
          const recipientWeight = await activeNavigationWeight(recipient, width, '业务中心', '分析报告库');
          async function recipientCannotSee() {
            // 共用的接口分享报告仅作为已加载列表的正对照。
            await button(recipient, required('MAKB_E2E_REFERENCE_REPORT')).waitFor();
            expect(await button(recipient, report.title).count()).toBe(0);
          }
          await recipientCannotSee();
          checkpoints.push('share:before-denied');
          const page = await login('CHAIR');
          await navigate(page, width, '业务中心', '分析报告库');
          await heading(page, '分析报告库').waitFor();
          const weight = await activeNavigationWeight(page, width, '业务中心', '分析报告库');
          await button(page, report.title).click();
          const detail = dialog(page, report.title);
          await detail.getByRole('heading', { name: report.title, exact: true }).waitFor();
          const choices = dialog(page, '指定分享对象');
          const person = choices.getByRole('checkbox', { name: required('MAKB_E2E_EMPLOYEE'), exact: true });
          const risk = dialog(page, '确认分享风险');
          async function requestShare() {
            await detail.getByRole('button', { name: '分享', exact: true }).click();
            await choices.getByText('指定人员', { exact: true }).waitFor();
            expect(await person.isChecked()).toBe(false);
            await person.click();
            const response = await reportResponse(page, report.id, '/share', 'POST',
              () => choices.getByRole('button', { name: '分享', exact: true }).click());
            expect(response.status()).toBe(409);
            expect(response.request().postDataJSON()).toMatchObject({ acknowledge_restricted: false, department_ids: [] });
            await risk.getByRole('heading', { name: '确认分享风险', exact: true }).waitFor();
            const { detail: warning } = JSON.parse((await response.body()).toString('utf8')) as { detail: string };
            expect(typeof warning === 'string' && warning.length > 0).toBe(true);
            expect((await risk.locator('[role="alert"]').innerText()).trim() === warning).toBe(true);
          }
          await requestShare();
          await record(page, 'report-share-warning', weight);
          await recipient.reload();
          await recipientCannotSee();
          checkpoints.push('share:without-confirmation-denied');
          await risk.getByRole('button', { name: '返回修改', exact: true }).click();
          const discardPrompt = page.locator('[role="dialog"]').filter({
            has: page.getByText('舍弃未保存的修改？', { exact: true }),
          });
          const cancel = choices.getByRole('button', { name: '取消', exact: true });
          await cancel.click();
          await discardPrompt.getByRole('button', { name: '继续编辑', exact: true }).click();
          await discardPrompt.waitFor({ state: 'hidden' });
          expect(await person.isChecked()).toBe(true);
          shareDecisions.push('continue-retains-recipient');
          await cancel.click();
          await discardPrompt.getByRole('button', { name: '舍弃', exact: true }).click();
          await discardPrompt.waitFor({ state: 'hidden' });
          await choices.waitFor({ state: 'hidden' });
          await detail.getByRole('heading', { name: report.title, exact: true }).waitFor();
          shareDecisions.push('discard-closes-only-share');
          await recipient.reload();
          await recipientCannotSee();
          checkpoints.push('share:after-cancel-denied');
          await requestShare();
          const accepted = await reportResponse(page, report.id, '/share', 'POST',
            () => risk.getByRole('button', { name: '确认分享', exact: true }).click());
          expect(accepted.status()).toBe(204);
          expect(accepted.request().postDataJSON()).toMatchObject({ acknowledge_restricted: true, department_ids: [] });
          await detail.getByText('报告已分享给所选对象。', { exact: true }).waitFor();
          shareDecisions.push('new-risk-confirmed');
          await recipient.reload();
          const projected = await reportResponse(recipient, report.id, '', 'GET', () => button(recipient, report.title).click());
          expect(projected.status()).toBe(200);
          const projection = JSON.parse((await projected.body()).toString('utf8')) as { id: number; title: string; snapshot: unknown };
          expect(projection.id).toBe(report.id);
          expect(projection.title).toBe(report.title);
          expect(projection.snapshot === null).toBe(true);
          const recipientDetail = dialog(recipient, report.title);
          await recipientDetail.getByRole('heading', { name: report.title, exact: true }).waitFor();
          await recipientDetail.getByText('报告包含超出当前可查范围的经营数据，本次仅显示报告信息。', { exact: true }).waitFor();
          expect(deniedMaterial.test(await recipient.locator('main').innerText())).toBe(false);
          expect(deniedMaterial.test(await recipientDetail.innerText())).toBe(false);
          expect(await recipientDetail.getByRole('button', { name: '分享', exact: true }).count()).toBe(0);
          checkpoints.push(`share:confirmed-and-projected:${report.id}`);
          await record(recipient, 'report-recipient', recipientWeight);
        });

        await step('governance', async () => {
          const page = await login('ADMIN');
          await navigate(page, width, 'FDE 入企治理', governance);
          await heading(page, governance).waitFor();
          await heading(page, '待确认草案').waitFor();
          const tokenWeight = await activeNavigationWeight(page, width, 'FDE 入企治理', governance);
          await button(page, '签发治理令牌').click();
          await page.getByLabel('令牌名称').waitFor();
          await record(page, 'governance-token-form', tokenWeight);
          await page.goto(`${origin}${drafts[widths.indexOf(width)]}`);
          await heading(page, '调整企业 MCP 发布状态').waitFor();
          const reviewWeight = await activeNavigationWeight(page, width, 'FDE 入企治理', governance);
          await record(page, 'governance-review', reviewWeight);
          const decision = width === 760 ? '确认生效' : '驳回';
          await button(page, decision).click();
          const dialog = page.locator('[role="dialog"]');
          await dialog.getByRole('button', { name: decision, exact: true }).click();
          await visible(page, width === 760 ? '已确认' : '已驳回');
          checkpoints.push(`governance:${width === 760 ? 'confirmed' : 'rejected'}`);
          await record(page, 'governance-decided', reviewWeight);
        });

        await step('governance-denied', async () => {
          const page = await login('EMPLOYEE');
          await page.goto(`${origin}/services/mcp/fde`);
          await visible(page, '当前账号无权访问此页面');
          expect(await heading(page, '待确认草案').count()).toBe(0);
          await link(page, '返回首页').click();
          await heading(page, '经营预警概览').waitFor();
          expect(await link(page, governance).count()).toBe(0);
          checkpoints.push('governance:employee-denied');
        });
      }
    } finally {
      await Promise.all(pages.map((page) => page.close()));
      writeFileSync(join(output, `${current}-${width}.json`), JSON.stringify({
        chrome: browser.version(), phase: current, width, runId, build, readings, failures, checkpoints, shareDecisions,
      }, null, 2));
    }

    expect.soft(failures).toEqual([]);
    expect(readings.length).toBeGreaterThan(0);
    for (const { step, geometry: current } of readings) {
      expect.soft(current.viewport, step).toBe(width);
      expect.soft(current.documentWidth, step).toBe(width);
      expect.soft(current.overflow, step).toEqual([]);
      expect.soft(current.weights, step).toEqual(['400', '500', '600']);
      expect.soft(current.devCopy, step).toEqual([]);
      expect.soft(current.roleWeights, step).toEqual({ title: '600', body: '400', activeNavigation: '500' });
      if (step === 'order-detail' || step === 'receipt-history') {
        expect.soft(current.detailPlacement, step).not.toBeNull();
        expect.soft(current.detailPlacement?.rightGap, step).toBe(0);
        expect.soft(current.detailPlacement?.left, step).toBeGreaterThanOrEqual(0);
        expect.soft(current.detailPlacement?.width, step).toBe(720);
        if (width !== 1440) {
          expect.soft(current.detailPlacement?.columns, step).toBe(width === 960 ? 2 : 1);
        }
      }
    }
  }, 75_000);
});
