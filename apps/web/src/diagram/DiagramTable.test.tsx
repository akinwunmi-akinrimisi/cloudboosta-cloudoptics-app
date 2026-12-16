// The table view is the diagram's long description (WCAG 1.1.1, W3C WAI "Complex images"):
// every resource with where it is, its cost and how it's counted, and every link with how we know.
import { cleanup, render, screen, within } from '@testing-library/react'

import capture from '../api/__fixtures__/costmap-diagram.json'
import type { Diagram } from '../api/costmap'
import { diagramAmounts } from './amounts'
import { DiagramTable } from './DiagramTable'
import { tableOrder } from './model'

const three = capture as Diagram

function table(d: Diagram = three) {
  return render(<DiagramTable diagram={d} amounts={diagramAmounts(d, null, 'usd')} fx={null} view="usd" />)
}

afterEach(cleanup)

describe('DiagramTable', () => {
  it('table lists every node and link with how we know', () => {
    table()
    const resources = screen.getByRole('table', { name: 'Resources in shop-prod' })
    const rows = within(resources).getAllByRole('row').slice(1)
    const body = rows.filter((r) => r.closest('tbody'))
    expect(body.map((r) => within(r).getAllByRole('rowheader')[0]!.textContent)).toEqual(
      tableOrder(three).map((n) => n.label),
    )
    const nat = body.find((r) => r.textContent?.startsWith('shop-nat-a'))!
    const cells = within(nat).getAllByRole('cell').map((c) => c.textContent)
    expect(cells).toEqual([
      'NAT gateway',
      'us-east-1 › shop-prod-vpc › us-east-1a › Public subnet · shop-public-a',
      '$45.82',
      'Only this application.',
      '',
    ])
    const db = body.find((r) => r.textContent?.startsWith('shop-db'))!
    expect(within(db).getAllByRole('cell').map((c) => c.textContent)).toEqual([
      'Database',
      'us-east-1 › shop-prod-vpc › us-east-1a',
      'shared: $23.20 of $46.40',
      'Split evenly between 2 applications.',
      'Shared with other applications. Standby in us-east-1b.',
    ])
    const alb = body.find((r) => r.textContent?.startsWith('shop-alb'))!
    expect(within(alb).getAllByRole('cell')[4]!.textContent).toBe(
      'Shared with other applications. Spans 2 Availability Zones.',
    )
    // The footer: what is not drawn, and the total, adding up.
    const foot = within(resources).getAllByRole('row').filter((r) => r.closest('tfoot'))
    expect(foot.map((r) => r.textContent)).toEqual([
      'Other resources in this application (not drawn)$0.00',
      'Total for the last 29 complete days$121.22',
    ])

    const links = screen.getByRole('table', { name: 'Links in shop-prod' })
    const linkRows = within(links).getAllByRole('row').slice(1)
    expect(linkRows).toHaveLength(three.edges.length)
    const texts = linkRows.map((r) => [...r.children].map((c) => c.textContent))
    expect(texts).toContainEqual(['Internet', 'shop-alb', 'Routes to', 'Worked out from your configuration'])
    expect(texts).toContainEqual(['shop-web-1', 'shop-db', 'Uses', 'Inferred (medium confidence)'])
    expect(texts).toContainEqual([
      'Private subnet · shop-private-a',
      'shop-nat-a',
      'Routes to (through a route table)',
      'Read from your configuration',
    ])
    expect(texts).toContainEqual(['shop-alb', 'shop-web-1', 'Sends traffic to (through a target group)', 'Read from your configuration'])
  })

  it('table and diagram regions have unique labels', () => {
    table()
    const regions = screen.getAllByRole('region')
    expect(regions.map((r) => r.getAttribute('aria-label'))).toEqual(['Resources in shop-prod', 'Links in shop-prod'])
    for (const r of regions) {
      expect(r.getAttribute('tabindex')).toBe('0')
      expect(r.className).toContain('overflow-x-auto')
    }
  })

  it('shows a rounding line only when it shows money', () => {
    const d: Diagram = { ...three, totalUsd: '121.230000', roundingUsd: '0.010000' }
    table(d)
    const foot = screen.getAllByRole('row').filter((r) => r.closest('tfoot'))
    expect(foot.map((r) => r.textContent)).toEqual([
      'Other resources in this application (not drawn)$0.00',
      'Rounding$0.01',
      'Total for the last 29 complete days$121.23',
    ])
  })

  it('pending has no costs and says so', () => {
    const d: Diagram = {
      ...three,
      costState: 'pending',
      totalUsd: null,
      notDrawnUsd: null,
      roundingUsd: null,
      nodes: three.nodes.map((n) => ({ ...n, allocatedUsd: null, nodeCostUsd: null })),
    }
    table(d)
    expect(screen.queryByText(/\$/)).toBeNull()
    expect(screen.getAllByText('Updating costs…').length).toBeGreaterThan(0)
  })
})
