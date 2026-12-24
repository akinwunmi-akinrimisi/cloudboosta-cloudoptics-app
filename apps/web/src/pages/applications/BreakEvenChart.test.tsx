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
const NGN = { currency: 'NGN', rate: 1612.37 }

afterEach(cleanup)

const draw = (data: BreakEvenView, mode: 'usd' | 'local' | 'both' = 'usd', fx: typeof NGN | null = null) =>
  render(<BreakEvenChart data={data} option="ECS on Fargate" mode={mode} fx={fx} />)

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

  it('ranges stay ordered after rounding in NGN, in the table', () => {
    const data = FARGATE()
    // Two amounts under one naira apart before rounding.
    data.points[0] = { k: data.points[0]!.k, present: { p10: '10.0031', p50: '10.0034', p90: '10.0040' }, alt: { p10: '4.9999', p50: '5.0001', p90: '5.0003' } }
    draw(data, 'local', NGN)
    // In the page (hidden until asked for), so it prints.
    const table = screen.getByRole('table', { name: /Cost a month at each traffic level/, hidden: true })
    expect(within(table).getAllByRole('row', { hidden: true })).toHaveLength(42)
    for (const row of within(table).getAllByRole('row', { hidden: true }).slice(1)) {
      const cells = within(row).getAllByRole('cell', { hidden: true }).slice(0, 6).map((c) => Number(c.textContent!.replace(/[^0-9.-]/g, '')))
      expect(cells[0]!).toBeLessThanOrEqual(cells[1]!)
      expect(cells[1]!).toBeLessThanOrEqual(cells[2]!)
      expect(cells[3]!).toBeLessThanOrEqual(cells[4]!)
      expect(cells[4]!).toBeLessThanOrEqual(cells[5]!)
    }
  })

  it('today, the 12-week range, the trend and the crossing are in words', () => {
    // The API sends no 12-week range yet (PR #192); when it does, the chart draws and says it.
    draw({ ...FARGATE(), range12w: [0.8, 1.3] })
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

  it('an option the report did not work out says so and draws nothing', () => {
    // The API sends no points for an option the report's time box left out.
    draw({ ...FARGATE(), points: [], crossings: [], vetoed: [] })
    expect(screen.getByText(DETAIL.notComputed)).toBeTruthy()
    expect(screen.queryByRole('img')).toBeNull()
    expect(screen.queryByRole('button', { name: CHART.tableShow })).toBeNull()
  })
})
