// The table view is the diagram's long description (WCAG 1.1.1, W3C WAI "Complex images"):
// every resource with where it is, its cost and how it's counted, and every link with how we know.
import { cleanup, render, screen, within } from '@testing-library/react'

import capture from '../api/__fixtures__/costmap-diagram.json'
import neutralCapture from '../api/__fixtures__/costmap-diagram-neutral.json'
import type { Diagram } from '../api/costmap'
import { diagramAmounts } from './amounts'
import { DiagramTable } from './DiagramTable'
import { tableOrder } from './model'
import { showFor, usd } from './testing'

const three = capture as Diagram
const neutral = neutralCapture as Diagram

function table(d: Diagram = three) {
  return render(<DiagramTable diagram={d} amounts={diagramAmounts(d, showFor('USD'))} show={showFor('USD')} />)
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
    // The footer: the total (the not-drawn part shows no money here, so it is left out).
    const foot = within(resources).getAllByRole('row').filter((r) => r.closest('tfoot'))
    expect(foot.map((r) => r.textContent)).toEqual([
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
    expect(regions.map((r) => r.getAttribute('aria-label'))).toEqual([
      'Resources in shop-prod',
      'Totals by place in shop-prod',
      'Links in shop-prod',
    ])
    for (const r of regions) {
      expect(r.getAttribute('tabindex')).toBe('0')
      expect(r.className).toContain('overflow-x-auto')
    }
  })

  it('totals by place: every box total the drawing shows, with its type, in tree order', () => {
    table()
    const places = screen.getByRole('table', { name: 'Totals by place in shop-prod' })
    const rows = within(places).getAllByRole('row').slice(1).map((r) => [...r.children].map((c) => c.textContent))
    const a = diagramAmounts(three, showFor('USD'))!
    expect(rows.map((r) => r[0])).toEqual([
      'AWS Cloud',
      'us-east-1',
      'us-east-1 › Region services',
      'us-east-1 › shop-prod-vpc',
      'us-east-1 › shop-prod-vpc › us-east-1a',
      'us-east-1 › shop-prod-vpc › us-east-1a › Private subnet · shop-private-a',
      'us-east-1 › shop-prod-vpc › us-east-1a › Private subnet · shop-private-a › Auto Scaling group · shop-web-asg',
      'us-east-1 › shop-prod-vpc › us-east-1a › Public subnet · shop-public-a',
    ])
    expect(rows).toHaveLength(a.box.size)
    expect(rows.find((r) => r[0] === 'us-east-1 › shop-prod-vpc › us-east-1a')).toEqual([
      'us-east-1 › shop-prod-vpc › us-east-1a',
      'Availability Zone',
      '$106.14',
    ])
    expect(rows.find((r) => r[0] === 'us-east-1 › shop-prod-vpc')![1]).toBe('VPC')
    expect(rows.find((r) => r[0]!.endsWith('Private subnet · shop-private-a'))![1]).toBe('Private subnet')
    // Each row is a box total exactly as drawn (amounts.box), one row per box with a total.
    expect(rows.map((r) => r[2]).sort()).toEqual([...a.box.values()].sort())
  })

  it('no totals-by-place table before costing', () => {
    const d: Diagram = {
      ...three,
      costState: 'pending',
      totalUsd: null,
      notDrawnUsd: null,
      roundingUsd: null,
      nodes: three.nodes.map((n) => ({ ...n, allocatedUsd: null, nodeCostUsd: null })),
    }
    table(d)
    expect(screen.queryByRole('table', { name: 'Totals by place in shop-prod' })).toBeNull()
  })

  it('says "Total" without a number of days when there is no period', () => {
    table({ ...three, period: null })
    const foot = screen.getAllByRole('row').filter((r) => r.closest('tfoot'))
    expect(foot.map((r) => r.textContent)).toEqual(['Total$121.22'])
  })

  it('links tell same-name ends apart', () => {
    const [a, b] = [three.nodes.find((n) => n.label === 'shop-web-1')!, three.nodes.find((n) => n.label === 'shop-db')!]
    const d: Diagram = { ...three, nodes: three.nodes.map((n) => (n === b ? { ...n, label: 'shop-web-1' } : n)) }
    table(d)
    const links = screen.getByRole('table', { name: 'Links in shop-prod' })
    const texts = within(links).getAllByRole('row').slice(1).map((r) => [...r.children].map((c) => c.textContent))
    expect(texts).toContainEqual([`shop-web-1 (${a.shortId})`, `shop-web-1 (${b.shortId})`, 'Uses', 'Inferred (medium confidence)'])
    // A unique name stays as it is.
    expect(texts).toContainEqual(['Internet', 'shop-alb', 'Routes to', 'Worked out from your configuration'])
  })

  it('neutral mode: the Where column and places name the box type, not only its outline', () => {
    render(<DiagramTable diagram={neutral} amounts={diagramAmounts(neutral, showFor('USD'))} show={showFor('USD')} />)
    const resources = screen.getByRole('table', { name: `Resources in ${neutral.name}` })
    const web = within(resources).getAllByRole('row').find((r) => r.textContent?.startsWith('shop-web-1'))!
    expect(within(web).getAllByRole('cell')[1]!.textContent).toBe(
      'Region · us-east-1 › VPC · shop-prod-vpc › Availability Zone · us-east-1a › Private subnet · shop-private-a › Auto Scaling group · shop-web-asg',
    )
    const places = screen.getByRole('table', { name: `Totals by place in ${neutral.name}` })
    expect(within(places).getByText('Region · us-east-1 › VPC · shop-prod-vpc')).toBeTruthy()
  })

  it('shows a rounding line only when it shows money', () => {
    // The server shares the rounding part out with the total; the table only lays it out.
    const d: Diagram = {
      ...three,
      totalUsd: '121.230000',
      roundingUsd: '0.010000',
      totalShown: usd('121.23'),
      roundingShown: usd('0.01'),
    }
    table(d)
    const foot = screen.getAllByRole('row').filter((r) => r.closest('tfoot'))
    expect(foot.map((r) => r.textContent)).toEqual([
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
