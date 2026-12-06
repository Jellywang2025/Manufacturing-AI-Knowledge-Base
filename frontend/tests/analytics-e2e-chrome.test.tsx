import { mkdirSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { join } from 'node:path';
import { afterAll, beforeAll, describe, expect, test } from 'vitest';

// 由后端同一业务用例提供本机 Chrome、Playwright 及真实回环地址。
// 默认前端单测环境没有该浏览器，单独登记跳过。
type Locator = {
  click(): Promise<void>;
  fill(value: string): Promise<void>;
  getAttribute(name: string): Promise<string | null>;
  getByRole(role: string, options: { name: string; exact?: boolean }): Locator;
  selectOption(value: string): Promise<void>;
  count(): Promise<number>;
  first(): Locator;
  innerText(): Promise<string>;
  waitFor(options?: { state: 'visible' | 'hidden' }): Promise<void>;
};
type Page = {
  goto(url: string): Promise<unknown>;
  reload(): Promise<unknown>;
  close(): Promise<void>;
  setDefaultTimeout(timeout: number): void;
  getByRole: Locator['getByRole'];
  getByLabel(label: string, options?: { exact: boolean }): Locator;
  getByText(text: string | RegExp, options?: { exact: boolean }): Locator;
  locator(selector: string): Locator;
  screenshot(options: { path: string; fullPage: boolean }): Promise<unknown>;
  evaluate<R>(callback: () => R | Promise<R>): Promise<R>;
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
type Geometry = Awaited<ReturnType<typeof geometry>>;
type Reading = { step: string; geometry: Geometry };

function required(key: string) {
  const value = process.env[key];
  if (!value) throw new Error(`Chrome 联测缺少 ${key}`);
  return value;
}

const origin = process.env.MAKB_E2E_ORIGIN;
const phase = process.env.MAKB_E2E_PHASE;
const widths = [1440, 960, 760];
const overview = '/analysis/overview';
const governance = '治理令牌与待确认草案';
const restricted = '另有受限关联文件，您当前无查阅权限，本次分析未纳入其条款';

const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true });
const heading = (page: Page, name: string) => page.getByRole('heading', { name, exact: true });
const link = (page: Page, name: string) => page.getByRole('link', { name, exact: true });
const visible = (page: Page, copy: string) => page.getByText(copy, { exact: true }).waitFor();

async function signIn(page: Page, role: 'CHAIR' | 'EMPLOYEE' | 'ADMIN') {
  await page.goto(`${origin}${overview}`);
  await page.getByLabel('用户名', { exact: true }).fill(required(`MAKB_E2E_${role}`));
  const kind = role === 'ADMIN' ? 'ADMIN' : 'EMPLOYEE';
  await page.getByLabel('密码', { exact: true }).fill(required(`MAKB_E2E_${kind}_PASSWORD`));
  await button(page, '登录').click();
  await button(page, '退出登录').waitFor();
  if (role === 'ADMIN') {
    await page.getByLabel('企业工作空间').selectOption(required('MAKB_E2E_WORKSPACE'));
  }
}

async function geometry(page: Page) {
  return page.evaluate(async () => {
    await document.fonts.ready;
    await new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve())));
    const viewport = document.documentElement.clientWidth;
    const nodes = [...document.querySelectorAll<HTMLElement>(
      'main, main *, header, header *, nav, nav *, dialog[open], dialog[open] *',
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
    const list = document.querySelector('.overview-lists')?.getBoundingClientRect();
    const detail = document.querySelector('[aria-label=经营单据明细]')?.getBoundingClientRect();
    const detailPlacement = list && detail ? {
      right: Math.round(detail.left - list.right),
      below: Math.round(detail.top - list.bottom),
      width: Math.round(detail.width),
      columns: document.querySelector('.overview-detail .overview-detail-stack') instanceof HTMLElement
        ? getComputedStyle(document.querySelector('.overview-detail .overview-detail-stack') as HTMLElement)
          .gridTemplateColumns.split(' ').length : null,
    } : null;
    return {
      viewport: innerWidth,
      documentWidth: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth),
      overflow,
      weights: [...new Set(visibleText.map(({ weight }) => weight))].sort(),
      invalidWeightExamples: visibleText.filter(({ weight }) => !['400', '500', '600'].includes(weight))
        .slice(0, 8).map(({ weight, copy }) => ({ weight, copy: copy.slice(0, 55) })),
      devCopy,
      detailPlacement,
    };
  });
}

