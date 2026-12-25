import { cleanup, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { demoOptionDetail } from '../../api/demoDeploy'
import { breakEvenFor, withDetailParts } from '../../api/demoDeployScreens'
import { demoShowRanges } from '../../api/demoMoney'
import type { BreakEvenView, BuildRequest, OptionDetail as OptionDetailView } from '../../api/deploy'
import { API_ERROR, httpError } from '../../api/deployShapes'
import { ApiError, type Role } from '../../api/types'
import { DRIFT_REASON, detailFor, expectThemeColours, open, workspace } from './testing'
import { DEPLOY, MOVE_STATUS, TUNE, deployProblem } from './words'
import { CHART, DETAIL, REPORT } from './screenWords'

// Plan Task 33 (review I6): one option's detail from getOptionDetail, its break-even chart and the
// two paths. The data is the demo's Shop Fargate option until the Task 27 capture exists.

const W = 'w-shop-web'

async function mount(
  {
    role = 'member',
    requests = [],
    curve = breakEvenFor('ecs_fargate'),
    missing = false,
    detailOver = (d) => d,
    requestsError = null,
  }: {
    role?: Role
    requests?: BuildRequest[]
    curve?: BreakEvenView
    /** The 404's detail, or the error itself (one the real HTTP client threw for an API body). */
    missing?: false | string | Error
    detailOver?: (d: OptionDetailView) => OptionDetailView
    requestsError?: unknown
  } = {},
) {
  const ws = await workspace(role)
  const g = detailFor(ws.connectionId)
  vi.spyOn(ws.api, 'getApplication').mockResolvedValue(g)
  // As the API sends it: each USD figure also as the reader reads it (USD here), rounded once.
  const detail = demoShowRanges(detailOver(withDetailParts(demoOptionDetail('shop', W, 'ecs_fargate', null))), 'USD', null, '2026-12-24')
  const error = typeof missing === 'string' ? new ApiError(404, missing) : missing
  const get = error
    ? vi.spyOn(ws.api, 'getOptionDetail').mockRejectedValue(error)
    : vi.spyOn(ws.api, 'getOptionDetail').mockResolvedValue(detail)
  const breakEven = error
    ? vi.spyOn(ws.api, 'getBreakEven').mockRejectedValue(error)
    : vi.spyOn(ws.api, 'getBreakEven').mockResolvedValue(curve)
  if (requestsError) vi.spyOn(ws.api, 'listBuildRequests').mockRejectedValue(requestsError)
  else vi.spyOn(ws.api, 'listBuildRequests').mockResolvedValue(requests)
  const ask = vi
    .spyOn(ws.api, 'requestBuild')
    .mockResolvedValue({ id: 'br-1', workloadId: W, itemId: 'ecs_fargate', status: 'open', requestedAt: '2026-12-24T09:00:00Z', changed: false })
  const t = await ws.api.getTenant(ws.tenantId)
  vi.spyOn(ws.api, 'getTenant').mockResolvedValue({ ...t, deployAdvice: true })
  return { ...ws, ...open(ws.api, `/applications/${g.id}/options/${W}/ecs_fargate`), g, get, ask, breakEven }
}

beforeEach(() => localStorage.clear())
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('Option detail', () => {
  it('detail shows pillars, WA ids, steps, rollback and move id', async () => {
    const { get, breakEven } = await mount({ detailOver: (d) => ({ ...d, stranded: { monthUsd: '38.00', totalUsd: '228.00' } }) })
    expect(await screen.findByRole('heading', { level: 1, name: /ECS on Fargate/ }, { timeout: 10_000 })).toBeTruthy()
    expect(get).toHaveBeenCalledWith(expect.any(String), expect.any(String), W, 'ecs_fargate', null)
    expect(breakEven).toHaveBeenCalledWith(expect.any(String), expect.any(String), W, 'ecs_fargate', null)
    expect(screen.getByText(DETAIL.moveLine('M24'))).toBeTruthy()
    const pillars = screen.getByRole('table', { name: TUNE.pillarsTitle })
    expect(within(pillars).getAllByRole('row').slice(1)).toHaveLength(6)
    expect(screen.getByRole('link', { name: 'PERF02-BP01' }).getAttribute('href')).toMatch(/^https:\/\/docs\.aws\.amazon\.com\//)
    expect(within(screen.getByRole('list', { name: TUNE.stepsTitle })).getAllByRole('listitem')).toHaveLength(4)
    expect(screen.getByText(/point the load balancer back at the old scaling group/)).toBeTruthy()
    expect(screen.getByText(/Check that nothing writes to the servers’ own disks/)).toBeTruthy()
    // List and effective bases, and the commitment it would leave unused.
    expect(screen.getByText(DETAIL.listCost('$640.00'))).toBeTruthy()
    expect(screen.getByText(DETAIL.effectiveCost('$545.00'))).toBeTruthy()
    expect(screen.getByText(DETAIL.stranded('$38.00', '$228.00'))).toBeTruthy()
    // A fact the report doesn't store is shown as the text "<couldn't check>", not markup.
    expect(document.querySelector('pre')!.textContent).toContain("HealthCheckGracePeriodSeconds: <couldn't check>")
    // Sources with the day they were read.
    expect(screen.getAllByText(TUNE.readOn('18 Dec 2026')).length).toBeGreaterThan(0)
    // The chart, and both paths.
    expect(screen.getByRole('img', { name: CHART.title('ECS on Fargate') })).toBeTruthy()
    expect(screen.getByText(DEPLOY.advisory)).toBeTruthy()
    expect(screen.getByText(DEPLOY.askToBuildNote)).toBeTruthy()
  })

  it('the template block uses the code colours the theme defines', async () => {
    await mount()
    await screen.findByRole('heading', { level: 1, name: /ECS on Fargate/ }, { timeout: 10_000 })
    const pre = document.querySelector('pre')!
    expect(pre).not.toBeNull()
    expectThemeColours(pre)
  })

  it('no commitment left unused (the API sends none yet): no stranded line', async () => {
    await mount()
    expect(await screen.findByRole('heading', { level: 1, name: /ECS on Fargate/ }, { timeout: 10_000 })).toBeTruthy()
    expect(screen.queryByText(/left unused/)).toBeNull()
  })

  it('an option not worked out says so', async () => {
    await mount({ curve: { ...breakEvenFor('ecs_fargate'), points: [], crossings: [], vetoed: [] } })
    expect(await screen.findByText(DETAIL.notComputed)).toBeTruthy()
  })

  it('ask Cloudboosta records once and shows the date', async () => {
    // The request names the row's item id from the API (`option/variant` with a variant).
    const { user, ask } = await mount({ detailOver: (d) => ({ ...d, row: { ...d.row, variant: 'x86_64', itemId: 'ecs_fargate/x86_64' } }) })
    ask.mockResolvedValue({ id: 'br-1', workloadId: W, itemId: 'ecs_fargate/x86_64', status: 'open', requestedAt: '2026-12-24T09:00:00Z', changed: false })
    const button = await screen.findByRole('button', { name: DEPLOY.askToBuild })
    await user.click(button)
    await waitFor(() => expect(screen.getByText(DETAIL.askedOn('24 Dec 2026'))).toBeTruthy())
    expect(ask).toHaveBeenCalledTimes(1)
    expect(ask).toHaveBeenCalledWith(expect.any(String), expect.any(String), W, 'ecs_fargate/x86_64')
    // Recorded: no second request can be sent.
    expect(screen.queryByRole('button', { name: DEPLOY.askToBuild })).toBeNull()
    // The button is gone: focus goes to the result line (WCAG 2.4.3).
    await waitFor(() => expect(document.activeElement?.textContent).toBe(DETAIL.askSent))
  })

  it('when the requests cannot be listed, it says so instead of hiding the button', async () => {
    await mount({ requestsError: new ApiError(500, 'Server error') })
    expect(await screen.findByText(deployProblem(new ApiError(500, 'Server error')))).toBeTruthy()
  })

  it('a withheld row is never shown, even with numbers in its payload; it says which state it is in', async () => {
    const said = { pending: DEPLOY.beingChecked, rejected: "Not recommended after Cloudboosta's review (API)" }
    for (const review of ['pending', 'rejected'] as const) {
      await mount({ detailOver: (d) => ({ ...d, row: { ...d.row, review, reason: review === 'rejected' ? said.rejected : null } }) })
      expect(await screen.findByText(said[review], {}, { timeout: 10_000 })).toBeTruthy()
      expect(screen.queryByText(DETAIL.notFound)).toBeNull()
      expect(document.body.textContent).not.toMatch(/[$₦]/)
      expect(screen.queryByRole('img')).toBeNull()
      expect(screen.queryByRole('button', { name: DEPLOY.askToBuild })).toBeNull()
      cleanup()
      vi.restoreAllMocks()
      localStorage.clear()
    }
  })

  it('a saving below zero reads costs more, not saving', async () => {
    await mount({ detailOver: (d) => ({ ...d, row: { ...d.row, saving: { p10: '-40', p50: '-20', p90: '-5' } } }) })
    const cost = await screen.findByRole('region', { name: DETAIL.costTitle })
    expect(cost.textContent).toContain('Costs $20.00 more a month (between $40.00 more and $5.00 more).')
    expect(cost.textContent).not.toContain('Saving:')
  })

  it('an earlier request shows its date instead of the button', async () => {
    await mount({ requests: [{ id: 'br-0', workloadId: W, itemId: 'ecs_fargate', status: 'open', requestedAt: '2026-12-20T10:02:00Z', changed: false }] })
    expect(await screen.findByText(DETAIL.askedOn('20 Dec 2026'))).toBeTruthy()
    expect(screen.queryByRole('button', { name: DEPLOY.askToBuild })).toBeNull()
  })

  it('changed after you asked line', async () => {
    await mount({ requests: [{ id: 'br-0', workloadId: W, itemId: 'ecs_fargate', status: 'contacted', requestedAt: '2026-12-14T10:02:00Z', changed: true }] })
    expect(await screen.findByText(DEPLOY.changedAfterAsking)).toBeTruthy()
    expect(screen.queryByText(DETAIL.askedOn('14 Dec 2026'))).toBeNull()
  })

  it("after the drift check: a held recommendation keeps its figures and shows the API's note; a withdrawn one says why", async () => {
    await mount({ detailOver: (d) => ({ ...d, row: { ...d.row, status: 'recommended', reason: DRIFT_REASON.trafficRechecking } }) })
    const h1 = await screen.findByRole('heading', { level: 1, name: 'ECS on Fargate' }, { timeout: 10_000 })
    const head = h1.parentElement!.parentElement!
    expect(within(head).getByText(MOVE_STATUS.recommended)).toBeTruthy()
    expect(within(head).getByText(DRIFT_REASON.trafficRechecking)).toBeTruthy()
    expect(document.body.textContent).toContain('$')
    expect(document.body.textContent).not.toMatch(/Cloudboosta is (still )?checking|being checked by Cloudboosta/i)
    cleanup()
    vi.restoreAllMocks()
    localStorage.clear()
    await mount({ detailOver: (d) => ({ ...d, row: { ...d.row, status: 'listed', reason: DRIFT_REASON.trafficChanged } }) })
    const listed = (await screen.findByRole('heading', { level: 1, name: 'ECS on Fargate' }, { timeout: 10_000 })).parentElement!.parentElement!
    expect(within(listed).getByText(MOVE_STATUS.listed)).toBeTruthy()
    expect(within(listed).getByText(DRIFT_REASON.trafficChanged)).toBeTruthy()
  })

  it('ask Cloudboosta to build this: only for an option recommended or listed in the latest report', async () => {
    // PR #199 builds only what is advised now (recommended or listed); anything else has no ask.
    for (const status of ['recommended', 'listed', 'blocked', 'couldnt_check', 'couldnt_price', 'withdrawn'] as const) {
      // Withdrawn: the drift check keeps it listed with the API's traffic_changed reason (#193;
      // report/copy.py REASON_TEXT), and #199 answers 409 for it, as for anything not advised.
      const row = status === 'withdrawn' ? { status: 'listed' as const, reason: DRIFT_REASON.trafficChanged } : { status }
      await mount({ detailOver: (d) => ({ ...d, row: { ...d.row, ...row } }) })
      await screen.findByRole('heading', { level: 1 }, { timeout: 10_000 })
      if (status === 'recommended' || status === 'listed') {
        expect(await screen.findByRole('button', { name: DEPLOY.askToBuild })).toBeTruthy()
      } else {
        expect(screen.queryByRole('heading', { name: DETAIL.pathsTitle })).toBeNull()
        expect(screen.queryByText(DEPLOY.askToBuild)).toBeNull()
      }
      cleanup()
      vi.restoreAllMocks()
      localStorage.clear()
    }
  })

  it("when PR #199 refuses the ask it says why: rejected after Cloudboosta's review or withdrawn by the drift check (409), or not in the latest report any more (404)", async () => {
    // A 409 shows the API's own title (#199 4fa127e: BUILD_REJECTED, no code; BUILD_WITHDRAWN,
    // code build_withdrawn); a 404 says what is gone.
    const lines: [keyof typeof API_ERROR, string][] = [
      ['buildRejected', "Cloudboosta reviewed this and doesn't recommend it, so we won't build it."],
      ['buildWithdrawn', "This app's traffic has changed and this no longer saves money, so we no longer recommend it. Cloudboosta can talk it through with you."],
      ['itemGone', DETAIL.askGone],
      ['workloadGone', DETAIL.askGone],
      ['groupGone', DETAIL.groupGone],
    ]
    for (const [body, line] of lines) {
      const { user, ask } = await mount()
      ask.mockRejectedValue(await httpError(API_ERROR[body]))
      await user.click(await screen.findByRole('button', { name: DEPLOY.askToBuild }, { timeout: 10_000 }))
      expect(await screen.findByText(line)).toBeTruthy()
      expect(screen.queryByText(deployProblem(new ApiError(500, 'x')))).toBeNull()
      cleanup()
      vi.restoreAllMocks()
      localStorage.clear()
    }
  })

  it('a viewer cannot ask, and is told why', async () => {
    const { ask } = await mount({ role: 'viewer' })
    const button = await screen.findByRole('button', { name: DEPLOY.askToBuild })
    expect((button as HTMLButtonElement).disabled).toBe(true)
    expect(screen.getByText(DETAIL.viewerCannotAsk)).toBeTruthy()
    expect(ask).not.toHaveBeenCalled()
  })

  it('an option being checked or gone shows no detail', async () => {
    await mount({ missing: 'Option not found' })
    expect(await screen.findByText(DETAIL.notFound)).toBeTruthy()
    expect(screen.queryByRole('img')).toBeNull()
  })

  it("each 404 says what is missing: the option, the application, or deployment advice", async () => {
    // The API's own 404 bodies (PR #192 deploy_routes and main.py), through the real HTTP client:
    // the S5b-off answer has only a "detail", the others are problem details with a "title".
    const lines: [keyof typeof API_ERROR, string][] = [
      ['optionGone', DETAIL.notFound],
      ['workloadGone', DETAIL.notFound],
      ['groupGone', DETAIL.groupGone],
      ['adviceOff', DETAIL.adviceOff],
      ['reportNotYet', REPORT.notYet],
    ]
    for (const [body, line] of lines) {
      await mount({ missing: (await httpError(API_ERROR[body])) as Error })
      expect(await screen.findByText(line, {}, { timeout: 10_000 })).toBeTruthy()
      for (const other of new Set(lines.map(([, l]) => l))) if (other !== line) expect(screen.queryByText(other)).toBeNull()
      cleanup()
      vi.restoreAllMocks()
      localStorage.clear()
    }
  })

  it('before the first report: "Report not found" reads not available yet', async () => {
    await mount({ missing: 'Report not found' })
    expect(await screen.findByText(REPORT.notYet)).toBeTruthy()
    expect(screen.queryByText(DETAIL.notFound)).toBeNull()
  })
})
