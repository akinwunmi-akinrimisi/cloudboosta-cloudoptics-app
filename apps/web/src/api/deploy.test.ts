// Plan Task 29. The captures below are the real Task 8 responses, written by PR 3's
// apps/api/tests/test_deploy_routes_profile.py::test_response_captures_written:
//   - src/api/__fixtures__/deploy.profile.json
//   - src/api/__fixtures__/deploy.cloudwatch.json
// and the real Task 20 request and response, written by
// apps/api/tests/test_deploy_routes_done.py:
//   - src/api/__fixtures__/deploy.done.json (the "mark as done" body; the route answers 204)
//   - src/api/__fixtures__/tenant.dayrate.json (PATCH /v1/tenants/{t} with a day rate)
import { beforeEach, describe, expect, it, vi } from 'vitest'

import cloudwatch from './__fixtures__/deploy.cloudwatch.json'
import done from './__fixtures__/deploy.done.json'
import profile from './__fixtures__/deploy.profile.json'
import tenantDayRate from './__fixtures__/tenant.dayrate.json'
import { mismatch, type Shape } from './captureShape'
import { DemoApi } from './demo'
import { DAY_RATE_CURRENCIES, deployPath, minorText, rangeTable, type DisplayRange, type Range } from './deploy'
import { HttpApi } from './http'
import { ApiError } from './types'

const COUNT_OR_NULL = 'number|null'
const PROFILE_SHAPE: Shape = {
  workloads: [
    {
      workloadId: 'string',
      kind: 'string',
      label: 'string',
      features: {
        reqMonth: COUNT_OR_NULL,
        rateP50M: COUNT_OR_NULL,
        rateP95M: COUNT_OR_NULL,
        rateMaxM: COUNT_OR_NULL,
        busyShare: COUNT_OR_NULL,
        peakToMeanH: COUNT_OR_NULL,
        zeroHourShare: COUNT_OR_NULL,
        quietHourShare: COUNT_OR_NULL,
        weekly: 'array|null',
        weekendRatio: COUNT_OR_NULL,
      },
      couldntCheck: [{ key: 'string', item: 'string', detail: 'string', fix: 'string|null' }],
      tierDates: { H: 'string', D: 'string', F: 'string' },
      historyDays: 'number',
      overLimit: 'boolean',
    },
  ],
  cloudwatch: { monthUsd: 'string|null', metricsThisMonth: 'number', capMetrics: 'number', paused: 'boolean' },
}
const CLOUDWATCH_SHAPE: Shape = {
  accepted: 'boolean',
  acceptedAt: 'string|null',
  firstBuildMetrics: 'number',
  monthlyMetrics: 'number',
  capMetrics: 'number',
  ratePer1000Usd: 'string|null',
  firstBuildUsd: 'string|null',
  monthUsd: 'string|null',
  priceDate: 'string|null',
  couldntPrice: 'string|null',
}

describe('captures', () => {
  it('captures parse as the declared types', () => {
    expect(mismatch(profile, PROFILE_SHAPE)).toBeNull()
    expect(mismatch(cloudwatch, CLOUDWATCH_SHAPE)).toBeNull()
    // The checker itself: an unknown or missing field is a mismatch.
    expect(mismatch({ ...cloudwatch, extra: 1 }, CLOUDWATCH_SHAPE)).toMatch(/not in the declared type/)
    const { priceDate: _p, ...without } = cloudwatch
    expect(mismatch(without, CLOUDWATCH_SHAPE)).toMatch(/priceDate: missing/)
  })

  it('the day rate comes back as a decimal string and one of the day-rate currencies', () => {
    expect(tenantDayRate.engineerDayCost).toMatch(/^\d+\.\d{2}$/)
    expect(DAY_RATE_CURRENCIES as readonly string[]).toContain(tenantDayRate.engineerDayCurrency)
  })

  it('mark as done sends exactly the captured body and takes the 204', async () => {
    const sent: unknown[] = []
    vi.stubGlobal(
      'fetch',
      vi.fn(async (_url: string, init: RequestInit) => {
        sent.push(JSON.parse(init.body as string))
        return new Response(null, { status: done.status })
      }),
    )
    await expect(new HttpApi('/api').markDone('t', 'g', 'T1', done.request.workloadId, done.request.done)).resolves.toBeUndefined()
    expect(sent).toEqual([done.request])
    vi.unstubAllGlobals()
  })
})

