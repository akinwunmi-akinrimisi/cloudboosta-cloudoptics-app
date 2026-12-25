// PR 10b (plan Tasks 33-35): the client calls of the new screens and the demo's answers, in the
// Task 27 shapes of PR #192: the demo is checked against the same shapes as #192's captures
// (deployShapes.ts, deployCaptures.test.ts).
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { mismatch } from './captureShape'
import { DemoApi } from './demo'
import { BREAK_EVEN, BUILD_REQUEST, MOVES, OPTION_DETAIL, OPTIONS, REPORT, REVIEW_DETAIL, REVIEW_SUMMARY, STAFF_BUILD_REQUEST } from './deployShapes'
import { buildRequestGone, deployPath, type OptionRow } from './deploy'
import { HttpApi } from './http'
import { ApiError } from './types'

describe('HttpApi: PR 10b calls', () => {
  it('break-even names the variant; the staff calls use the admin routes', async () => {
    const calls: [string, string, unknown][] = []
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init: RequestInit) => {
        calls.push([init.method ?? 'GET', url, init.body ? JSON.parse(init.body as string) : undefined])
        return new Response(init.method === 'GET' ? '{}' : null, { status: init.method === 'GET' ? 200 : 204 })
      }),
    )
    const api = new HttpApi('/api')
    await api.getBreakEven('t', 'g', 'w1', 'asg_lambda', 'arm64')
    await api.getBreakEven('t', 'g', 'w1', 'ecs_fargate', null)
    await api.listDeployReviews('pending')
    await api.getDeployReview('rv 1')
    await api.decideDeployReview('rv 1', { decision: 'rejected', note: 'Wrong traffic.' })
    await api.listStaffBuildRequests()
    await api.setBuildRequestStatus('br-1', 'contacted')
    await api.getAcceptance()
    await api.getStaffBuildRequest('br 1')
    expect(calls.map(([m, u]) => `${m} ${u.replace('/api', '')}`)).toEqual([
      'GET /v1/tenants/t/map/applications/g/options/w1/asg_lambda/break-even?variant=arm64',
      'GET /v1/tenants/t/map/applications/g/options/w1/ecs_fargate/break-even',
      'GET /v1/admin/costmap/reviews?status=pending',
      'GET /v1/admin/costmap/reviews/rv%201',
      'POST /v1/admin/costmap/reviews/rv%201',
      'GET /v1/admin/costmap/build-requests',
      'PATCH /v1/admin/costmap/build-requests/br-1',
      'GET /v1/admin/costmap/acceptance',
      'GET /v1/admin/costmap/build-requests/br%201',
    ])
    expect(calls[4]![2]).toEqual({ decision: 'rejected', note: 'Wrong traffic.' })
    expect(calls[6]![2]).toEqual({ status: 'contacted' })
    expect(deployPath.breakEven('t', 'g', 'w', 'o')).not.toContain('?')
    vi.unstubAllGlobals()
  })

})

async function demoWorkspace() {
  const api = new DemoApi(0)
  api.openSample()
  const me = await api.me()
  const tenantId = me.memberships[0]!.tenantId
  const [conn] = await api.listApplications(tenantId)
  const groups = conn!.groups.filter((g) => !g.shared)
  return { api, tenantId, groups }
}

