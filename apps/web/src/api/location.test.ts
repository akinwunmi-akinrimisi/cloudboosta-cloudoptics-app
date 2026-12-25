// PRD v2 LOC and 6a (ADR-035): the captures written by apps/api/tests/test_location.py
// (location.datamap.json, location.planner.json) parse as the types the page declares, field for
// field, and the demo answers with exactly the same shape and the API's own words.
import { describe, expect, it } from 'vitest'

import dataMap from './__fixtures__/location.datamap.json'
import planner from './__fixtures__/location.planner.json'
import { mismatch, type Shape } from './captureShape'
import { DEMO_NOTICE, DEMO_RULES, demoDataMap, demoPlanner } from './demoLocation'
import { SHOWN_OR_NULL } from './deployShapes'

const PLACE: Shape = {
  code: 'string',
  name: 'string',
  country: 'string',
  kind: { oneOf: ['region', 'local_zone'] },
  parent: 'string|null',
}
const DATA_MAP: Shape = {
  notice: 'string',
  firstDay: 'string|null',
  lastDay: 'string|null',
  inside: 'number',
  outside: 'number',
  couldntTell: 'number',
  rows: [
    {
      accountId: 'string',
      service: 'string',
      kind: { oneOf: ['storage', 'database'] },
      regionId: 'string|null',
      place: { either: ['null', PLACE] },
      where: { oneOf: ['inside', 'outside', 'couldnt_tell'] },
      firstDay: 'string',
      lastDay: 'string',
      billRows: 'number',
      usageTypes: ['string'],
      resources: 'number|null',
      resourceIds: ['string'],
    },
  ],
  rules: [{ key: 'string', title: 'string', publisher: 'string', reviewed: 'boolean', url: 'string|null', readOn: 'string|null', says: 'string|null' }],
}
const PLANNER: Shape = {
  basis: 'string',
  firstDay: 'string|null',
  lastDay: 'string|null',
  locations: [
    {
      place: PLACE,
      why: 'string',
      now: SHOWN_OR_NULL,
      estimated: SHOWN_OR_NULL,
      difference: SHOWN_OR_NULL,
      couldntPrice: SHOWN_OR_NULL,
      pricedLines: 'number',
      couldntPriceLines: 'number',
    },
  ],
  services: [
    {
      family: 'string',
      label: 'string',
      cells: [{ location: 'string', status: { oneOf: ['here', 'parent', 'no', 'couldnt_check'] }, text: 'string', note: 'string' }],
    },
  ],
  lines: [
    {
      accountId: 'string',
      service: 'string',
      usageType: 'string',
      regionId: 'string',
      quantity: 'string|null',
      now: SHOWN_OR_NULL,
      estimates: [{ location: 'string', amount: SHOWN_OR_NULL, reason: 'string|null', pricedIn: 'string|null' }],
    },
  ],
  notCompared: SHOWN_OR_NULL,
  notComparedLines: 'number',
  globalCost: SHOWN_OR_NULL,
  globalLines: 'number',
  pricesAsked: 'boolean',
}

describe('6a-LOC captures', () => {
  it('LOC-AC2 LOC-AC3: the data-map capture parses as DataMap; a number for a decimal fails', () => {
    expect(mismatch(dataMap, DATA_MAP)).toBeNull()
    expect(dataMap.rows.length).toBeGreaterThan(0)
    expect(mismatch({ ...dataMap, rows: [{ ...dataMap.rows[0]!, resources: '1' }] }, DATA_MAP)).toMatch(/resources/)
  })

  it('6a-2: the planner capture parses as RegionPlanner, money as ShownMoney decimal strings', () => {
    expect(mismatch(planner, PLANNER)).toBeNull()
    const money = planner.locations[0]!.estimated!
    expect(money.currency).toBe('NGN')
    expect(money.amount).toMatch(/^-?\d+\.\d{2}$/)
    const asNumber = { ...planner, locations: [{ ...planner.locations[0]!, estimated: { ...money, amount: 1 } }] }
    expect(mismatch(asNumber, PLANNER)).toMatch(/locations\[0\]\.estimated/)
  })

  it("LOC-AC3: the demo's notice and rule texts are the API's own, word for word", () => {
    expect(DEMO_NOTICE).toBe(dataMap.notice)
    expect(DEMO_RULES).toEqual(dataMap.rules)
    expect(dataMap.rules.filter((r) => !r.reviewed).every((r) => r.url === null && r.says === null)).toBe(true)
  })

  it('6a-LOC demo: the demo answers have exactly the API shapes and words', () => {
    const map = demoDataMap('111122223333', '2026-12-25')
    expect(mismatch(map, DATA_MAP)).toBeNull()
    const plan = demoPlanner('111122223333', 'NGN', '1500.000000', '2026-12-25')
    expect(mismatch(plan, PLANNER)).toBeNull()
    expect(plan.basis).toBe(planner.basis)
    const words = (p: typeof planner | typeof plan) => p.locations.map((l) => [l.place, l.why])
    expect(words(plan)).toEqual(words(planner))
    // Each status word and source the demo uses is one the API sends.
    const cells = new Set(planner.services.flatMap((s) => s.cells.map((c) => `${c.status}|${c.text}`)))
    for (const c of plan.services.flatMap((s) => s.cells)) {
      if (cells.has(`${c.status}|${c.text}`) === false) expect(['parent|Runs in Africa (Cape Town)']).toContain(`${c.status}|${c.text}`)
    }
    // Couldn't price is never an amount of 0.
    for (const e of plan.lines.flatMap((l) => l.estimates)) expect(e.amount === null).toBe(e.reason !== null)
  })
})
