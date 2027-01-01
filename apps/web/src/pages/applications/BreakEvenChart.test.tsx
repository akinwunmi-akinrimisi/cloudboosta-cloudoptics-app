import { cleanup, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it } from 'vitest'

import { breakEvenFor } from '../../api/demoDeployScreens'
import type { BreakEvenView } from '../../api/deploy'
import { BreakEvenChart } from './BreakEvenChart'
import { CHART, DETAIL } from './screenWords'

// Plan Task 33: the break-even chart. Hand-drawn SVG (as components/charts.tsx); the meaning is in
// words and patterns as well as colour (WCAG 1.4.1), and every figure is in a table (FR-UI-06).

const FARGATE = (): BreakEvenView => breakEvenFor('ecs_fargate')
const ngn = (p10: string, p50: string, p90: string) => ({
  currency: 'NGN', p10, p50, p90, estimated: false, rate: '1612.370000', rateDate: '2026-12-01', basis: 'official' as const, noRate: false,
})

afterEach(cleanup)

const draw = (data: BreakEvenView, wanted = 'USD') => render(<BreakEvenChart data={data} option="ECS on Fargate" wanted={wanted} />)

describe('BreakEvenChart', () => {
  it('vetoed stretch is hatched and labelled', () => {
    const { container } = draw(FARGATE())
    const svg = screen.getByRole('img', { name: /Cost a month as traffic changes/ })
    const stretch = svg.querySelector('[data-vetoed]')!
    expect(stretch).not.toBeNull()
    // Filled with a hatch pattern that exists in this chart, not a flat colour.
    const fill = stretch.getAttribute('fill')!
    const id = /^url\(#(.+)\)$/.exec(fill)?.[1]
    expect(id).toBeTruthy()
    expect(container.querySelector(`pattern[id="${id}"]`)).not.toBeNull()
    const label = CHART.vetoed('a task would need more than the largest Fargate size')
    // Labelled on the stretch itself (its title) and in the legend in words.
    expect(stretch.querySelector('title')!.textContent).toContain(label)
    const legend = screen.getByRole('list', { name: /Key/ })
    expect(within(legend).getByText(new RegExp(label))).toBeTruthy()
    // The legend's swatch for it is hatched too.
    expect(legend.querySelector(`[data-swatch="vetoed"] [fill^="url(#"]`)).not.toBeNull()
    // And the chart's description (what a screen reader hears with the chart) says it.
    const words = document.getElementById(svg.getAttribute('aria-describedby')!)!
    expect(words.textContent).toContain(
      CHART.vetoedLine('ECS on Fargate', 'a task would need more than the largest Fargate size', CHART.stretch(12, 20)),
    )
  })

  it('chart has a table alternative', async () => {
    const user = userEvent.setup()
    draw(FARGATE())
    const button = screen.getByRole('button', { name: CHART.tableShow })
    expect(button.getAttribute('aria-expanded')).toBe('false')
    const region = document.getElementById(button.getAttribute('aria-controls')!)!
    expect(region.hidden).toBe(true)
    await user.click(button)
    expect(button.getAttribute('aria-expanded')).toBe('true')
    expect(region.hidden).toBe(false)
    const table = screen.getByRole('table', { name: /Cost a month at each traffic level/ })
    const rows = within(table).getAllByRole('row').slice(1)
    expect(rows).toHaveLength(41)
    expect(rows.filter((r) => r.textContent!.includes(CHART.todayNote))).toHaveLength(1)
    expect(rows.filter((r) => r.textContent!.includes(CHART.notPossible)).length).toBeGreaterThan(0)
    // Keyboard: Enter on the button closes it again (APG disclosure).
    button.focus()
    await user.keyboard('{Enter}')
    expect(button.getAttribute('aria-expanded')).toBe('false')
  })

  it('CUR-AC7 the table lays out the amounts the API converted, as sent (review r2 item 2)', () => {
    const data = FARGATE()
    // The API rounds each amount once and keeps p10 <= p50 <= p90 (deploy_views.show_range); these
    // NGN strings match no USD x rate on purpose, so a chart that converted would print others.
    data.points[0] = {
      k: data.points[0]!.k,
      present: { p10: '10.0031', p50: '10.0034', p90: '10.0040', shown: ngn('16128.00', '16129.00', '16130.00') },
      alt: { p10: '4.9999', p50: '5.0001', p90: '5.0003', shown: ngn('8061.00', '8062.00', '8062.00') },
    }
    draw(data, 'NGN')
    // In the page (hidden until asked for), so it prints.
    const table = screen.getByRole('table', { name: /Cost a month at each traffic level/, hidden: true })
    expect(within(table).getAllByRole('row', { hidden: true })).toHaveLength(42)
    const first = within(table).getAllByRole('row', { hidden: true })[1]!
    const cells = within(first).getAllByRole('cell', { hidden: true }).slice(0, 6).map((c) => c.textContent)
    expect(cells).toEqual(['₦16,128.00', '₦16,129.00', '₦16,130.00', '₦8,061.00', '₦8,062.00', '₦8,062.00'])
  })

  it('today, the 12-week range, the trend and the crossing are in words', () => {
    // The demo sends no 12-week range; when the API does, the chart draws and says it.
    draw({ ...FARGATE(), range12w: [0.8, 1.3], range12wWeeks: 12 })
    const svg = screen.getByRole('img', { name: /Cost a month as traffic changes/ })
    expect(within(svg as unknown as HTMLElement).getByText(CHART.today)).toBeTruthy()
    expect(screen.getByText(CHART.crossing(2.44, false, 'ECS on Fargate'))).toBeTruthy()
    expect(screen.getByText(/Over the last 12 weeks your traffic ran from 0\.8 times today's traffic to 1\.3 times today's traffic\./)).toBeTruthy()
    expect(screen.getByText(/At the six-month trend, traffic would be 1\.1 times today's traffic in six months\./)).toBeTruthy()
    // The two curves differ by line style as well as colour.
    const now = svg.querySelector('[data-curve="present"]')!
    const alt = svg.querySelector('[data-curve="alt"]')!
    expect(now.getAttribute('stroke-dasharray')).toBeNull()
    expect(alt.getAttribute('stroke-dasharray')).toBeTruthy()
  })

  it('no 12-week range and no trend: drawn without them, and not mentioned', () => {
    const { container } = draw({ ...FARGATE(), range12w: null, trend6m: null })
    expect(screen.getByRole('img', { name: /Cost a month as traffic changes/ })).toBeTruthy()
    expect(container.textContent).not.toMatch(/12 weeks|six-month trend/)
    expect(container.querySelector('[data-range12w]')).toBeNull()
    expect(container.querySelector('[data-trend]')).toBeNull()
    expect(screen.getByRole('list', { name: CHART.key }).textContent).not.toMatch(/12 weeks|trend/)
  })

  it('a door with 5 weeks of readings: the range says 5 weeks, not 12 (review S4)', () => {
    const { container } = draw({ ...FARGATE(), range12w: [0.7, 1.4], range12wWeeks: 5 })
    expect(screen.getByText("Over the last 5 weeks your traffic ran from 0.7 times today's traffic to 1.4 times today's traffic.")).toBeTruthy()
    expect(screen.getByRole('list', { name: CHART.key }).textContent).toContain('your traffic over the last 5 weeks')
    expect(container.textContent).not.toMatch(/12 weeks/)
  })

  it('a range without the weeks it covers is not shown', () => {
    // The API always sends both; a range that can't say what it covers says nothing.
    const { container } = draw({ ...FARGATE(), range12w: [0.8, 1.3], range12wWeeks: null })
    expect(container.querySelector('[data-range12w]')).toBeNull()
    expect(container.textContent).not.toMatch(/weeks/)
  })

  it('a range shown has no why line (review N9)', () => {
    const { container } = draw({ ...FARGATE(), range12w: [0.8, 1.3], range12wWeeks: 12, range12wWhy: null })
    const lines = [...container.querySelectorAll('figcaption p')].map((p) => p.textContent)
    expect(lines.filter((t) => !t)).toEqual([])
    expect(lines.filter((t) => /weeks/.test(t ?? ''))).toEqual([
      "Over the last 12 weeks your traffic ran from 0.8 times today's traffic to 1.3 times today's traffic.",
    ])
  })

  it("no 12-week range yet: says why, in the API's words", () => {
    const why = 'Not enough history yet to show your last 12 weeks: we need 4 weeks of readings in a row.'
    const { container } = draw({ ...FARGATE(), range12w: null, range12wWhy: why })
    expect(screen.getByText(why)).toBeTruthy()
    expect(container.querySelector('[data-range12w]')).toBeNull()
  })

  it('an option the report did not work out says so and draws nothing', () => {
    // The API sends no points for an option the report's time box left out.
    draw({ ...FARGATE(), points: [], crossings: [], vetoed: [] })
    expect(screen.getByText(DETAIL.notComputed)).toBeTruthy()
    expect(screen.queryByRole('img')).toBeNull()
    expect(screen.queryByRole('button', { name: CHART.tableShow })).toBeNull()
  })
})