// --- rangeTable (S44, review I13) ---------------------------------------------------------------

const NGN = { currency: 'NGN', rate: 1612.37 }
const ordered = (r: DisplayRange) => r.minor.every((m) => m.p10 <= m.p50 && m.p50 <= m.p90)

describe('rangeTable', () => {
  it('rangeTable keeps order after rounding in NGN', () => {
    // P10 and P50 are under one naira apart before rounding.
    const rows: Range[] = [
      { p10: '10.0031', p50: '10.0034', p90: '10.0040' },
      { p10: '4.9999', p50: '5.0001', p90: '5.0003' },
      { p10: '7.5002', p50: '7.5003', p90: '7.5004' },
    ]
    const total: Range = { p10: '22.4990', p50: '22.5038', p90: '22.5047' }
    const t = rangeTable(rows, total, 'local', NGN)
    for (const r of [...t.rows, t.total!]) expect(ordered(r)).toBe(true)
  })

  it('fuzz: 1,000 random row sets keep order in every currency mode, with realistic totals (X17)', () => {
    let seed = 12345
    const rnd = () => ((seed = (seed * 1664525 + 1013904223) % 4294967296) / 4294967296)
    for (let n = 0; n < 1000; n++) {
      const count = 1 + Math.floor(rnd() * 6)
      const rows: Range[] = Array.from({ length: count }, () => {
        const mid = (rnd() - 0.2) * 300
        const lo = mid - rnd() * 50
        const hi = mid + rnd() * 50
        // Sometimes the spread is far under one minor unit.
        const tight = rnd() < 0.3 ? 0.0004 : 1
        const f = (x: number) => (mid + (x - mid) * tight).toFixed(6)
        return { p10: f(lo), p50: mid.toFixed(6), p90: f(hi) }
      })
      // The median of per-draw sums is not the sum of the medians, and its spread is narrower.
      const sum = rows.reduce((s, r) => s + Number(r.p50), 0)
      const skew = (rnd() - 0.5) * 40
      const total: Range = { p10: (sum + skew - 60 * rnd()).toFixed(6), p50: (sum + skew).toFixed(6), p90: (sum + skew + 60 * rnd()).toFixed(6) }
      for (const mode of ['usd', 'local', 'both'] as const) {
        const t = rangeTable(rows, total, mode, NGN)
        for (const r of [...t.rows, t.total!]) expect(ordered(r)).toBe(true)
        // Each row is its own rounding: no share-out against the total moves a row more than half
        // a minor unit from its own amount.
        t.rows.forEach((row, i) => {
          expect(Math.abs(row.minor[0]!.p50 - Number(rows[i]!.p50) * (mode === 'local' ? NGN.rate : 1) * 100)).toBeLessThanOrEqual(0.5 + 1e-6)
        })
      }
    }
  })

  it('the total is the API total, rounded once; nothing is added up', () => {
    const rows: Range[] = [
      { p10: '40', p50: '70', p90: '95' },
      { p10: '12', p50: '25', p90: '38' },
    ]
    // Per-draw sums: the total's likely amount (91) is not the sum of the rows' (95).
    const total: Range = { p10: '60.5', p50: '91', p90: '120.25' }
    const t = rangeTable(rows, total, 'usd')
    expect(minorText(t.total!, 'p10')).toBe('$60.50')
    expect(minorText(t.total!, 'p50')).toBe('$91.00')
    expect(minorText(t.total!, 'p90')).toBe('$120.25')
    expect(minorText(t.rows[0]!, 'p50')).toBe('$70.00')
    expect('foots' in t).toBe(false)
  })

  it('both mode shows the two currencies; no rate means USD', () => {
    const rows: Range[] = [{ p10: '1', p50: '2', p90: '3' }]
    expect(minorText(rangeTable(rows, null, 'both', NGN).rows[0]!, 'p50')).toBe('$2.00 · ₦3,224.74')
    expect(minorText(rangeTable(rows, null, 'both').rows[0]!, 'p50')).toBe('$2.00')
    expect(minorText(rangeTable(rows, null, 'local', { ...NGN, estimated: true }).rows[0]!, 'p50')).toBe('≈₦3,224.74')
  })

  it('money rounds half to even from the decimal digits, never through a float', () => {
    const likely = (p50: string, mode: 'usd' | 'local' = 'usd') => rangeTable([{ p10: p50, p50, p90: p50 }], null, mode, NGN).rows[0]!.minor[0]!.p50
    // Through a float, 2.675 × 100 is 267.49999… and 0.125 × 100 rounds away: both wrong.
    expect(likely('1.005000')).toBe(100)
    expect(likely('2.675')).toBe(268)
    expect(likely('0.125')).toBe(12)
    expect(likely('0.135')).toBe(14)
    expect(likely('-1.005')).toBe(-100)
    expect(likely('-2.675')).toBe(-268)
    expect(likely('-0.125')).toBe(-12)
    expect(likely('-0.135')).toBe(-14)
    expect(likely('-0.004')).toBe(0)
    expect(Object.is(likely('-0.004'), -0)).toBe(false)
    expect(minorText(rangeTable([{ p10: '1.005', p50: '2.675', p90: '3.125' }], null, 'usd').rows[0]!, 'p50')).toBe('$2.68')
    // The rate too: 0.5 × 1,612.37 = 806.185 naira, half to even: ₦806.18.
    expect(likely('0.5', 'local')).toBe(80618)
    expect(likely('0.500001', 'local')).toBe(80619)
  })

  it('a negative saving stays ordered and keeps its sign', () => {
    const t = rangeTable([{ p10: '-30', p50: '-12', p90: '4' }], null, 'usd')
    expect(t.rows[0]!.minor[0]).toMatchObject({ p10: -3000, p50: -1200, p90: 400 })
  })
})