describe('demo: PR 10b screens', () => {
  beforeEach(() => localStorage.clear())

  it('every option row and move card carries the item id a build request is keyed on', async () => {
    const { api, tenantId, groups } = await demoWorkspace()
    for (const g of groups) {
      const options = await api.getOptions(tenantId, g.id)
      for (const o of options.workloads.flatMap((w) => w.options)) expect(o.itemId).toBe(o.variant ? `${o.optionId}/${o.variant}` : o.optionId)
      const moves = await api.getMoves(tenantId, g.id)
      for (const m of moves.workloads.flatMap((w) => w.moves)) expect(m.itemId).toBe(m.moveId)
    }
  })

  it('each application has a report in the six sections; a pending item says being checked with no number', async () => {
    const { api, tenantId, groups } = await demoWorkspace()
    const reports = await Promise.all(groups.map((g) => api.getDeployReport(tenantId, g.id)))
    for (const r of reports) {
      expect(Object.keys(r.sections).sort()).toEqual(['appendix', 'couldntSee', 'howItRuns', 'otherWays', 'summary', 'tune'])
      for (const text of Object.values(r.sections)) expect(typeof text).toBe('string')
      // Wording sources: the summary and the why: sections, each Claude's or ours.
      for (const [key, source] of Object.entries(r.narrativeSource)) {
        expect(key === 'summary' || /^why:P-/.test(key)).toBe(true)
        expect(['llm', 'template']).toContain(source)
      }
      // #192's shape: the couldn't-see rows with their keys (the section is their items, one per
      // line), the range line, and the legend's label and name rows.
      expect(mismatch(r, REPORT)).toBeNull()
      expect(r.rangeLegend).toBe('Each range shows a low, a likely and a high amount: our estimate is likely to fall between the low and the high.')
      if (r.couldntSee.length > 0) expect(r.sections.couldntSee).toBe(r.couldntSee.map((c) => c.item).join('\n'))
      else expect(r.sections.couldntSee).toBe('We could see everything we needed for this report.')
    }
    const checked = reports.flatMap((r) => r.sections.otherWays.split('\n\n')).filter((p) => p.includes('being checked by Cloudboosta'))
    expect(checked.length).toBeGreaterThan(0)
    // Named by its label ("function 1"), with no amount, share or saving.
    for (const p of checked) expect(p).not.toMatch(/[$₦%]|save/)
    // Redacted names: label rows; real names: none (the range line only).
    expect(reports.some((r) => r.legend.length > 0)).toBe(true)
    expect(reports.some((r) => r.legend.length === 0)).toBe(true)
  })

  it("the demo's answers have the API's shapes: #192's views and #199's build requests", async () => {
    const { api, tenantId, groups } = await demoWorkspace()
    for (const g of groups) {
      expect(mismatch(await api.getMoves(tenantId, g.id), MOVES)).toBeNull()
      const options = await api.getOptions(tenantId, g.id)
      expect(mismatch(options, OPTIONS)).toBeNull()
      for (const w of options.workloads) {
        for (const o of w.options.filter((x) => x.review !== 'pending' && x.review !== 'rejected' && x.status !== 'couldnt_price')) {
          expect(mismatch(await api.getOptionDetail(tenantId, g.id, w.workloadId, o.optionId, o.variant), OPTION_DETAIL)).toBeNull()
          expect(mismatch(await api.getBreakEven(tenantId, g.id, w.workloadId, o.optionId, o.variant), BREAK_EVEN)).toBeNull()
        }
      }
    }
    const staff = new DemoApi(0)
    for (const status of ['pending', 'approved'] as const) {
      const queue = await staff.listDeployReviews(status)
      expect(mismatch(queue, [REVIEW_SUMMARY])).toBeNull()
      for (const q of queue) expect(mismatch(await staff.getDeployReview(q.reviewId), REVIEW_DETAIL)).toBeNull()
    }
    // #199's build requests: the staff list, and the customer's ask and list.
    expect(mismatch(await staff.listStaffBuildRequests(), [STAFF_BUILD_REQUEST])).toBeNull()
    const g = groups[0]!
    const w = (await api.getOptions(tenantId, g.id)).workloads[0]!
    expect(mismatch(await api.requestBuild(tenantId, g.id, w.workloadId, w.options[0]!.itemId), BUILD_REQUEST)).toBeNull()
    expect(mismatch(await api.listBuildRequests(tenantId, g.id), [BUILD_REQUEST])).toBeNull()
  })

  it('break-even: a vetoed stretch, a crossing, and one option not worked out', async () => {
    const { api, tenantId, groups } = await demoWorkspace()
    const curves = []
    for (const g of groups) {
      const options = await api.getOptions(tenantId, g.id)
      const w = options.workloads[0]!
      for (const o of w.options.filter((x) => x.review !== 'pending' && x.review !== 'rejected' && x.status !== 'couldnt_price')) {
        curves.push(await api.getBreakEven(tenantId, g.id, w.workloadId, o.optionId, o.variant))
      }
    }
    const shown = curves.filter((c) => c.points.length > 0)
    expect(shown.some((c) => c.vetoed.length > 0)).toBe(true)
    expect(shown.some((c) => c.crossings.length > 0)).toBe(true)
    // Left out by the report's time box: no points. The 12-week range has no source yet (null).
    expect(curves.some((c) => c.points.length === 0)).toBe(true)
    for (const c of curves) expect(c.range12w).toBeNull()
    for (const c of shown) {
      expect(c.points).toHaveLength(41)
      const ks = c.points.map((p) => p.k)
      expect([...ks].sort((a, b) => a - b)).toEqual(ks)
      for (const p of c.points) {
        for (const r of [p.present, p.alt]) expect(Number(r.p10) <= Number(r.p50) && Number(r.p50) <= Number(r.p90)).toBe(true)
      }
    }
  })

  it("a rejected option has no numbers, says so, and is never in the staff queue", async () => {
    const { api, tenantId, groups } = await demoWorkspace()
    const rows = (await Promise.all(groups.map((g) => api.getOptions(tenantId, g.id)))).flatMap((o) => o.workloads.flatMap((w) => w.options))
    const rejected = rows.filter((o) => o.review === 'rejected')
    expect(rejected.length).toBeGreaterThan(0)
    for (const o of rejected) {
      expect([o.listMonthUsd, o.effectiveMonthUsd, o.saving, o.oneOff, o.payback, o.effortDays]).toEqual([null, null, null, null, null, null])
      // Still "recommended" in the plan, as #192 sends it: the review, not the status, withholds it.
      expect(o.status).toBe('recommended')
      expect(o.reason).toBe("Not recommended after Cloudboosta's review")
    }
    const queue = await new DemoApi(0).listDeployReviews('pending')
    for (const o of rejected) expect(queue.some((q) => q.itemId === o.itemId && q.optionTitle === o.title)).toBe(false)
  })

  it("the demo's 404s are the API's: a row the review holds back (pending or rejected) is 'Option not found', another workload 'Workload not found'; break-even reads the variant", async () => {
    const { api, tenantId, groups } = await demoWorkspace()
    const rows: { g: string; w: string; o: OptionRow }[] = []
    for (const g of groups) for (const w of (await api.getOptions(tenantId, g.id)).workloads) for (const o of w.options) rows.push({ g: g.id, w: w.workloadId, o })
    const held = rows.filter((x) => x.o.review === 'pending' || x.o.review === 'rejected')
    expect(new Set(held.map((x) => x.o.review))).toEqual(new Set(['pending', 'rejected']))
    for (const x of held) {
      await expect(api.getOptionDetail(tenantId, x.g, x.w, x.o.optionId, x.o.variant)).rejects.toMatchObject({ status: 404, message: 'Option not found' })
      await expect(api.getBreakEven(tenantId, x.g, x.w, x.o.optionId, x.o.variant)).rejects.toMatchObject({ status: 404, message: 'Option not found' })
    }
    const shown = rows.find((x) => x.o.review === 'approved')!
    await expect(api.getOptionDetail(tenantId, shown.g, 'w-other', shown.o.optionId, null)).rejects.toMatchObject({ status: 404, message: 'Workload not found' })
    await expect(api.getBreakEven(tenantId, shown.g, 'w-other', shown.o.optionId, null)).rejects.toMatchObject({ status: 404, message: 'Workload not found' })
    // The variant names the row (deploy_views.find_option): one the plan doesn't have is not there.
    await expect(api.getBreakEven(tenantId, shown.g, shown.w, shown.o.optionId, 'arm64')).rejects.toMatchObject({ status: 404, message: 'Option not found' })
    expect(mismatch(await api.getBreakEven(tenantId, shown.g, shown.w, shown.o.optionId, shown.o.variant), BREAK_EVEN)).toBeNull()
  })

  it('drift: one crossed option with its date', async () => {
    const { api, tenantId, groups } = await demoWorkspace()
    const drift = (await Promise.all(groups.map((g) => api.getDrift(tenantId, g.id)))).flatMap((d) => d.workloads)
    const crossed = drift.filter((d) => d.state === 'crossed')
    expect(crossed).toHaveLength(1)
    expect(crossed[0]!.sinceDate).toMatch(/^\d{4}-\d{2}-\d{2}$/)
    // PR #193: optionId is the plan item id, and a recommendation being checked has no margin.
    const items = new Map<string, OptionRow>()
    for (const g of groups) {
      for (const w of (await api.getOptions(tenantId, g.id)).workloads) for (const o of w.options) items.set(`${w.workloadId} ${o.itemId}`, o)
    }
    for (const d of drift) {
      const o = items.get(`${d.workloadId} ${d.optionId}`)
      expect(o, d.optionId).toBeTruthy()
      expect(d.marginPct === null).toBe(o!.review === 'pending')
      // A decimal string as the API rounded it (Decimal), never a number.
      if (d.marginPct !== null) expect(d.marginPct).toMatch(/^-?\d+(\.\d+)?$/)
    }
    expect(drift.some((d) => d.marginPct === null)).toBe(true)
  })

  it('staff: approve, reject only with a note, never twice', async () => {
    const api = new DemoApi(0)
    const pending = await api.listDeployReviews('pending')
    expect(pending.length).toBeGreaterThanOrEqual(2)
    const [first, second] = pending
    // PR #192: the list rows have 10 fields, and the detail adds 11.
    expect(Object.keys(first!)).toHaveLength(10)
    const detail = await api.getDeployReview(first!.reviewId)
    expect(Object.keys(detail)).toHaveLength(21)
    expect(detail.option!.saving).not.toBeNull()
    expect(Object.keys(detail.facts).length).toBeGreaterThan(0)
    expect(detail.current).toBe(true)
    const decided = await api.decideDeployReview(first!.reviewId, { decision: 'approved', note: null })
    expect(decided).toMatchObject({ reviewId: first!.reviewId, status: 'approved' })
    expect(decided.decidedAt).toMatch(/^\d{4}-\d{2}-\d{2}T/)
    await expect(api.decideDeployReview(first!.reviewId, { decision: 'approved', note: null })).rejects.toMatchObject({ status: 409 })
    await expect(api.decideDeployReview(second!.reviewId, { decision: 'rejected', note: '  ' })).rejects.toMatchObject({ status: 422 })
    await api.decideDeployReview(second!.reviewId, { decision: 'rejected', note: 'The traffic read is too short.' })
    expect((await api.listDeployReviews('pending')).map((r) => r.reviewId)).not.toContain(first!.reviewId)
    expect((await api.listDeployReviews('approved')).map((r) => r.reviewId)).toContain(first!.reviewId)
    expect(await api.getDeployReview(second!.reviewId)).toMatchObject({ status: 'rejected', note: 'The traffic read is too short.' })
    await expect(api.getDeployReview('nope')).rejects.toBeInstanceOf(ApiError)
  })

  it('staff: build requests carry a changed badge and take a status', async () => {
    const api = new DemoApi(0)
    const list = await api.listStaffBuildRequests()
    expect(list.some((b) => b.changed)).toBe(true)
    // The working list, as #199 sends it without a status: open and contacted, never closed.
    expect(list.map((b) => b.status).sort()).toEqual(['contacted', 'open'])
    const open = list.find((b) => b.status === 'open')!
    expect([open.contactedAt, open.closedAt, open.closedByEmail]).toEqual([null, null, null])
    await api.setBuildRequestStatus(open.id, 'contacted')
    const contacted = (await api.listStaffBuildRequests()).find((b) => b.id === open.id)!
    expect(contacted.status).toBe('contacted')
    // As the API (0096): the change records when; closing also records who.
    expect([typeof contacted.contactedAt, contacted.closedAt, contacted.closedByEmail]).toEqual(['string', null, null])
    await api.setBuildRequestStatus(open.id, 'closed')
    expect((await api.listStaffBuildRequests()).map((b) => b.id)).not.toContain(open.id)
    // The email's link still reads it by id, closed (3d-10c), in the API's shape; an unknown id is
    // the API's 404.
    const closed = await api.getStaffBuildRequest(open.id)
    expect(closed.status).toBe('closed')
    expect([closed.contactedAt, typeof closed.closedAt, closed.closedByEmail]).toEqual([contacted.contactedAt, 'string', 'you@example.com'])
    expect(mismatch(closed, STAFF_BUILD_REQUEST)).toBeNull()
    expect(buildRequestGone(await api.getStaffBuildRequest('br-9999').catch((e: unknown) => e))).toBe(true)
    const acceptance = await api.getAcceptance()
    expect(acceptance.judgeA.judged).toBeLessThan(20)
    expect(acceptance.priceChecks.length).toBeGreaterThan(0)
  })
})
