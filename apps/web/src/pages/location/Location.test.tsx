import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import planner from '../../api/__fixtures__/location.planner.json'
import { DemoApi } from '../../api/demo'
import type { RegionPlanner } from '../../api/types'
import { ApiProvider } from '../../app/context'
import { createAppRouter } from '../../app/router'
import { formatAmount, type Shown } from '../../lib/money'
import { FLAG_STYLE, linesCost, NOT_REVIEWED } from './Location'

// PRD v2 LOC and stage 6a (ADR-035): the data-location page, off unless the deployment turns it on.

function mount(path: string, change: (api: DemoApi) => void = () => {}) {
  const api = new DemoApi(0)
  api.openSample()
  change(api)
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = createAppRouter({ api, queryClient }, createMemoryHistory({ initialEntries: [path] }))
  render(
    <ApiProvider api={api}>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </ApiProvider>,
  )
  return { api, router }
}

function switchedOff(api: DemoApi) {
  const real = api.getTenant.bind(api)
  vi.spyOn(api, 'getTenant').mockImplementation(async (id) => ({ ...(await real(id)), dataLocation: false }))
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('Data location (LOC)', () => {
  it('LOC-AC1: while off there is no link, /location goes to the Overview and nothing is asked', async () => {
    let maps = 0
    const { router } = mount('/location', (api) => {
      switchedOff(api)
      vi.spyOn(api, 'getDataMap').mockImplementation(async () => {
        maps += 1
        throw new Error('not asked while off')
      })
    })
    await waitFor(() => expect(router.state.location.pathname).toBe('/overview'))
    const nav = screen.getAllByRole('navigation', { name: 'Main' })[0]!
    expect(within(nav).queryByRole('link', { name: 'Data location' })).toBeNull()
    expect(within(nav).getByRole('link', { name: 'Budgets' })).toBeTruthy()
    expect(maps).toBe(0)
  })

  it('LOC-AC2: storage and databases by location and country, in neutral words', async () => {
    mount('/location')
    const table = await screen.findByRole('table', { name: 'Storage and databases by location' })
    const nav = screen.getAllByRole('navigation', { name: 'Main' })[0]!
    expect(within(nav).getByRole('link', { name: 'Data location' })).toBeTruthy()
    // Review #227 round 2 N6: its own icon, not Applications' too.
    const icon = (name: string) => within(nav).getByRole('link', { name }).querySelector('svg')?.getAttribute('class') ?? ''
    expect(icon('Data location')).toContain('lucide-map-pin')
    expect(icon('Applications')).not.toBe(icon('Data location'))
    const heads = within(table).getAllByRole('columnheader').map((h) => h.textContent)
    expect(heads).toEqual(['Service', 'Location', 'Where'])
    const flagsOf = (t: HTMLElement) =>
      (within(t).getAllByRole('row').slice(1) as HTMLTableRowElement[]).map((r) => [
        within(r).getByRole('rowheader').textContent?.split(' (')[0],
        r.cells[1]?.textContent,
        r.cells[2]?.textContent,
      ])
    expect(flagsOf(table)).toEqual([
      ['Amazon RDS', 'Europe (Ireland), Ireland', 'Outside Nigeria and Kenya'],
      ['Amazon S3', 'Africa (Cape Town), South Africa', 'Outside Nigeria and Kenya'],
      ['Amazon S3', 'No Region on the bill, or one AWS does not list', "Couldn't tell"],
      ['Amazon EBS', 'Nigeria (Lagos), Nigeria', 'In Nigeria'],
    ])
    // Review #227 item 6: one neutral style, never green for "in Nigeria" (read as compliant).
    const badges = within(table).getAllByText(/^(In |Outside |Couldn't tell)/, { selector: 'span' })
    expect(badges.length).toBe(4)
    for (const b of badges) expect(b.className).toContain(FLAG_STYLE)
    expect(document.querySelector('.bg-good-soft, .bg-warning-soft')).toBeNull()
    // Traceable to the bill: account, rows, days and usage types.
    const rows = within(table).getAllByRole('row').slice(1)
    expect(rows[3]!.textContent).toMatch(/Account \d{12}: 30 bill rows, .* LOS1-EBS:VolumeUsage\.gp2/)
    // Review #227 item 7: logs, streams and recovery copies are their own group.
    const logs = screen.getByRole('table', { name: 'Logs, streams and recovery by location' })
    expect(flagsOf(logs)).toEqual([['Amazon CloudWatch Logs', 'Africa (Cape Town), South Africa', 'Outside Nigeria and Kenya']])
    expect(screen.getByRole('heading', { name: 'Logs, streams and recovery' })).toBeTruthy()
  })

  it('LOC-AC3: labelled information, not legal advice; links only the rule texts read', async () => {
    mount('/location')
    await screen.findByRole('heading', { name: 'Region planner' })
    // Review #227 item 9: the notice on both cards.
    const notices = await screen.findAllByText(/^Information only, not legal advice\. .* Ask a lawyer\.$/)
    expect(notices.length).toBe(2)
    const link = screen.getByRole('link', { name: /Circular PSS\/DIR\/PUB\/CIR\/001\/004/ })
    expect(link.getAttribute('href')).toMatch(/^https:\/\/www\.cbn\.gov\.ng\//)
    expect(screen.getByText(/Read 25 Dec 2026: Paragraph 2/)).toBeTruthy()
    const gaid = screen.getByText(/General Application and Implementation Directive/)
    expect(gaid.closest('a')).toBeNull()
    expect(gaid.closest('li')?.textContent).toContain(NOT_REVIEWED)
  })

  it("6a-2: the planner lays out the API's figures as sent; couldn't price is never 0", async () => {
    mount('/location', (api) => {
      vi.spyOn(api, 'getRegionPlanner').mockResolvedValue({
        ...(planner as RegionPlanner),
        prices: { status: 'asked', text: "The API's own sentence about prices." },
      })
    })
    const cape = await screen.findByRole('region', { name: 'Africa (Cape Town)' })
    const [cpt, , eu] = planner.locations
    const ngn = (amount: string) => formatAmount(amount, 'NGN')
    // The API's own decimal strings (rounded once there), only laid out here.
    expect(within(cape).getByText('There').nextSibling?.textContent).toBe(ngn(cpt!.estimated!.amount))
    expect(within(cape).getByText('Difference').nextSibling?.textContent).toBe(ngn(cpt!.difference!.amount))
    expect(cpt!.difference!.amount).toMatch(/^-/)
    const europe = screen.getByRole('region', { name: 'Europe (Ireland)' })
    expect(within(europe).getByText("Couldn't price").nextSibling?.textContent).toBe(`2 lines, ${ngn(eu!.couldntPrice.amount!.amount)} now`)
    // Review #227 item 4: Lagos says which of its lines it priced in Cape Town.
    const lagos = screen.getByRole('region', { name: 'Nigeria (Lagos)' })
    expect(within(lagos).getByText(/^Priced:/).textContent).toBe('Priced: 3 lines, of which 1 line runs in Africa (Cape Town), South Africa.')
    // Review #227 round 2 N3: the API's sentence for what the queue did, as sent.
    expect(screen.getByText("The API's own sentence about prices.")).toBeTruthy()
    // N7: the zone's parent Region by name; S3: each "why" with its dated sources, linked.
    expect(within(lagos).getByText(/^Local Zone of Africa \(Cape Town\) \(af-south-1-los-1\), Nigeria\./)).toBeTruthy()
    expect(within(lagos).getByText(/The only AWS Region or Local Zone in Nigeria/)).toBeTruthy()
    const source = within(cape).getByRole('link', { name: 'AWS Regions' })
    expect(source.getAttribute('href')).toBe('https://docs.aws.amazon.com/global-infrastructure/latest/regions/aws-regions.html')
    expect(source.parentElement?.textContent).toContain('(read 25 Dec 2026)')
    const services = screen.getByRole('table', { name: 'Which services each location offers' })
    expect(within(services).getAllByRole('columnheader').map((h) => h.textContent)).toEqual([
      'Service',
      'Africa (Cape Town)',
      'Nigeria (Lagos)',
      'Europe (Ireland)',
    ])
    const lines = screen.getByRole('table', { name: 'Each usage line at each location', hidden: true })
    expect(within(lines).getAllByText(/Couldn't price: Price not fetched yet/, { selector: 'span' }).length).toBe(2)
    // N7: quantities with their Price List unit.
    expect(within(lines).getByText('LOS1-BoxUsage:t3.medium in af-south-1-los-1, 720 Hrs')).toBeTruthy()
    expect(within(lines).queryByText(/^₦0\.00$/)).toBeNull()
  })

  it('6a-2: nothing missing, no sentence about prices', async () => {
    mount('/location', (api) => {
      vi.spyOn(api, 'getRegionPlanner').mockResolvedValue({ ...(planner as RegionPlanner), prices: { status: 'none', text: null } })
    })
    await screen.findByRole('region', { name: 'Africa (Cape Town)' })
    expect(screen.queryByText(/prices weren't fetched/i)).toBeNull()
  })

  it('6a-2: a sum missing a list cost is no figure, and says why', () => {
    const show = (x: Shown | null) => (x ? x.amount : '—')
    expect(linesCost({ amount: null, lines: 2, unlistedLines: 1 }, show)).toBe('2 lines, no total: 1 has no list cost on your bill')
    expect(linesCost({ amount: null, lines: 3, unlistedLines: 3 }, show)).toBe('3 lines, no total: 3 have no list cost on your bill')
    expect(linesCost({ amount: null, lines: 0, unlistedLines: 0 }, show)).toBe('0 lines')
  })
})
