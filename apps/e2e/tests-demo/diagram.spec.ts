import { mkdir, readFile, writeFile } from 'node:fs/promises'
import path from 'node:path'

import AxeBuilder from '@axe-core/playwright'
import type { Page } from '@playwright/test'
import { expect, test } from '@playwright/test'

// The application diagram (cost map stage 4, ADR-023 screen 5) on the demo build, served under
// /demo/ with no API (playwright.demo.config.ts): axe in light and dark at two widths, the
// keyboard path through every resource, no sideways scroll on a phone, the three exports, and
// the bundled icons and layout worker loading under the base path. The E2E stack's fake AWS has
// no map discovery; the demo's sample workspace has the three-tier application "shop-prod".

const TAGS = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa', 'best-practice']
const REPORTS = path.join(import.meta.dirname, '..', 'reports', 'a11y-demo')
const STRICT = process.env.E2E_A11Y_STRICT !== '0'
const WIDTHS = [
  { name: '1280', width: 1280, height: 800 },
  { name: '390', width: 390, height: 844 },
] as const
const THEMES = ['light', 'dark'] as const
const APP = 'shop-prod'

type Theme = (typeof THEMES)[number]

/** Opens the sample workspace's shop-prod diagram in the given theme (set before load). */
async function openDiagram(page: Page, theme: Theme = 'light') {
  await page.emulateMedia({ colorScheme: theme })
  // The app applies a stored choice before React starts; without one it follows the system.
  await page.addInitScript((t) => localStorage.setItem('cloudoptics.theme', t), theme)
  await page.goto('./')
  await expect(page.getByRole('heading', { level: 1, name: 'Overview' })).toBeVisible()
  await page.goto('./#/applications')
  await page.getByRole('link', { name: `Diagram of ${APP}` }).first().click()
  await expect(page.getByRole('heading', { level: 1, name: APP })).toBeVisible()
  const region = page.getByRole('region', { name: `Diagram of ${APP}` })
  await expect(region.getByRole('button').first()).toBeVisible()
  // The #149 correction: check the theme really applied, not just that a class was set.
  expect(await page.evaluate(() => document.documentElement.dataset.theme)).toBe(theme)
  // And the drawing really paints in it: the canvas and labels use the theme's colours.
  const paint = await page.evaluate(() => {
    const probe = document.createElement('span')
    document.body.append(probe)
    const css = (v: string) => ((probe.style.color = `var(${v})`), getComputedStyle(probe).color)
    const tokens = { surface: css('--surface-1'), text: css('--text-primary') }
    probe.remove()
    const canvas = document.querySelector('rect[data-canvas]')!
    const label = document.querySelector('[data-box] > text')!
    return { ...tokens, canvas: getComputedStyle(canvas).fill, label: getComputedStyle(label).fill }
  })
  expect(paint.canvas).toBe(paint.surface)
  expect(paint.label).toBe(paint.text)
  return region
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

test.describe('application diagram (demo build)', () => {
  test('diagram axe clean light and dark at 1280 and 390', async ({ browser }) => {
    test.setTimeout(240_000)
    const results: Result[] = []
    for (const theme of THEMES) {
      for (const size of WIDTHS) {
        const context = await browser.newContext({ viewport: { width: size.width, height: size.height } })
        const page = await context.newPage()
        const region = await openDiagram(page, theme)
        results.push(await audit(page, `diagram, ${theme}, ${size.name}`))
        await region.getByRole('button').first().click()
        await expect(page.getByRole('dialog')).toBeVisible()
        results.push(await audit(page, `diagram with detail open, ${theme}, ${size.name}`))
        await page.getByRole('radio', { name: 'Table' }).check()
        await expect(page.getByRole('table', { name: `Resources in ${APP}` })).toBeVisible()
        results.push(await audit(page, `table, ${theme}, ${size.name}`))
        await context.close()
      }
    }
    const lines = [
      `# Diagram accessibility (axe-core, demo build, ${test.info().project.name})`,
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
    await writeFile(path.join(out, 'diagram.md'), lines.join('\n'))
    await writeFile(path.join(out, 'diagram.json'), JSON.stringify(results, null, 2))
    const total = results.reduce((n, r) => n + r.violations.length, 0)
    console.log(`axe (diagram, demo): ${total} violation(s) in ${results.length} states`)
    if (STRICT) expect(total, lines.join('\n')).toBe(0)
  })

  test('keyboard reaches every resource', async ({ page }) => {
    const region = await openDiagram(page)
    const count = await region.locator('[data-node]').count()
    expect(count).toBeGreaterThan(3)
    // Tab into the drawing: one tab stop for all the resources.
    let inDrawing = false
    for (let i = 0; i < 60 && !inDrawing; i++) {
      await page.keyboard.press('Tab')
      inDrawing = await page.evaluate(() => document.activeElement?.hasAttribute('data-node') ?? false)
    }
    expect(inDrawing).toBe(true)
    const seen = new Set<string>()
    const active = () => page.evaluate(() => document.activeElement?.getAttribute('data-node') ?? '')
    seen.add(await active())
    for (let i = 1; i < count; i++) {
      await page.keyboard.press('ArrowRight')
      seen.add(await active())
    }
    expect(seen.size).toBe(count)
    // Enter opens the detail; Escape closes it and returns focus to the resource.
    const last = await active()
    await page.keyboard.press('Enter')
    const dialog = page.getByRole('dialog')
    await expect(dialog).toBeVisible()
    expect(await page.evaluate(() => Boolean(document.activeElement?.closest('[role="dialog"]')))).toBe(true)
    await page.keyboard.press('Escape')
    await expect(dialog).toBeHidden()
    expect(await active()).toBe(last)
    // The zoom buttons work from the keyboard.
    const svg = region.locator('svg[role="group"]').first()
    const before = Number(await svg.getAttribute('width'))
    await page.getByRole('button', { name: 'Zoom in' }).focus()
    await page.keyboard.press('Enter')
    await expect.poll(async () => Number(await svg.getAttribute('width'))).toBeGreaterThan(before)
    await page.getByRole('button', { name: 'Actual size' }).focus()
    await page.keyboard.press('Space')
    await expect.poll(async () => Number(await svg.getAttribute('width'))).toBe(before)
    // The table lists the same resources.
    await page.getByRole('radio', { name: 'Table' }).check()
    const rows = page.getByRole('table', { name: `Resources in ${APP}` }).locator('tbody tr')
    await expect(rows).toHaveCount(count)
  })

  test('badges fit their resource and box totals never cover box names, in USD, Local and Both', async ({ page }) => {
    // Real text measurement (getBBox): CI's Linux fonts render wider than Windows.
    const region = await openDiagram(page)
    for (const mode of ['USD', 'Local', 'Both']) {
      await page.getByRole('button', { name: mode, exact: true }).click()
      await expect(page.getByRole('button', { name: mode, exact: true })).toHaveAttribute('aria-pressed', 'true')
      const bad = await region.evaluate((root) => {
        const out: string[] = []
        for (const node of root.querySelectorAll<SVGGElement>('[data-node]')) {
          const r = node.querySelector('rect')!.getBBox()
          for (const t of node.nextElementSibling!.querySelectorAll<SVGTextElement>('[data-badge] text')) {
            const b = t.getBBox()
            if (b.x < r.x - 0.5 || b.x + b.width > r.x + r.width + 0.5) out.push(`badge "${t.textContent}" is ${b.width.toFixed(1)}px wide`)
          }
        }
        for (const box of root.querySelectorAll<SVGGElement>('[data-box]')) {
          const texts = box.querySelectorAll<SVGTextElement>(':scope > text')
          if (texts.length < 2) continue
          const r = box.querySelector<SVGRectElement>(':scope > rect')!.getBBox()
          const [name, total] = [texts[0]!.getBBox(), texts[1]!.getBBox()]
          const apart = total.y >= name.y + name.height || total.x >= name.x + name.width || total.x + total.width <= name.x
          if (!apart) out.push(`total "${texts[1]!.textContent}" covers "${texts[0]!.textContent}"`)
          if (total.x + total.width > r.x + r.width + 0.5) out.push(`total "${texts[1]!.textContent}" leaves its box`)
        }
        return out
      })
      expect(bad, mode).toEqual([])
    }
  })

  test('no sideways scroll outside the diagram at 390', async ({ browser }) => {
    const context = await browser.newContext({ viewport: { width: 390, height: 844 } })
    const page = await context.newPage()
    await openDiagram(page)
    // The drawing may scroll inside its own region (WCAG 1.4.10 exempts diagrams); the page may not.
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)
    expect(overflow).toBeLessThanOrEqual(0)
    await page.getByRole('radio', { name: 'Table' }).check()
    await expect(page.getByRole('table', { name: `Resources in ${APP}` })).toBeVisible()
    expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0)
    await context.close()
  })

  test('exports download with the right names and content', async ({ page }) => {
    await openDiagram(page)
    const exports = page.getByRole('group', { name: 'Export' })
    const save = async (label: string) => {
      const [download] = await Promise.all([page.waitForEvent('download'), exports.getByRole('button', { name: label }).click()])
      const file = await download.path()
      return { name: download.suggestedFilename(), bytes: await readFile(file) }
    }

    const svg = await save('SVG')
    expect(svg.name).toBe(`${APP}.svg`)
    const text = svg.bytes.toString('utf8')
    expect(text).toContain('<svg')
    expect(text).not.toContain('<script')
    for (const m of text.matchAll(/\shref="([^"]*)"/g)) expect(m[1]).toMatch(/^data:image\/svg\+xml;base64,/)

    const drawio = await save('draw.io (.drawio)')
    expect(drawio.name).toBe(`${APP}.drawio`)
    const xml = drawio.bytes.toString('utf8')
    const root = await page.evaluate((x) => {
      const doc = new DOMParser().parseFromString(x, 'application/xml')
      return doc.querySelector('parsererror') ? 'parsererror' : doc.documentElement.tagName
    }, xml)
    expect(root).toBe('mxfile')

    const png = await save('PNG (opens in diagrams.net)')
    expect(png.name).toBe(`${APP}.drawio.png`)
    const b = png.bytes
    expect([...b.subarray(0, 8)]).toEqual([137, 80, 78, 71, 13, 10, 26, 10])
    // Walk the chunks: a tEXt "mxfile" chunk comes before the first IDAT.
    const types: string[] = []
    let keyword = ''
    for (let at = 8; at + 12 <= b.length; ) {
      const length = b.readUInt32BE(at)
      const type = b.subarray(at + 4, at + 8).toString('latin1')
      types.push(type)
      if (type === 'tEXt') keyword = b.subarray(at + 8, at + 8 + length).toString('latin1').split('\0')[0]!
      at += 12 + length
      if (type === 'IEND') break
    }
    expect(keyword).toBe('mxfile')
    expect(types.indexOf('tEXt')).toBeLessThan(types.indexOf('IDAT'))
  })

  test('diagram works under the demo base path', async ({ page }) => {
    const failed: string[] = []
    const icons: string[] = []
    const workers: string[] = []
    page.on('response', (r) => {
      if (r.status() >= 400) failed.push(`${r.status()} ${r.url()}`)
      if (r.url().includes('/aws-icons/')) icons.push(new URL(r.url()).pathname)
    })
    page.on('requestfailed', (r) => failed.push(`failed ${r.url()}`))
    page.on('worker', (w) => workers.push(new URL(w.url()).pathname))
    const region = await openDiagram(page)
    await expect(region.locator('image').first()).toBeVisible()
    // Every icon has decoded (an <image> that failed to load has no size to draw).
    await expect.poll(() => icons.length).toBeGreaterThan(0)
    for (const p of icons) expect(p).toMatch(/^\/demo\/aws-icons\/2026-07-31\/[\w.-]+\.svg$/)
    expect(workers.some((w) => /^\/demo\/assets\/elk-worker\.min-[\w-]+\.js$/.test(w))).toBe(true)
    expect(failed).toEqual([])
  })
})
