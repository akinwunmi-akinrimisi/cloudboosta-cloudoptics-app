import { mkdir, writeFile } from 'node:fs/promises'
import path from 'node:path'

import AxeBuilder from '@axe-core/playwright'
import type { Browser, Page } from '@playwright/test'
import { expect, test } from '@playwright/test'

// Deployment advice on the demo build (cost map S5b plan Task 36), served under /demo/ with no API
// (playwright.demo.config.ts): axe in light and dark at 1280 and 390 px on every screen, the
// opt-in dialog's focus trap, keyboard reach on the tune cards and the chart's table, the review
// gate's pending and approved rows, the print layout, and Cloudboosta's staff review screen. The
// demo's sample workspace: "Orders" is confirmed (its Fargate option is being checked), "shop-prod"
// is a suggestion this spec confirms (its Fargate option is approved, with a vetoed stretch).

const TAGS = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa', 'best-practice']
const REPORTS = path.join(import.meta.dirname, '..', 'reports', 'a11y-demo')
const STRICT = process.env.E2E_A11Y_STRICT !== '0'
const WIDTHS = [
  { name: '1280', width: 1280, height: 800 },
  { name: '390', width: 390, height: 844 },
] as const
const THEMES = ['light', 'dark'] as const
type Theme = (typeof THEMES)[number]

const BEING_CHECKED = 'Being checked by Cloudboosta'
const REVIEWED = 'Reviewed by Cloudboosta'
const OTHER_WAYS = 'Other ways to run it'

async function start(page: Page, theme: Theme = 'light') {
  await page.emulateMedia({ colorScheme: theme })
  await page.addInitScript((t) => localStorage.setItem('cloudoptics.theme', t), theme)
  await page.goto('./')
  await expect(page.getByRole('heading', { level: 1, name: 'Overview' })).toBeVisible()
  // The theme really applied (the #149 correction), not just a stored choice.
  expect(await page.evaluate(() => document.documentElement.dataset.theme)).toBe(theme)
}

async function openApp(page: Page, name: string) {
  await page.goto('./#/applications')
  await page.getByRole('link', { name, exact: true }).first().click()
  await expect(page.getByRole('heading', { level: 1, name })).toBeVisible()
}

/** shop-prod starts as a suggestion: confirm it so its deployment advice shows. */
async function confirmShop(page: Page) {
  await openApp(page, 'shop-prod')
  await page.getByRole('button', { name: 'Confirm', exact: true }).click()
  await expect(page.getByRole('region', { name: OTHER_WAYS })).toBeVisible()
}

/** No sideways scroll on the page itself (tables scroll inside their own regions). */
async function noPageScroll(page: Page) {
  const { scroll, client } = await page.evaluate(() => ({ scroll: document.documentElement.scrollWidth, client: document.documentElement.clientWidth }))
  expect(scroll, 'page scrolls sideways').toBeLessThanOrEqual(client)
}

interface Result {
  name: string
  violations: { id: string; impact: string | null; help: string; nodes: number; targets: string[] }[]
}

async function audit(page: Page, name: string): Promise<Result> {
  const r = await new AxeBuilder({ page }).withTags(TAGS).analyze()
  return {
    name,
    violations: r.violations.map((v) => ({
      id: v.id,
      impact: v.impact ?? null,
      help: v.help,
      nodes: v.nodes.length,
      targets: v.nodes.slice(0, 5).map((n) => n.target.join(' ')),
    })),
  }
}

async function report(file: string, title: string, results: Result[]) {
  const lines = [
    `# ${title} (axe-core, demo build, ${test.info().project.name})`,
    '',
    `Rules: ${TAGS.join(', ')}.`,
    '',
    '| State | Violations | Elements |',
    '|---|---|---|',
    ...results.map((r) => `| ${r.name} | ${r.violations.length} | ${r.violations.reduce((n, v) => n + v.nodes, 0)} |`),
    '',
    ...results.flatMap((r) =>
      r.violations.flatMap((v) => [`- ${r.name}: **${v.id}** (${v.impact ?? 'n/a'}): ${v.help}`, ...v.targets.map((t) => `  - \`${t}\``)]),
    ),
  ]
  const out = path.join(REPORTS, test.info().project.name)
  await mkdir(out, { recursive: true })
  await writeFile(path.join(out, `${file}.md`), lines.join('\n'))
  await writeFile(path.join(out, `${file}.json`), JSON.stringify(results, null, 2))
  const total = results.reduce((n, r) => n + r.violations.length, 0)
  console.log(`axe (${file}, demo): ${total} violation(s) in ${results.length} states`)
  if (STRICT) expect(total, lines.join('\n')).toBe(0)
}

