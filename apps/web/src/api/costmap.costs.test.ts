import { describe, expect, it } from 'vitest'

import capturedAppCosts from './__fixtures__/costmap-application-costs.json'
import capturedCosts from './__fixtures__/costmap-costs.json'
import capturedSplit from './__fixtures__/costmap-split-data.json'
import {
  costFx,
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
  totalShown: true,
  summary: true,
  notInApplicationShown: true,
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
  costShown: true,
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
  nodeCostShown: true,
  allocatedShown: true,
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
      for (const a of e.applications)
        expect(sorted(a)).toEqual(['costShown', 'costUsd', 'groupId', 'sharedInShown', 'sharedInUsd'])
      for (const d of e.dataTransferNotTied) expect(sorted(d)).toEqual(['accountId', 'costShown', 'costUsd', 'region'])
      for (const n of e.notTied) expect(sorted(n)).toEqual(['category', 'costShown', 'costUsd'])
      expect(sorted(e.costedNotDiscovered!)).toEqual(['byService', 'count', 'top', 'totalShown', 'totalUsd'])
      for (const t of e.costedNotDiscovered!.top)
        expect(sorted(t)).toEqual(['accountId', 'costShown', 'costUsd', 'label', 'large', 'region', 'resourceId', 'service'])
      expect(sorted(e.split)).toEqual(['containersSince', 'networkingSince', 'state'])
      // Money comes as decimal strings, never floats.
      expect(typeof e.totalUsd).toBe('string')
    }

    const app = capturedAppCosts as unknown as ApplicationCosts
    expect(sorted(app)).toEqual(APP)
    expect(app.lines.length).toBeGreaterThan(0)
    for (const l of app.lines) {
      expect(sorted(l)).toEqual(LINE)
      for (const c of l.children) expect(sorted(c)).toEqual(['costShown', 'costUsd', 'kind', 'name', 'nodeId'])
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

  it('keeps the period rate for words only, and USD without one', () => {
    const fx = costFx({ currency: 'NGN', rate: '1612.5', estimated: false, basis: 'official' })
    expect(fx).toEqual({ currency: 'NGN', rate: 1612.5, estimated: false })
    expect(costFx({ currency: 'USD', rate: '1', estimated: false, basis: 'official' })).toBeNull()
    expect(costFx(null)).toBeNull()
  })

  it('carries every amount as the server converted it, the summary adding up to its total (B1)', () => {
    const [entry] = capturedCosts as unknown as MapCosts[]
    const cents = (s: { amount: string }) => Math.round(Number(s.amount) * 100)
    expect(entry!.summary!.map((p) => p.key)).toEqual(expect.arrayContaining(['applications', 'not-found']))
    expect(entry!.summary!.reduce((n, p) => n + cents(p.shown), 0)).toBe(cents(entry!.totalShown!))
    for (const a of entry!.applications) expect(a.costShown.currency).toBe('USD')
  })
})