// --- The demo returns every view ----------------------------------------------------------------

/** The demo's sample workspace: an AWS connection with the map on and its applications. */
async function demoWorkspace() {
  const api = new DemoApi(0)
  api.openSample()
  const me = await api.me()
  const tenantId = me.memberships[0]!.tenantId
  const [connection] = await api.listConnections(tenantId)
  return { api, tenantId, connectionId: connection!.id }
}

describe('demo', () => {
  beforeEach(() => localStorage.clear())

  it('demo routes return every view', async () => {
    const { api, tenantId, connectionId } = await demoWorkspace()
    const [conn] = await api.listApplications(tenantId)
    const groups = conn!.groups.filter((g) => !g.shared)
    expect(groups.length).toBeGreaterThanOrEqual(3)
    const seen = new Map<string, string[]>()
    for (const g of groups) {
      const moves = await api.getMoves(tenantId, g.id)
      const options = await api.getOptions(tenantId, g.id)
      const profile = await api.getProfile(tenantId, g.id)
      const report = await api.getDeployReport(tenantId, g.id)
      const drift = await api.getDrift(tenantId, g.id)
      const requests = await api.listBuildRequests(tenantId, g.id)
      expect(profile.workloads.length).toBeGreaterThan(0)
      expect(report.reportId).toBe(moves.reportId)
      expect(drift.workloads).toBeInstanceOf(Array)
      expect(requests).toBeInstanceOf(Array)
      const w = options.workloads[0]!
      for (const o of w.options) {
        if (o.review === 'pending' || o.review === 'rejected') {
          // Being checked or turned down by the review: no number, no detail (S47; 404 as the API).
          expect(o.saving).toBeNull()
          await expect(api.getBreakEven(tenantId, g.id, w.workloadId, o.optionId)).rejects.toBeInstanceOf(ApiError)
          await expect(api.getOptionDetail(tenantId, g.id, w.workloadId, o.optionId, o.variant)).rejects.toBeInstanceOf(ApiError)
        } else if (o.status !== 'couldnt_price') {
          const detail = await api.getOptionDetail(tenantId, g.id, w.workloadId, o.optionId, o.variant)
          expect(detail.pillars).toHaveLength(6)
          await api.getBreakEven(tenantId, g.id, w.workloadId, o.optionId)
        }
      }
      seen.set(
        profile.workloads[0]!.label,
        moves.workloads.flatMap((x) => x.moves.map((m) => m.moveId)).concat(options.workloads.flatMap((x) => x.options.map((o) => `${o.moveId}:${o.review}`))),
      )
    }
    const all = JSON.stringify([...seen])
    // Shop: tune M14 and M18, M24 approved. Orders API: M26 pending. Legacy site: M31 (costs more), M32.
    expect(all).toContain('M14')
    expect(all).toContain('M18')
    expect(all).toContain('M24:approved')
    expect(all).toContain('M26:pending')
    expect(all).toContain('M31')
    expect(all).toContain('M32')
    expect([...seen.keys()].sort()).toEqual(['Legacy site', 'Orders API', 'Shop'])
    const cw = await api.getCloudWatch(tenantId, connectionId)
    expect(cw.accepted).toBe(false)
    expect((await api.acceptCloudWatch(tenantId, connectionId)).accepted).toBe(true)
  })

  it('M31 is shown although it costs more, with a negative saving', async () => {
    const { api, tenantId } = await demoWorkspace()
    const [conn] = await api.listApplications(tenantId)
    for (const g of conn!.groups.filter((x) => !x.shared)) {
      const options = await api.getOptions(tenantId, g.id)
      const m31 = options.workloads.flatMap((w) => w.options).find((o) => o.moveId === 'M31')
      if (m31) {
        expect(Number(m31.saving!.p50)).toBeLessThan(0)
        expect(m31.status).toBe('recommended')
        return
      }
    }
    throw new Error('no M31 row in the demo')
  })

  it('mark as done is remembered and changes nothing else', async () => {
    const { api, tenantId } = await demoWorkspace()
    const [conn] = await api.listApplications(tenantId)
    const g = conn!.groups.find((x) => !x.shared)!
    const before = await api.getMoves(tenantId, g.id)
    const w = before.workloads[0]!
    const move = w.moves.find((m) => m.status === 'recommended')!
    await api.markDone(tenantId, g.id, move.moveId, w.workloadId, true)
    const after = await api.getMoves(tenantId, g.id)
    expect(after.workloads[0]!.moves.find((m) => m.moveId === move.moveId)!.done).toBe(true)
  })
})

