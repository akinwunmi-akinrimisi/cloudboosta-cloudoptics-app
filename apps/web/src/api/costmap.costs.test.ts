import { describe, expect, it } from 'vitest'

import capturedAppCosts from './__fixtures__/costmap-application-costs.json'
import capturedCosts from './__fixtures__/costmap-costs.json'
import capturedSplit from './__fixtures__/costmap-split-data.json'
import {
  costFx,
  formatCostMoney,
  formatCostParts,
  shareOut,
  type ApplicationCosts,
  type CostLine,
  type MapCosts,
  type SplitData,
} from './costmap'

// The cost types against JSON the real API routes returned (apps/api
// tests/test_costmap_cost_routes.py writes these files). As in costmap.groups.test.ts, each key
// list names every field of its type, and every captured object carries exactly those keys
// (the split-data route leaves out empty fields, so those keys are optional there).

const keys = <T>(shape: Record<keyof T, true>) => Object.keys(shape).sort()
const sorted = (o: object) => Object.keys(o).sort()

const COSTS = keys<MapCosts>({
  connectionId: true,
  snapshotId: true,
  state: true,
  period: true,
  totalUsd: true,
  reconciled: true,
  fx: true,
  fxMissing: true,
  applications: true,
  shared: true,
  notInApplicationUsd: true,
  dataTransferNotTied: true,
  notTied: true,
  costedNotDiscovered: true,
  split: true,
  joinStats: true,
})
const APP = keys<ApplicationCosts>({
  groupId: true,
  connectionId: true,
  snapshotId: true,
  costUsd: true,
  period: true,
  lines: true,
  couldNotSplit: true,
  overridesOutOfDate: true,
  truncated: true,
})
const LINE = keys<CostLine>({
  nodeId: true,
  kind: true,
  name: true,
  shortId: true,
  role: true,
  share: true,
  rule: true,
  note: true,
  nodeCostUsd: true,
  allocatedUsd: true,
  byGroup: true,
  source: true,
  children: true,
  users: true,
  overrideVersion: true,
})
const SPLIT_REQUIRED = ['connectionId', 'offer', 'state', 'natTemplateUrl']
const SPLIT = keys<SplitData>({
  connectionId: true,
  offer: true,
  export: true,
  checkedAt: true,
  state: true,
  containersSince: true,
  networkingSince: true,
  natTemplateUrl: true,
  stackUpdateUrl: true,
  stackVersion: true,
  needsTemplate: true,
})

describe('costmap cost types', () => {
  it('types match captured server JSON', () => {
    const list = capturedCosts as unknown as MapCosts[]
    expect(list.length).toBeGreaterThan(0)
    for (const e of list) {
      expect(sorted(e)).toEqual(COSTS)
      expect(sorted(e.period!)).toEqual(['days', 'start', 'through'])
      expect(sorted(e.fx!)).toEqual(['basis', 'currency', 'estimated', 'rate'])
      for (const a of e.applications) expect(sorted(a)).toEqual(['costUsd', 'groupId', 'sharedInUsd'])
      for (const d of e.dataTransferNotTied) expect(sorted(d)).toEqual(['accountId', 'costUsd', 'region'])
      for (const n of e.notTied) expect(sorted(n)).toEqual(['category', 'costUsd'])
      expect(sorted(e.costedNotDiscovered!)).toEqual(['byService', 'count', 'top', 'totalUsd'])
      for (const t of e.costedNotDiscovered!.top)
        expect(sorted(t)).toEqual(['accountId', 'costUsd', 'label', 'large', 'region', 'resourceId', 'service'])
      expect(sorted(e.split)).toEqual(['containersSince', 'networkingSince', 'state'])
      // Money comes as decimal strings, never floats.
      expect(typeof e.totalUsd).toBe('string')
    }

    const app = capturedAppCosts as unknown as ApplicationCosts
    expect(sorted(app)).toEqual(APP)
    expect(app.lines.length).toBeGreaterThan(0)
    for (const l of app.lines) {
      expect(sorted(l)).toEqual(LINE)
      for (const c of l.children) expect(sorted(c)).toEqual(['costUsd', 'kind', 'name', 'nodeId'])
    }
    expect(app.lines.some((l) => l.children.length > 0)).toBe(true)
    // The capture holds shared lines, each with the applications it is split between.
    const shared = app.lines.filter((l) => l.users.length > 0)
    expect(shared.length).toBeGreaterThan(0)
    for (const l of shared) for (const u of l.users) expect(sorted(u)).toEqual(['groupId', 'share'])

    for (const s of capturedSplit as unknown as SplitData[]) {
      for (const k of SPLIT_REQUIRED) expect(Object.keys(s)).toContain(k)
      for (const k of Object.keys(s)) expect(SPLIT).toContain(k)
    }
  })

  it('converts with the period rate, and shows USD without one', () => {
    const fx = costFx({ currency: 'NGN', rate: '1612.5', estimated: false, basis: 'official' })
    expect(fx).toEqual({ currency: 'NGN', rate: 1612.5, estimated: false })
    expect(costFx({ currency: 'USD', rate: '1', estimated: false, basis: 'official' })).toBeNull()
    expect(costFx(null)).toBeNull()
    expect(formatCostMoney('10.000000', fx, 'usd')).toBe('$10.00')
    expect(formatCostMoney('10.000000', fx, 'local')).toBe('₦16,125.00')
    expect(formatCostMoney('10.000000', fx, 'both')).toBe('$10.00 · ₦16,125.00')
    expect(formatCostMoney('10', null, 'both')).toBe('$10.00')
  })
})

describe('shareOut', () => {
  it('rounds the total once and gives the left-over units to the largest remainders', () => {
    expect(shareOut([1000.5, 1000.5, 999], 3000)).toEqual({ parts: [1001, 1000, 999], total: 3000 })
  })

  it('handles credits (negative parts)', () => {
    const r = shareOut([-500.4, 1000.7, 300.7], 801)
    expect(r.parts.reduce((n, x) => n + x, 0)).toBe(r.total)
    r.parts.forEach((p, i) => expect(Math.abs(p - [-500.4, 1000.7, 300.7][i]!)).toBeLessThan(1))
  })

  it('leaves a visible gap when the parts are not reconciled with the total', () => {
    expect(shareOut([100.4, 200.4], 500)).toEqual({ parts: [100, 200], total: 500 })
  })

  it('formats the parts and total in every view', () => {
    const fx = { currency: 'NGN', rate: 2, estimated: true }
    const parts = ['10.005', '10.005', '9.99']
    expect(formatCostParts(parts, '30', null, 'local').total).toBe('$30.00')
    expect(formatCostParts(parts, '30', fx, 'usd').parts).toEqual(['$10.01', '$10.00', '$9.99'])
    expect(formatCostParts(parts, '30', fx, 'both').total).toBe('$30.00 · ≈₦60.00')
  })
})
