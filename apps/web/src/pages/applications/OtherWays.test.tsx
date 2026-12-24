import { cleanup, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { demoOptions } from '../../api/demoDeploy'
import { driftFor } from '../../api/demoDeployScreens'
import type { DriftView, OptionRow, OptionsView } from '../../api/deploy'
import { ApiError } from '../../api/types'
import type { ViewCurrency } from '../../lib/currency'
import { sortOptions, withheld } from './OtherWays'
import { DRIFT_REASON, costsFor, detailFor, open, workspace } from './testing'
import { DEPLOY, MOVE_STATUS } from './words'
import { OTHER, REPORT } from './screenWords'

// Plan Task 33: "Other ways to run it", one comparison table per workload. The data is the demo's
// (Shop: approved Fargate and a blocked Lambda; Orders: Fargate being checked and a Lambda Managed
// Instances row that costs more) until the Task 27 capture exists.

const NGN = { currency: 'NGN', rate: '1612.37', estimated: false, basis: 'official' as const }

async function mount(
  view: OptionsView | ApiError,
  { drift = { workloads: [] }, currency = 'USD', ngn = false }: { drift?: DriftView; currency?: ViewCurrency; ngn?: boolean } = {},
) {
  const ws = await workspace('member')
  const g = detailFor(ws.connectionId)
  vi.spyOn(ws.api, 'listApplications').mockResolvedValue([])
  vi.spyOn(ws.api, 'getApplication').mockResolvedValue(g)
  vi.spyOn(ws.api, 'getProfile').mockRejectedValue(new ApiError(404, 'Not available'))
  vi.spyOn(ws.api, 'getMoves').mockRejectedValue(new ApiError(404, 'Not available'))
  if (view instanceof ApiError) vi.spyOn(ws.api, 'getOptions').mockRejectedValue(view)
  else vi.spyOn(ws.api, 'getOptions').mockResolvedValue(view)
  vi.spyOn(ws.api, 'getDrift').mockResolvedValue(drift)
  vi.spyOn(ws.api, 'listMapCosts').mockResolvedValue(costsFor(ws.connectionId, ngn ? { fx: NGN } : {}))
  const me = await ws.api.me()
  vi.spyOn(ws.api, 'me').mockResolvedValue({ ...me, currency })
  const t = await ws.api.getTenant(ws.tenantId)
  vi.spyOn(ws.api, 'getTenant').mockResolvedValue({ ...t, deployAdvice: true })
  return { ...ws, ...open(ws.api, `/applications/${g.id}`), g }
}

// The first page of a file loads its lazy route modules: a slow machine can take a few seconds.
const panel = () => screen.findByRole('region', { name: OTHER.title }, { timeout: 10_000 })
const table = async () => within(await panel()).getByRole('table')
const bodyRows = (t: HTMLElement) => within(t).getAllByRole('row').slice(1)

function row(over: Partial<OptionRow>): OptionRow {
  return { ...demoOptions('shop').workloads[0]!.options[0]!, review: null, ...over }
}

beforeEach(() => localStorage.clear())
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('Other ways to run it', () => {
  it('CUR-AC7 lays out the range the API converted, never multiplying by a rate (review r2 item 2)', async () => {
    // The API converts each figure at today's rate and keeps p10 <= p50 <= p90 (deploy_views
    // show_range). These NGN strings match no USD x rate on purpose: the page must print them as sent.
    const shown = (p10: string, p50: string, p90: string) => ({
      currency: 'NGN', p10, p50, p90, estimated: false, rate: '1612.370000', rateDate: '2026-12-01', basis: 'official' as const, noRate: false,
    })
    const view = demoOptions('shop')
    view.workloads[0]!.options = [
      row({ optionId: 'a', title: 'Option A', saving: { p10: '10.0031', p50: '10.0034', p90: '10.0040', shown: shown('16128.00', '16129.00', '16130.00') } }),
      row({ optionId: 'b', title: 'Option B', saving: { p10: '4.9999', p50: '5.0001', p90: '5.0003', shown: shown('8061.00', '8062.00', '8062.00') } }),
    ]
    await mount(view, { currency: 'NGN', ngn: true })
    const t = await table()
    const savings = bodyRows(t).map((r) => within(r).getAllByRole('cell')[1]!.textContent!)
    expect(savings.join(' ')).toMatch(/likely ₦16,129\.00, between ₦16,128\.00 and ₦16,130\.00 a month/)
    expect(savings.join(' ')).toMatch(/likely ₦8,062\.00, between ₦8,061\.00 and ₦8,062\.00 a month/)
  })

  it('negative saving reads costs more', async () => {
    await mount(demoOptions('orders'))
    const t = await table()
    const m27 = bodyRows(t).find((r) => r.textContent!.includes('Lambda Managed Instances'))!
    expect(m27.textContent).toMatch(/costs \$30\.00 more a month/)
    expect(m27.textContent).not.toMatch(/likely -/)
  })

  it("never sorts last and reads doesn't pay back", async () => {
    const view = demoOptions('shop')
    const never = row({ optionId: 'never', title: 'Never pays back', status: 'listed', payback: { p10: null, p50: null, p90: null } })
    const slow = row({ optionId: 'slow', title: 'Slow payback', status: 'listed', payback: { p10: '10', p50: '20', p90: '30' } })
    const fast = row({ optionId: 'fast', title: 'Fast payback', status: 'listed', payback: { p10: '1', p50: '2', p90: '3' } })
    const best = row({ optionId: 'best', title: 'Recommended one', status: 'recommended', payback: { p10: '8', p50: '9', p90: '12' } })
    view.workloads[0]!.options = [never, slow, best, fast]
    await mount(view)
    const t = await table()
    expect(bodyRows(t).map((r) => within(r).getByRole('rowheader').textContent)).toEqual([
      expect.stringContaining('Recommended one'),
      expect.stringContaining('Fast payback'),
      expect.stringContaining('Slow payback'),
      expect.stringContaining('Never pays back'),
    ])
    expect(bodyRows(t).at(-1)!.textContent).toContain(DEPLOY.noPayback)
  })

  it('sorting: recommended first, then by payback, never last, the API order kept otherwise', () => {
    const pb = (p50: string | null) => ({ p10: p50, p50, p90: p50 })
    const rows = [
      row({ optionId: 'l-never', status: 'listed', payback: pb(null) }),
      row({ optionId: 'r-never', status: 'recommended', payback: pb(null) }),
      row({ optionId: 'l-none', status: 'blocked', payback: null, saving: null }),
      row({ optionId: 'l-5', status: 'listed', payback: pb('5') }),
      row({ optionId: 'r-9', status: 'recommended', payback: pb('9') }),
      row({ optionId: 'r-pending', status: 'recommended', review: 'pending', payback: null, saving: null }),
      row({ optionId: 'r-3', status: 'recommended', payback: pb('3') }),
    ]
    expect(sortOptions(rows).map((r) => r.optionId)).toEqual(['r-3', 'r-9', 'r-pending', 'r-never', 'l-5', 'l-none', 'l-never'])
  })

  it("a row Cloudboosta's review holds back shows one line instead of its figures", () => {
    // One place decides it, so a new review state (a rejected option) is a word and a branch.
    expect(withheld(row({ review: 'pending' }))).toBe(DEPLOY.beingChecked)
    // A rejected row: the API's own label when it sends one (PR #192), else ours.
    expect(withheld(row({ review: 'rejected', reason: "Not recommended after Cloudboosta's review (API)" }))).toBe("Not recommended after Cloudboosta's review (API)")
    expect(withheld(row({ review: 'rejected', reason: null }))).toBe(DEPLOY.notRecommended)
    // A pending row says only that it is being checked, whatever reason comes with it.
    expect(withheld(row({ review: 'pending', reason: 'Another way saves more.' }))).toBe(DEPLOY.beingChecked)
    // The API hides a gated row as "pending" or "rejected" (deploy_views.hidden): a row it sends
    // with review null or "approved" is not gated, and shows its figures.
    expect(withheld(row({ review: 'approved' }))).toBeNull()
    expect(withheld(row({ review: null }))).toBeNull()
  })

  it('options table has no total row', async () => {
    await mount(demoOptions('legacy'))
    const t = await table()
    expect(t.querySelector('tfoot')).toBeNull()
    expect(bodyRows(t)).toHaveLength(2)
    expect(t.textContent).not.toMatch(/total|together/i)
    expect((await panel()).textContent).not.toMatch(/All .* together/)
  })

  it('pending rows show no numbers; approved rows say reviewed', async () => {
    await mount(demoOptions('orders'))
    const t = await table()
    const pending = bodyRows(t).find((r) => r.textContent!.includes(DEPLOY.beingChecked))!
    expect(pending.textContent).not.toMatch(/[$₦€£]|\d/)
    // No way to the plan, chart or wording of a pending option.
    expect(within(pending).queryByRole('link')).toBeNull()
    cleanup()
    vi.restoreAllMocks()
    localStorage.clear()
    await mount(demoOptions('shop'))
    const shop = await table()
    const approved = bodyRows(shop).find((r) => r.textContent!.includes('ECS on Fargate'))!
    expect(approved.textContent).toContain(DEPLOY.reviewed)
    expect(within(approved).getByRole('link', { name: /ECS on Fargate/ }).getAttribute('href')).toMatch(/\/options\/w-shop-web\/ecs_fargate$/)
  })

  it('known options listed with reasons', async () => {
    await mount(demoOptions('shop'))
    const list = within(await panel()).getByRole('list', { name: OTHER.knownTitle })
    const items = within(list).getAllByRole('listitem')
    expect(items).toHaveLength(3)
    expect(items[0]!.textContent).toMatch(/AWS Elastic Beanstalk.*Not assessed: it adds a management layer/)
  })

  it('traffic changed badge with its date', async () => {
    await mount(demoOptions('shop'), { drift: driftFor('shop') })
    const t = await table()
    const fargate = bodyRows(t).find((r) => r.textContent!.includes('ECS on Fargate'))!
    expect(within(fargate).getByText(OTHER.trafficChangedOn('16 Dec 2026'))).toBeTruthy()
    expect(within(await panel()).getByText(OTHER.trafficChangedNote)).toBeTruthy()
    // "watching" is not shown.
    cleanup()
    vi.restoreAllMocks()
    localStorage.clear()
    await mount(demoOptions('orders'), { drift: driftFor('orders') })
    expect((await panel()).textContent).not.toContain(OTHER.trafficChanged)
  })

  it('the drift badge follows the plan item id; no margin, no number; never on a row being checked', async () => {
    // PR #193: a drift row's optionId is the plan item id (`option/variant`), and its margin is
    // null while the recommendation is being checked.
    const view = demoOptions('shop')
    const fargate = view.workloads[0]!.options.find((o) => o.optionId === 'ecs_fargate')!
    const arm = { ...fargate, variant: 'arm64', itemId: 'ecs_fargate/arm64' }
    const x86 = { ...fargate, variant: 'x86_64', itemId: 'ecs_fargate/x86_64' }
    view.workloads[0]!.options = [x86, arm, ...view.workloads[0]!.options.filter((o) => o !== fargate)]
    const shop = view.workloads[0]!.workloadId
    await mount(view, {
      drift: { workloads: [{ workloadId: shop, optionId: 'ecs_fargate/arm64', state: 'crossed', sinceDate: '2026-12-16', marginPct: null }] },
    })
    const rows = bodyRows(await table())
    const armRow = rows.find((r) => r.textContent!.includes('arm64'))!
    const x86Row = rows.find((r) => r.textContent!.includes('x86_64'))!
    expect(within(armRow).getByText(OTHER.trafficChangedOn('16 Dec 2026')).textContent).toBe(OTHER.trafficChangedOn('16 Dec 2026'))
    expect(x86Row.textContent).not.toContain(OTHER.trafficChanged)
    cleanup()
    vi.restoreAllMocks()
    localStorage.clear()
    const orders = demoOptions('orders')
    const pending = orders.workloads[0]!.options.find((o) => o.review === 'pending')!
    await mount(orders, {
      drift: {
        workloads: [{ workloadId: orders.workloads[0]!.workloadId, optionId: pending.itemId, state: 'crossed', sinceDate: '2026-12-16', marginPct: null }],
      },
    })
    const checked = bodyRows(await table()).find((r) => r.textContent!.includes(DEPLOY.beingChecked))!
    expect(checked.textContent).not.toContain(OTHER.trafficChanged)
    // Nor does the panel's note count it: the gate holds on the client too.
    expect((await panel()).textContent).not.toContain(OTHER.trafficChangedNote)
  })

  it('a rejected row with numbers in its payload shows none: the label, no link, not a recommendation', async () => {
    const view = demoOptions('shop')
    const fargate = view.workloads[0]!.options.find((o) => o.optionId === 'ecs_fargate')!
    view.workloads[0]!.options = view.workloads[0]!.options.map((o) => (o === fargate ? { ...o, review: 'rejected' as const, reason: "Not recommended after Cloudboosta's review" } : o))
    await mount(view)
    const rejected = bodyRows(await table()).find((r) => r.textContent!.includes('ECS on Fargate'))!
    expect(within(rejected).getByText(DEPLOY.notRecommended)).toBeTruthy()
    expect(rejected.textContent).not.toMatch(/[$₦%]|\d/)
    expect(within(rejected).queryByRole('link')).toBeNull()
    expect(rejected.textContent).not.toContain(MOVE_STATUS.recommended)
    // Sorted as what it is now: not a recommendation.
    const pb = (p50: string) => ({ p10: p50, p50, p90: p50 })
    const sorted = sortOptions([row({ optionId: 'rejected', status: 'recommended', review: 'rejected' }), row({ optionId: 'listed', status: 'listed', payback: pb('5') })])
    expect(sorted.map((r) => r.optionId)).toEqual(['listed', 'rejected'])
  })

  it("the drift check's states read as the API's words; only a row under review says Cloudboosta is checking", async () => {
    const view = demoOptions('shop')
    const base = view.workloads[0]!.options.find((o) => o.optionId === 'ecs_fargate')!
    const as = (title: string, over: Partial<OptionRow>): OptionRow => ({ ...base, itemId: title, optionId: title.toLowerCase().replace(/ /g, '_'), title, review: null, ...over })
    view.workloads[0]!.options = [
      as('Still recommended', { status: 'recommended', reason: DRIFT_REASON.trafficRechecking }),
      as('Keeps current', { status: 'listed', reason: DRIFT_REASON.keepsCurrent }),
      as('Not steady', { status: 'listed', reason: DRIFT_REASON.savingNotSteady }),
      as('Withdrawn', { status: 'listed', reason: DRIFT_REASON.trafficChanged }),
      as('Under review', { status: 'recommended', review: 'pending', reason: DRIFT_REASON.trafficRechecking }),
    ]
    await mount(view)
    const rows = bodyRows(await table())
    const byTitle = (title: string) => rows.find((r) => within(r).getByRole('rowheader').textContent!.startsWith(title))!
    const expectRow = (title: string, status: string, reason: string) => {
      const r = byTitle(title)
      expect(within(r).getByText(status)).toBeTruthy()
      expect(within(r).getByText(reason)).toBeTruthy()
      expect(r.textContent).toContain('$')
    }
    expectRow('Still recommended', MOVE_STATUS.recommended, DRIFT_REASON.trafficRechecking)
    expectRow('Keeps current', MOVE_STATUS.listed, DRIFT_REASON.keepsCurrent)
    expectRow('Not steady', MOVE_STATUS.listed, DRIFT_REASON.savingNotSteady)
    expectRow('Withdrawn', MOVE_STATUS.listed, DRIFT_REASON.trafficChanged)
    // The held recommendation stays first.
    expect(within(rows[0]!).getByRole('rowheader').textContent).toContain('Still recommended')
    // "Being checked by Cloudboosta" only on the row under review, which shows nothing else.
    const review = byTitle('Under review')
    expect(within(review).getByText(DEPLOY.beingChecked)).toBeTruthy()
    expect(review.textContent).not.toContain(DRIFT_REASON.trafficRechecking)
    const t = await table()
    expect(t.textContent!.split(DEPLOY.beingChecked)).toHaveLength(2)
    expect(t.textContent).not.toMatch(/Cloudboosta is (still )?checking/i)
  })

  it('the gate message when the gate failed', async () => {
    const view = demoOptions('shop')
    view.gate = { status: 'failed', epsPct: '9.4', message: 'Our model of this application is 9.4% from your bill.' }
    await mount(view)
    expect(within(await panel()).getByText('Our model of this application is 9.4% from your bill.')).toBeTruthy()
  })

  it('links to the full report', async () => {
    const { g } = await mount(demoOptions('shop'))
    expect(within(await panel()).getByRole('link', { name: OTHER.reportLink }).getAttribute('href')).toBe(`/applications/${g.id}/report`)
  })

  it('before the first report: "Report not found" reads not available yet; advice off shows nothing', async () => {
    await mount(new ApiError(404, 'Report not found'))
    const p = await panel()
    expect(within(p).getByText(REPORT.notYet)).toBeTruthy()
    expect(within(p).queryByRole('table')).toBeNull()
    cleanup()
    vi.restoreAllMocks()
    localStorage.clear()
    await mount(new ApiError(404, 'Not available for this workspace.'))
    await screen.findByRole('heading', { level: 1 })
    expect(screen.queryByRole('region', { name: OTHER.title })).toBeNull()
  })
})