/** Each width and theme in a fresh context. */
async function everyView(browser: Browser, run: (page: Page, label: string, theme: Theme) => Promise<void>) {
  for (const theme of THEMES) {
    for (const size of WIDTHS) {
      const context = await browser.newContext({ viewport: { width: size.width, height: size.height } })
      const page = await context.newPage()
      await start(page, theme)
      await run(page, `${theme}, ${size.name}`, theme)
      await context.close()
    }
  }
}

test.describe('deployment advice (demo build)', () => {
  test('how it runs and the opt-in dialog are axe clean and keyboard usable', async ({ browser }) => {
    test.setTimeout(300_000)
    const results: Result[] = []
    await everyView(browser, async (page, label) => {
      await openApp(page, 'Orders')
      const how = page.getByRole('region', { name: 'How it runs' })
      await expect(how).toBeVisible()
      results.push(await audit(page, `Orders: how it runs, other ways, ${label}`))
      await noPageScroll(page)
      const entry = page.getByRole('button', { name: 'Turn on traffic reading' })
      await entry.click()
      const dialog = page.getByRole('dialog')
      await expect(dialog).toBeVisible()
      results.push(await audit(page, `opt-in dialog, ${label}`))
      // Focus stays in the dialog however far you Tab (WAI-ARIA APG, modal dialog).
      for (let i = 0; i < 25; i++) {
        await page.keyboard.press('Tab')
        expect(await page.evaluate(() => Boolean(document.activeElement?.closest('[role="dialog"]')))).toBe(true)
      }
      await page.keyboard.press('Shift+Tab')
      expect(await page.evaluate(() => Boolean(document.activeElement?.closest('[role="dialog"]')))).toBe(true)
      // Escape closes it and focus goes back to the button that opened it.
      await page.keyboard.press('Escape')
      await expect(dialog).toBeHidden()
      await expect(entry).toBeFocused()
    })
    await report('deploy-how-it-runs', 'How it runs and the opt-in dialog', results)
  })

  test('tune cards: keyboard reaches mark as done and the IaC copy', async ({ page }) => {
    await start(page)
    await confirmShop(page)
    const tune = page.getByRole('region', { name: 'Tune what you have' })
    await expect(tune).toBeVisible()
    // Tab from the top of the tune panel: a "Mark as done" button, then a details toggle.
    await tune.getByRole('heading', { level: 2 }).click()
    const reached = new Set<string>()
    for (let i = 0; i < 80 && reached.size < 2; i++) {
      await page.keyboard.press('Tab')
      const name = await page.evaluate(() => {
        const el = document.activeElement as HTMLElement | null
        return el?.getAttribute('aria-label') ?? el?.textContent?.trim() ?? ''
      })
      if (name.startsWith('Mark as done')) reached.add('done')
      if (name === 'Show the details') {
        await page.keyboard.press('Enter')
        reached.add('details')
      }
    }
    expect([...reached].sort()).toEqual(['details', 'done'])
    // On to a template's Copy button, opening each card's details on the way (not every move has a template).
    let copy = false
    for (let i = 0; i < 80 && !copy; i++) {
      await page.keyboard.press('Tab')
      const at = await page.evaluate(() => {
        const el = document.activeElement as HTMLElement | null
        const closed = el?.tagName === 'SUMMARY' && !(el.parentElement as HTMLDetailsElement | null)?.open
        return { label: el?.getAttribute('aria-label') ?? '', closed }
      })
      if (at.closed) await page.keyboard.press('Enter')
      copy = at.label.startsWith('Copy the template')
    }
    expect(copy).toBe(true)
  })

  test('other ways: pending row shows no numbers; approved row shows reviewed', async ({ page }) => {
    await start(page)
    await openApp(page, 'Orders')
    const orders = page.getByRole('region', { name: OTHER_WAYS })
    const pending = orders.getByRole('row').filter({ hasText: BEING_CHECKED })
    await expect(pending).toHaveCount(1)
    expect(await pending.textContent()).not.toMatch(/[$₦]|\d/)
    await expect(pending.getByRole('link')).toHaveCount(0)
    await confirmShop(page)
    const shop = page.getByRole('region', { name: OTHER_WAYS })
    const approved = shop.getByRole('row').filter({ hasText: 'ECS on Fargate' })
    await expect(approved).toContainText(REVIEWED)
    await expect(approved).toContainText(/likely \$180\.00/)
  })

  test('break-even chart: hatched stretch labelled; table alternative reachable', async ({ browser }) => {
    test.setTimeout(300_000)
    const results: Result[] = []
    await everyView(browser, async (page, label) => {
      await confirmShop(page)
      await page.getByRole('region', { name: OTHER_WAYS }).getByRole('link', { name: 'ECS on Fargate' }).click()
      await expect(page.getByRole('heading', { level: 1, name: 'ECS on Fargate' })).toBeVisible()
      const chart = page.getByRole('img', { name: /Cost a month as traffic changes/ })
      await expect(chart).toBeVisible()
      const stretch = chart.locator('[data-vetoed]')
      await expect(stretch).toHaveCount(1)
      expect(await stretch.getAttribute('fill')).toMatch(/^url\(#.+\)$/)
      await expect(page.getByRole('list', { name: 'Key' })).toContainText('not possible at this traffic: a task would need more than the largest Fargate size')
      results.push(await audit(page, `option detail, ${label}`))
      await noPageScroll(page)
      // The table: reached by keyboard, opened with Enter (APG disclosure).
      const toggle = page.getByRole('button', { name: 'Show the figures as a table' })
      let reached = false
      await page.getByRole('heading', { level: 2, name: 'Cost as your traffic changes' }).click()
      for (let i = 0; i < 40 && !reached; i++) {
        await page.keyboard.press('Tab')
        reached = await toggle.evaluate((el) => el === document.activeElement)
      }
      expect(reached).toBe(true)
      await page.keyboard.press('Enter')
      // The same button, now named for what it does next, says it is expanded.
      const hide = page.getByRole('button', { name: 'Hide the table' })
      await expect(hide).toBeFocused()
      await expect(hide).toHaveAttribute('aria-expanded', 'true')
      const table = page.getByRole('table', { name: /Cost a month at each traffic level/ })
      await expect(table).toBeVisible()
      await expect(table.getByRole('row').filter({ hasText: 'Not possible at this traffic' }).first()).toBeVisible()
      results.push(await audit(page, `option detail with the table open, ${label}`))
    })
    await report('deploy-option', 'Option detail and break-even chart', results)
  })

  test('report: print media emulation hides navigation', async ({ browser }) => {
    test.setTimeout(300_000)
    const results: Result[] = []
    await everyView(browser, async (page, label) => {
      await confirmShop(page)
      await page.getByRole('link', { name: 'Read the full report' }).click()
      await expect(page.getByRole('heading', { level: 1, name: 'Report: shop-prod' })).toBeVisible()
      await expect(page.getByRole('img', { name: /Cost a month as traffic changes/ })).toBeVisible()
      results.push(await audit(page, `report, ${label}`))
      await noPageScroll(page)
      const print = page.getByRole('button', { name: 'Print or save as PDF' })
      const back = page.getByRole('link', { name: 'Back to shop-prod' })
      await expect(print).toBeVisible()
      await expect(back).toBeVisible()
      await page.emulateMedia({ media: 'print' })
      await expect(page.getByRole('navigation', { name: 'Main' })).toBeHidden()
      await expect(print).toBeHidden()
      // The back link sits outside the report: it is hidden on paper too.
      await expect(back).toBeHidden()
      // A rejected option prints its label (no number).
      await expect(page.locator('[data-deploy-report] td', { hasText: "Not recommended after Cloudboosta's review" })).toBeVisible()
      // The chart's table prints although it is closed on screen.
      await expect(page.locator('[data-deploy-report] [data-chart-table]').first()).toBeVisible()
      await expect(page.getByRole('heading', { level: 2, name: 'Appendix' })).toBeVisible()
      await page.emulateMedia({ media: 'screen' })
      await expect(print).toBeVisible()
    })
    await report('deploy-report', 'Report', results)
  })

  test('staff review screen axe clean', async ({ browser }) => {
    test.setTimeout(300_000)
    const results: Result[] = []
    await everyView(browser, async (page, label) => {
      await page.goto('./#/staff/reviews')
      const queue = page.getByRole('table', { name: 'Other ways to run it: reviews' })
      await expect(queue).toBeVisible()
      await expect(page.getByText("Each view is recorded in that workspace's audit log.")).toBeVisible()
      results.push(await audit(page, `review queue, ${label}`))
      await noPageScroll(page)
      await queue.getByRole('link').first().click()
      await expect(page.getByRole('button', { name: 'Approve' })).toBeVisible()
      results.push(await audit(page, `review, ${label}`))
      await noPageScroll(page)
      // Reject needs a note: the field says so.
      await page.getByRole('button', { name: 'Reject' }).click()
      await expect(page.getByLabel('Note')).toHaveAttribute('aria-invalid', 'true')
      results.push(await audit(page, `review, note missing, ${label}`))
      await page.goto('./#/staff/build-requests/br-0002')
      const builds = page.getByRole('table', { name: 'Build requests' })
      await expect(builds).toBeVisible()
      // 3d-10d: when it was contacted, in the viewer's time zone with the zone named (Africa/Lagos,
      // UTC+1: 11:00Z reads 12:00; the zone's short name is the browser's ICU's, so not pinned here).
      await expect(builds.getByRole('row', { name: /Lagos Grocers/ }).locator('time[datetime="2026-12-15T11:00:00.000Z"]')).toHaveText(/^15 Dec 2026, 12:00 \S+$/)
      // #215's nit: the empty status line stays in the accessibility tree (sr-only, not display: none).
      const line = page.getByRole('main').locator('p[role="status"]')
      await expect(line).toHaveText('')
      expect(await line.evaluate((el) => getComputedStyle(el).display)).not.toBe('none')
      results.push(await audit(page, `build requests, ${label}`))
      // The email's link to a request closed since (3d-10c): read by id and shown closed.
      await page.goto('./#/staff/build-requests/br-0003')
      const card = page.getByRole('region', { name: 'The request from the email' })
      await expect(card).toBeVisible()
      // 3d-10d: when it was contacted and closed (Lagos time), and who closed it.
      await expect(card.locator('time[datetime="2026-12-03T10:00:00.000Z"]')).toHaveText(/^3 Dec 2026, 11:00 \S+$/)
      await expect(card.locator('time[datetime="2026-12-05T16:20:00.000Z"]')).toHaveText(/^5 Dec 2026, 17:20 \S+$/)
      await expect(card.getByRole('definition').filter({ hasText: 'reviewer@example.com' })).toBeVisible()
      results.push(await audit(page, `build requests, closed request from the email, ${label}`))
      await noPageScroll(page)
      await page.goto('./#/staff/acceptance')
      await expect(page.getByRole('region', { name: 'Weekly price checks', exact: true })).toBeVisible()
      results.push(await audit(page, `acceptance, ${label}`))
      await noPageScroll(page)
    })
    await report('deploy-staff', 'Staff screens', results)
  })

  test('no sideways scroll at 320 px', async ({ browser }) => {
    test.setTimeout(180_000)
    const context = await browser.newContext({ viewport: { width: 320, height: 720 } })
    const page = await context.newPage()
    await start(page)
    await openApp(page, 'Orders')
    await expect(page.getByRole('region', { name: OTHER_WAYS })).toBeVisible()
    await noPageScroll(page)
    await confirmShop(page)
    await noPageScroll(page)
    await page.getByRole('region', { name: OTHER_WAYS }).getByRole('link', { name: 'ECS on Fargate' }).click()
    await expect(page.getByRole('img', { name: /Cost a month as traffic changes/ })).toBeVisible()
    await noPageScroll(page)
    await page.goBack()
    await page.getByRole('link', { name: 'Read the full report' }).click()
    await expect(page.getByRole('heading', { level: 1, name: 'Report: shop-prod' })).toBeVisible()
    await noPageScroll(page)
    // 3d-10d: the staff build requests, with the email's closed request and its times.
    await page.goto('./#/staff/build-requests/br-0003')
    await expect(page.getByRole('region', { name: 'The request from the email' }).getByText('reviewer@example.com')).toBeVisible()
    await noPageScroll(page)
    await context.close()
  })
})