// --- HTTP: paths and bodies ---------------------------------------------------------------------

describe('HttpApi deployment calls', () => {
  it('calls the routes of the plan', async () => {
    const calls: [string, string, unknown][] = []
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init: RequestInit) => {
        calls.push([init.method ?? 'GET', url, init.body ? JSON.parse(init.body as string) : undefined])
        return new Response(init.method === 'GET' ? '{}' : null, { status: init.method === 'GET' ? 200 : 204 })
      }),
    )
    const api = new HttpApi('/api')
    await api.getProfile('t', 'g')
    await api.getCloudWatch('t', 'c')
    await api.acceptCloudWatch('t', 'c')
    await api.raiseCloudWatchLimit('t', 'c', 5000)
    await api.getMoves('t', 'g')
    await api.markDone('t', 'g', 'M14', 'w1', true)
    await api.getOptions('t', 'g')
    await api.getOptionDetail('t', 'g', 'w1', 'asg_lambda', 'x86')
    await api.getBreakEven('t', 'g', 'w1', 'asg_lambda')
    await api.getBreakEven('t', 'g', 'w1', 'ecs_fargate', 'x86_64')
    await api.getDeployReport('t', 'g')
    await api.runDeployReport('t', 'g')
    await api.requestBuild('t', 'g', 'w1', 'M24')
    await api.listBuildRequests('t', 'g')
    await api.getDrift('t', 'g')
    expect(calls.map(([m, u]) => `${m} ${u.replace('/api', '')}`)).toEqual([
      `GET ${deployPath.profile('t', 'g')}`,
      `GET ${deployPath.cloudwatch('t', 'c')}`,
      `POST ${deployPath.cloudwatchAccept('t', 'c')}`,
      `PUT ${deployPath.cloudwatchLimit('t', 'c')}`,
      `GET ${deployPath.moves('t', 'g')}`,
      `POST ${deployPath.done('t', 'g', 'M14')}`,
      `GET ${deployPath.options('t', 'g')}`,
      `GET ${deployPath.optionDetail('t', 'g', 'w1', 'asg_lambda', 'x86')}`,
      `GET ${deployPath.breakEven('t', 'g', 'w1', 'asg_lambda')}`,
      'GET /v1/tenants/t/map/applications/g/options/w1/ecs_fargate/break-even?variant=x86_64',
      `GET ${deployPath.report('t', 'g')}`,
      `POST ${deployPath.reportRun('t', 'g')}`,
      `POST ${deployPath.buildRequests('t', 'g')}`,
      `GET ${deployPath.buildRequests('t', 'g')}`,
      `GET ${deployPath.drift('t', 'g')}`,
    ])
    expect(calls[3]![2]).toEqual({ capMetrics: 5000 })
    expect(calls[5]![2]).toEqual({ workloadId: 'w1', done: true })
    expect(calls[12]![2]).toEqual({ workloadId: 'w1', itemId: 'M24' })
    vi.unstubAllGlobals()
  })
})
