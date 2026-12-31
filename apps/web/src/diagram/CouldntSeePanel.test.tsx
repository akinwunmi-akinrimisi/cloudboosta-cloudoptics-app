// "What we couldn't see" (ADR-023 §11, AC7): one panel for the review screen and every diagram.
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router'
import { cleanup, render, screen, within } from '@testing-library/react'

import capture from '../api/__fixtures__/costmap-diagram.json'
import type { CouldntSee, Diagram } from '../api/costmap'
import { showFor } from './testing'
import { CouldntSeePanel } from './CouldntSeePanel'

const three = capture as Diagram

async function panel(lines: CouldntSee[], label = 'shop-prod') {
  const root = createRootRoute({
    component: () => (
      <CouldntSeePanel lines={lines} label={label} show={showFor('NGN')} />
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
    const naira = { currency: 'NGN', kind: 'days' as const, rate: '1600.000000', rateDate: '2026-12-15', basis: 'official' as const }
    const lines: CouldntSee[] = [
      ...three.couldntSee.map((l) =>
        l.costShown ? { ...l, costShown: { ...l.costShown, ...naira, amount: '18560.00', estimated: true } } : l,
      ),
      { key: 'containers', item: 'Container costs', detail: 'Split cost data is off.', costUsd: null, link: 'split_data' },
      { key: 'denied', item: 'Some resources', detail: 'Access was denied.', costUsd: null, link: 'map_role' },
      { key: 'nat_estimate', item: 'NAT gateway traffic split is an estimate', detail: 'nat-b', costUsd: null, link: null },
    ]
    const list = await panel(lines)
    expect(screen.getByRole('heading', { name: "What we couldn't see" })).toBeTruthy()
    const items = within(list!).getAllByRole('listitem')
    expect(items).toHaveLength(lines.length)
    const dt = items.find((i) => i.textContent?.startsWith('Data transfer not tied to a resource'))!
    // CUR-AC3: the reader's own currency only; ≈ marks an estimated rate.
    expect(dt.textContent).toContain('≈₦18,560.00')
    // A space, not only a margin, between the item and its amount: screen readers read the two as
    // one word otherwise ("resource≈₦18,560.00").
    expect(dt.textContent).toContain('Data transfer not tied to a resource ≈₦18,560.00')
    expect(dt.textContent).not.toContain('$')
    expect(dt.textContent).toContain('Across this account, shown as a total, not shared out.')
    const split = within(items.find((i) => i.textContent?.startsWith('Container costs'))!).getByRole('link')
    expect(split.textContent).toBe('Split cost data')
    expect(split.getAttribute('href')).toBe('/applications/split-data')
    const role = within(items.find((i) => i.textContent?.startsWith('Some resources'))!).getByRole('link')
    expect(role.getAttribute('href')).toBe('/applications')
  })

  it('deployment advice lines link to where the customer lets us see more (ADR-024 section 11)', async () => {
    const lines: CouldntSee[] = [
      { key: 'scaling_settings', item: 'Scaling settings', detail: 'Update Cloudoptics access to 2.3.0 with the map on', costUsd: null, link: 'map_role' },
      { key: 'profiles_paused', item: 'How your apps ran this month (paused)', detail: 'An admin can raise the monthly CloudWatch read limit', costUsd: null, link: 'cw_limit' },
      { key: 'compute_optimizer', item: 'A second opinion from AWS Compute Optimizer', detail: 'Turn on Compute Optimizer in your AWS account', costUsd: null, link: 'compute_optimizer' },
      { key: 'denied', item: 'Some resources', detail: 'Access was denied.', costUsd: null, link: 'map_role' },
    ]
    const list = await panel(lines)
    const items = within(list!).getAllByRole('listitem')
    const linkOf = (start: string) => within(items.find((i) => i.textContent?.startsWith(start))!).getByRole('link')
    // An S5b scaling line needs the access update, not the map role set-up.
    const update = linkOf('Scaling settings')
    expect(update.textContent).toBe('Update Cloudoptics access to 2.3.0')
    expect(update.getAttribute('href')).toBe('/settings/connections')
    expect(linkOf('Some resources').getAttribute('href')).toBe('/applications')
    const limit = linkOf('How your apps ran this month')
    expect(limit.textContent).toBe('Raise the monthly read limit')
    expect(limit.getAttribute('href')).toBe('/settings/connections')
    const co = linkOf('A second opinion')
    expect(co.getAttribute('href')).toBe('https://docs.aws.amazon.com/compute-optimizer/latest/ug/getting-started.html')
    expect(co.getAttribute('target')).toBe('_blank')
    expect(co.getAttribute('rel')).toBe('noopener noreferrer')
    expect(co.textContent).toBe('How to turn on Compute Optimizer (opens in a new tab)')
    // A visible new-tab icon, hidden from screen readers (the sr-only text says it).
    const icon = co.querySelector('svg')
    expect(icon).not.toBeNull()
    expect(icon!.getAttribute('aria-hidden')).toBe('true')
    expect(co.querySelector('.sr-only')?.textContent).toBe('(opens in a new tab)')
  })

  it('says so when there is nothing to report', async () => {
    await panel([])
    expect(screen.getByText('Nothing to report.')).toBeTruthy()
  })
})