describe.skipIf(!origin)('AC-07 实际 Chrome 与正式业务入口', () => {
  let browser: Browser;
  let output: string;

  beforeAll(async () => {
    const load = createRequire(import.meta.url);
    const { chromium } = load(required('MAKB_E2E_PLAYWRIGHT')) as Playwright;
    browser = await chromium.launch({ executablePath: required('MAKB_E2E_CHROME'), headless: true });
    output = required('MAKB_E2E_ARTIFACTS');
    mkdirSync(output, { recursive: true });
  }, 45_000);

  afterAll(async () => { await browser?.close(); });

  test.each(widths)('%ipx 的正式页面、业务动作、字重与溢出', async (width) => {
    const readings: Reading[] = [];
    const failures: { step: string; error: string }[] = [];
    const pages: Page[] = [];

    async function login(role: 'CHAIR' | 'EMPLOYEE' | 'ADMIN') {
      const page = await browser.newPage({ viewport: { width, height: 900 } });
      pages.push(page);
      page.setDefaultTimeout(12_000);
      await signIn(page, role);
      return page;
    }

    async function record(page: Page, step: string) {
      const observation = await geometry(page);
      readings.push({ step, geometry: observation });
      await page.screenshot({ path: join(output, `${phase}-${width}-${step}.png`), fullPage: true });
    }

    async function step(name: string, operation: () => Promise<void>) {
      try {
        await operation();
      } catch (error) {
        failures.push({ step: name, error: error instanceof Error ? error.message : String(error) });
      }
    }

    try {
      const light = phase === 'red' ? '红灯' : phase === 'green' ? '绿灯' : '黄灯';
      await step('publication', async () => {
        const page = await login(phase === 'red' ? 'ADMIN' : 'CHAIR');
        await link(page, 'MCP 服务发布').click();
        await heading(page, 'MCP 服务发布').waitFor();
        await visible(page, light);
        await visible(page, phase === 'red' ? '未发布' : '已发布');
        await record(page, 'publication');
      });

      if (phase === 'yellow') {
        await step('overview', async () => {
          const page = await login('CHAIR');
          await heading(page, '经营预警概览').waitFor();
          await button(page, '订单跟进优先').click();
          await button(page, '回款催收优先').click();
          await page.reload();
          await page.locator('button[aria-pressed=true]').waitFor();
          expect(await button(page, '回款催收优先').getAttribute('aria-pressed')).toBe('true');
          await button(page, '0019').click();
          await visible(page, '缺签收凭据本身不判延期。');
          await record(page, 'order-detail');
          await button(page, 'HT-77').click();
          await page.getByText(/人工补录说明 ·/).waitFor();
          await button(page, '补录历史').click();
          await visible(page, '客户确认了修订后的回款日期。');
          await record(page, 'receipt-history');
        });

        await step('analysis', async () => {
          const page = await login('EMPLOYEE');
          await link(page, 'OTC 场景分析').click();
          await heading(page, 'OTC 场景分析').waitFor();
          await page.getByLabel('分析场景').selectOption('receivables');
          await button(page, '运行分析').click();
          await visible(page, restricted);
          await page.locator('main figure svg').first().waitFor();
          expect(await page.locator('main figure svg').count()).toBeGreaterThanOrEqual(2);
          await visible(page, '假设与限制');
          expect(await page.locator('main details[open]').count()).toBe(0);
          await page.getByText('假设与限制', { exact: true }).click();
          await button(page, '海川合同.pdf').click();
          await heading(page, '合同原文定位').waitFor();
          await button(page, '查看整页原件定位').waitFor();
          expect(await page.locator('main').innerText()).not.toMatch(/KJ827|827[,.]?461|核价专线/);
          await record(page, 'analysis-evidence');
        });

        await step('report', async () => {
          const page = await login('CHAIR');
          await link(page, '分析报告库').click();
          await button(page, required('MAKB_E2E_REPORT')).click();
          await heading(page, required('MAKB_E2E_REPORT')).waitFor();
          await button(page, '分享').click();
          await visible(page, '指定人员');
          const dialog = page.locator('dialog[open]');
          await dialog.getByRole('checkbox', { name: required('MAKB_E2E_EMPLOYEE'), exact: true }).click();
          await dialog.getByRole('button', { name: '分享', exact: true }).click();
          await heading(page, '确认分享风险').waitFor();
          await record(page, 'report-share-warning');

          const recipient = await login('EMPLOYEE');
          await link(recipient, '分析报告库').click();
          await button(recipient, required('MAKB_E2E_REPORT')).click();
          await heading(recipient, required('MAKB_E2E_REPORT')).waitFor();
          await visible(recipient, '报告包含超出当前可查范围的经营数据，本次仅显示报告信息。');
          expect(await recipient.locator('main').innerText()).not.toMatch(/KJ827|827[,.]?461|核价专线/);
          await record(recipient, 'report-recipient');
        });

        await step('governance', async () => {
          const page = await login('ADMIN');
          await link(page, governance).click();
          await heading(page, governance).waitFor();
          await heading(page, '待确认草案').waitFor();
          await button(page, '签发治理令牌').click();
          await page.getByLabel('令牌名称').waitFor();
          await record(page, 'governance-token-form');
          const routes = JSON.parse(required('MAKB_E2E_DRAFT_URLS')) as string[];
          await page.goto(`${origin}${routes[widths.indexOf(width)]}`);
          await heading(page, '调整企业 MCP 发布状态').waitFor();
          await record(page, 'governance-review');
          const decision = width === 760 ? '确认生效' : '驳回';
          await button(page, decision).click();
          const dialog = page.locator('dialog[open]');
          await dialog.getByRole('button', { name: decision, exact: true }).click();
          await visible(page, width === 760 ? '已确认' : '已驳回');
          await record(page, 'governance-decided');
        });

        await step('governance-denied', async () => {
          const page = await login('EMPLOYEE');
          await page.goto(`${origin}/services/mcp/fde`);
          await heading(page, '经营预警概览').waitFor();
          expect(await link(page, governance).count()).toBe(0);
        });
      }
    } finally {
      writeFileSync(join(output, `${phase}-${width}.json`), JSON.stringify({
        chrome: browser.version(), phase, width, readings, failures,
      }, null, 2));
      await Promise.all(pages.map((page) => page.close()));
    }

    expect.soft(failures).toEqual([]);
    expect(readings.length).toBeGreaterThan(0);
    for (const { step, geometry: current } of readings) {
      expect.soft(current.viewport, step).toBe(width);
      expect.soft(current.documentWidth, step).toBe(width);
      expect.soft(current.overflow, step).toEqual([]);
      expect.soft(current.weights, step).toEqual(['400', '500', '600']);
      expect.soft(current.devCopy, step).toEqual([]);
      if (step === 'order-detail' || step === 'receipt-history') {
        expect.soft(current.detailPlacement, step).not.toBeNull();
        if (width === 1440) {
          expect.soft(current.detailPlacement?.right, step).toBeGreaterThanOrEqual(0);
          expect.soft(current.detailPlacement?.width, step).toBeGreaterThanOrEqual(360);
          expect.soft(current.detailPlacement?.width, step).toBeLessThanOrEqual(406);
        } else {
          expect.soft(current.detailPlacement?.below, step).toBeGreaterThanOrEqual(0);
          expect.soft(current.detailPlacement?.columns, step).toBe(width === 960 ? 2 : 1);
        }
      }
    }
  }, 75_000);
});
