// "What we couldn't see" (ADR-023 §11, AC7): one panel for the review screen and every diagram.
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router'
import { cleanup, render, screen, within } from '@testing-library/react'

import capture from '../api/__fixtures__/costmap-diagram.json'
import type { CouldntSee, Diagram } from '../api/costmap'
import { formatCostMoney } from '../api/costmap'
import { CouldntSeePanel } from './CouldntSeePanel'

const three = capture as Diagram

async function panel(lines: CouldntSee[], label = 'shop-prod') {
  const root = createRootRoute({
    component: () => (
      <CouldntSeePanel lines={lines} label={label} money={(usd) => formatCostMoney(usd, { currency: 'NGN', rate: 1600 }, 'both')} />
    ),
  })
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/'] }) })
  render(
    <QueryClientProvider client={new QueryClient()}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  )
  await screen.findByRole('heading', { name: "What we couldn't see" })
  return screen.queryByRole('list', { name: `What we couldn't see for ${label}` })
}

afterEach(cleanup)

describe('CouldntSeePanel', () => {
  it('couldnt see panel renders lines links and amounts', async () => {
    const lines: CouldntSee[] = [
      ...three.couldntSee,
      { key: 'containers', item: 'Container costs', detail: 'Split cost data is off.', costUsd: null, link: 'split_data' },
      { key: 'denied', item: 'Some resources', detail: 'Access was denied.', costUsd: null, link: 'map_role' },
      { key: 'nat_estimate', item: 'NAT gateway traffic split is an estimate', detail: 'nat-b', costUsd: null, link: null },
    ]
    const list = await panel(lines)
    expect(screen.getByRole('heading', { name: "What we couldn't see" })).toBeTruthy()
    const items = within(list!).getAllByRole('listitem')
    expect(items).toHaveLength(lines.length)
    const dt = items.find((i) => i.textContent?.startsWith('Data transfer not tied to a resource'))!
    expect(dt.textContent).toContain('$11.60 · ₦18,560.00')
    expect(dt.textContent).toContain('Across this account, shown as a total, not shared out.')
    const split = within(items.find((i) => i.textContent?.startsWith('Container costs'))!).getByRole('link')
    expect(split.textContent).toBe('Split cost data')
    expect(split.getAttribute('href')).toBe('/applications/split-data')
    const role = within(items.find((i) => i.textContent?.startsWith('Some resources'))!).getByRole('link')
    expect(role.getAttribute('href')).toBe('/applications')
  })

  it('says so when there is nothing to report', async () => {
    await panel([])
    expect(screen.getByText('Nothing to report.')).toBeTruthy()
  })
})
