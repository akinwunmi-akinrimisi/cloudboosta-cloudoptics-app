import { expect, test } from '@playwright/test'

import { openSignedIn, seedWorkspace } from './support'

// E2E-LCP: the Daily spend card keeps the chart's room while the chart is on its way, so what
// is under it stays where it is. It moved 188 px (1280 wide) to 196 px (768 and 390) before (a
// layout shift), and a change sentence drawn above the fold for that moment became the page's
// Largest Contentful Paint. The room stays when the chart cannot be loaded, and says why.

// One width per layout of the row: side by side (lg), and stacked at tablet and phone widths.
const VIEWPORTS = [
  { width: 1280, height: 720 },
  { width: 768, height: 1024 },
  { width: 390, height: 844 },
]

// The failed case runs at phone width, where the cards are stacked and nothing else holds the room.
const CASES = [
  ...VIEWPORTS.map((viewport) => ({ viewport, fails: false, what: 'the daily chart arrives' })),
  { viewport: VIEWPORTS[2]!, fails: true, what: 'the daily figures cannot be loaded' },
]

for (const { viewport, fails, what } of CASES) {
  test(`"What changed" does not move when ${what}, ${viewport.width} px wide`, async ({ page, request }) => {
    const ws = await seedWorkspace(request, { scan: false })
    await page.setViewportSize(viewport)

    // The chart's answer is held back, and top spend's too: it shares the chart's row, and once
    // on the page can be as tall as the chart, which would hide a card that kept no room.
    let releaseDaily = () => {}
    let releaseBreakdown = () => {}
    const daily = new Promise<void>((resolve) => (releaseDaily = resolve))
    const breakdown = new Promise<void>((resolve) => (releaseBreakdown = resolve))
    await page.route('**/costs/daily*', async (route) => {
      await daily
      if (fails) await route.fulfill({ status: 500, headers: { 'access-control-allow-origin': '*' }, body: '' })
      else await route.continue()
    })
    await page.route('**/costs/breakdown*', async (route) => {
      await breakdown
      await route.continue()
    })
    await openSignedIn(page, ws.api.token, ws.tenantId, '/overview')

    const heading = page.getByRole('heading', { name: 'What changed' })
    const chart = page.getByRole('img', { name: /^Daily spend/ })
    await expect(heading).toBeVisible({ timeout: 30_000 })
    await expect(chart).toHaveCount(0)
    // Everything above the section that is not held has arrived: the tiles' figures among them.
    await expect(page.getByText('Loading…', { exact: true })).toHaveCount(2)
    // In page coordinates, after the web font: nothing else is left to move the section.
    const top = () =>
      heading.evaluate(async (el) => {
        await document.fonts.ready
        return el.getBoundingClientRect().top + window.scrollY
      })
    const before = await top()

    releaseDaily()
    // A failed answer is asked for once more before the card gives up.
    if (fails) await expect(page.getByText(/^Daily spend could not be loaded/)).toBeVisible()
    else await expect(chart).toBeVisible()
    expect(Math.abs((await top()) - before)).toBeLessThanOrEqual(1)
    releaseBreakdown()
  })
}
