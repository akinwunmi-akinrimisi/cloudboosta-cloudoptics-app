// PRD v2 LOC and 6a (ADR-035): the captures written by apps/api/tests/test_location.py
// (location.datamap.json, location.planner.json) parse as the types the page declares, field for
// field, and the demo answers with exactly the same shape and the API's own words.
import { describe, expect, it } from 'vitest'

import dataMap from './__fixtures__/location.datamap.json'
import planner from './__fixtures__/location.planner.json'
import { addDec, decText, parseDec } from '../lib/decimal'
import { mismatch, type Shape } from './captureShape'
import { DEMO_LINES, DEMO_NOTICE, DEMO_RULES, DEMO_TOTALS, demoDataMap, demoPlanner } from './demoLocation'
import { SHOWN_OR_NULL } from './deployShapes'

const PLACE: Shape = {
  code: 'string',
  name: 'string',
  country: 'string',
  kind: { oneOf: ['region', 'local_zone'] },
  parent: 'string|null',
  parentName: 'string|null',
}
const LINES_COST: Shape = { amount: SHOWN_OR_NULL, lines: 'number', unlistedLines: 'number' }
const DATA_MAP: Shape = {
  notice: 'string',
  firstDay: 'string|null',
  lastDay: 'string|null',
  inside: 'number',
  outside: 'number',
  couldntTell: 'number',
  groups: [
    {
      key: { oneOf: ['stores', 'logs_streams_recovery'] },
      label: 'string',
      rows: [
        {
          accountId: 'string',
          service: 'string',
          kind: { oneOf: ['storage', 'database', 'logs', 'stream', 'recovery'] },
          regionId: 'string|null',
          place: { either: ['null', PLACE] },
          where: { oneOf: ['inside', 'outside', 'couldnt_tell'] },
          flag: 'string',
          firstDay: 'string',
          lastDay: 'string',
          billRows: 'number',
          usageTypes: ['string'],
          resources: 'number|null',
          resourceIds: ['string'],
        },
      ],
    },
  ],
  rules: [{ key: 'string', title: 'string', publisher: 'string', reviewed: 'boolean', url: 'string|null', readOn: 'string|null', says: 'string|null' }],
}
const PLANNER: Shape = {
  notice: 'string',
  basis: 'string',
  firstDay: 'string|null',
  lastDay: 'string|null',
  locations: [
    {
      place: PLACE,
      why: 'string',
      whySources: [{ title: 'string', url: 'string', readOn: 'string' }],
      now: SHOWN_OR_NULL,
      estimated: SHOWN_OR_NULL,
      difference: SHOWN_OR_NULL,
      pricedLines: 'number',
      elsewhere: [{ place: PLACE, lines: 'number' }],
      couldntPrice: LINES_COST,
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
      unit: 'string|null',
      now: SHOWN_OR_NULL,
      estimates: [{ location: 'string', amount: SHOWN_OR_NULL, reason: 'string|null', pricedIn: 'string|null' }],
    },
  ],
  notCompared: LINES_COST,
  noRegion: LINES_COST,
  prices: { status: { oneOf: ['none', 'asked', 'waiting', 'cooling_down', 'not_asked'] }, text: 'string|null' },
}

describe('6a-LOC captures', () => {
  it('LOC-AC2 LOC-AC3: the data-map capture parses as DataMap; a number for a decimal fails', () => {
    expect(mismatch(dataMap, DATA_MAP)).toBeNull()
    const [stores] = dataMap.groups
    expect(stores!.rows.length).toBeGreaterThan(0)
    const broken = { ...dataMap, groups: [{ ...stores!, rows: [{ ...stores!.rows[0]!, resources: '1' }] }] }
    expect(mismatch(broken, DATA_MAP)).toMatch(/resources/)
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
    expect(DEMO_NOTICE).toBe(planner.notice)
    expect(DEMO_RULES).toEqual(dataMap.rules)
    expect(dataMap.rules.filter((r) => !r.reviewed).every((r) => r.url === null && r.says === null)).toBe(true)
  })

  it('6a-LOC demo: the demo answers have exactly the API shapes and words', () => {
    const map = demoDataMap('111122223333', '2026-12-25')
    expect(mismatch(map, DATA_MAP)).toBeNull()
    const plan = demoPlanner('111122223333', 'NGN', '1500.000000', '2026-12-25')
    expect(mismatch(plan, PLANNER)).toBeNull()
    expect(plan.basis).toBe(planner.basis)
    const words = (p: typeof planner | typeof plan) => p.locations.map((l) => [l.place, l.why, l.whySources])
    expect(words(plan)).toEqual(words(planner))
    // The flags and group labels are the API's words.
    const flags = new Set(dataMap.groups.flatMap((g) => g.rows.map((r) => r.flag)))
    for (const r of map.groups.flatMap((g) => g.rows)) expect(flags).toContain(r.flag)
    expect(map.groups.map((g) => [g.key, g.label])).toEqual(dataMap.groups.map((g) => [g.key, g.label]))
    // Each status word and source the demo uses is one the API sends.
    const cells = new Set(planner.services.flatMap((s) => s.cells.map((c) => `${c.status}|${c.text}`)))
    for (const c of plan.services.flatMap((s) => s.cells)) {
      if (cells.has(`${c.status}|${c.text}`) === false) expect(['parent|Runs in Africa (Cape Town)']).toContain(`${c.status}|${c.text}`)
    }
    // Couldn't price is never an amount of 0.
    for (const e of plan.lines.flatMap((l) => l.estimates)) expect(e.amount === null).toBe(e.reason !== null)
  })

  it("6a-2 demo: the written-out totals are its lines' sums, and the difference adds up as shown", () => {
    const sum = (values: string[]) => decText(values.reduce((t, v) => addDec(t, parseDec(v)), parseDec('0')))
    const isUsd = (v: string) => /^\d/.test(v)
    ;['af-south-1', 'af-south-1-los-1', 'eu-west-1'].forEach((code, i) => {
      const priced = DEMO_LINES.filter((l) => isUsd(l[4 + i]!))
      const left = DEMO_LINES.filter((l) => !isUsd(l[4 + i]!))
      const t = DEMO_TOTALS[code]!
      expect(parseDec(t.now)).toEqual(parseDec(sum(priced.map((l) => l[3]))))
      expect(parseDec(t.there)).toEqual(parseDec(sum(priced.map((l) => l[4 + i]!))))
      expect(t.couldnt === null ? null : parseDec(t.couldnt)).toEqual(left.length ? parseDec(sum(left.map((l) => l[3]))) : null)
    })
    const plan = demoPlanner('111122223333', 'NGN', '1537.125', '2026-12-25')
    for (const l of plan.locations) {
      const back = addDec(parseDec(l.estimated!.amount), parseDec(`-${l.now!.amount}`))
      expect(decText(back)).toBe(l.difference!.amount)
    }
    expect(plan.locations[1]!.elsewhere).toEqual([{ place: plan.locations[0]!.place, lines: 2 }])
  })
})
