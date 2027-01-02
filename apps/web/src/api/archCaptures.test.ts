// Cost map 5b-MOVES PR A: the architecture moves captures parse as the type types.ts declares
// (ArchMovesView, ArchMoveCard), field for field. Written by the API's tests:
//   - src/api/__fixtures__/arch.moves.json: GET …/map/applications/{g}/architecture-moves on the
//     three-tier fixture account (apps/api/tests/test_arch_routes.py)
//   - src/api/__fixtures__/arch.card.priced.json: M7 priced from the Price List rows the price job
//     cached, read through the same route
//     (apps/api/tests/test_arch_routes.py::test_priced_moves_ignore_the_shared_group_and_wait_for_other_apps)
import { describe, expect, it } from 'vitest'

import pricedCard from './__fixtures__/arch.card.priced.json'
import moves from './__fixtures__/arch.moves.json'
import { mismatch, type Shape } from './captureShape'
import { PILLAR, SHOWN_OR_NULL, SOURCE, WA } from './deployShapes'
import type { ArchMoveCard, ArchMovesView } from './types'

const MONEY: Shape = {
  either: [
    'null',
    {
      direction: { oneOf: ['saves', 'costs_more'] },
      lowUsd: 'string|null',
      lowShown: SHOWN_OR_NULL,
      highUsd: 'string',
      highShown: SHOWN_OR_NULL,
      basis: { oneOf: ['recommendation', 'bill', 'price_list', 'bill_and_price_list'] },
    },
  ],
}
const PRICE: Shape = { name: 'string', sku: 'string', priceUsd: 'string', unit: 'string', version: 'string', publicationDate: 'string' }
export const ARCH_CARD: Shape = {
  moveId: 'string',
  title: 'string',
  status: { oneOf: ['recommended', 'needs_answers', 'couldnt_check'] },
  reason: 'string|null',
  subject: [{ nodeId: 'string', kind: 'string', label: 'string' }],
  money: MONEY,
  counted: 'boolean',
  confidence: { oneOf: ['low', 'medium', 'high'] },
  notes: ['string'],
  assumptions: ['string'],
  formula: 'string',
  prices: [PRICE],
  recommendationId: 'string|null',
  ruleId: 'string|null',
  pillars: [PILLAR],
  waIds: [WA],
  steps: ['string'],
  iac: 'string|null',
  rollback: 'string',
  sources: [SOURCE],
}
export const ARCH_MOVES: Shape = {
  groupId: 'string',
  snapshotId: 'string|null',
  state: { oneOf: ['ready', 'no_costs'] },
  archVersion: 'string',
  order: ['string'],
  deferred: ['string'],
  periodDays: 'number|null',
  pricesPending: 'boolean',
  notes: ['string'],
  cards: [ARCH_CARD],
  totals: {
    savesLowUsd: 'string',
    savesLowShown: SHOWN_OR_NULL,
    savesHighUsd: 'string',
    savesHighShown: SHOWN_OR_NULL,
    costsMoreUsd: 'string',
    costsMoreShown: SHOWN_OR_NULL,
  },
}

describe('5b-MOVES captures', () => {
  it('the route capture parses as ArchMovesView, and the priced card as ArchMoveCard', () => {
    expect(mismatch(moves, ARCH_MOVES)).toBeNull()
    expect(mismatch(pricedCard, ARCH_CARD)).toBeNull()
    // Read as the declared types: the fields the screens will use are there.
    const view = moves as unknown as ArchMovesView
    const card = pricedCard as unknown as ArchMoveCard
    expect(view.deferred).toEqual([])
    expect(card.prices.map((p) => p.sku)).toHaveLength(3)
    expect(card.money?.direction).toBe('saves')
    expect(card.moveId).toBe('M7')
  })

  it('the capture covers each status the route sent and money in both forms', () => {
    const statuses = new Set(moves.cards.map((c) => c.status))
    expect(statuses).toEqual(new Set(['recommended', 'couldnt_check']))
    const ranged = moves.cards.find((c) => c.money !== null && c.money.lowUsd !== c.money.highUsd)
    expect(ranged?.moveId).toBe('M1')
  })

  it('the checker catches shapes the screens might guess', () => {
    const [first] = moves.cards
    expect(mismatch({ ...moves, cards: [{ ...first!, status: 'blocked' }] }, ARCH_MOVES)).toMatch(/status/)
    expect(mismatch({ ...pricedCard, rollback: ['undo'] }, ARCH_CARD)).toMatch(/rollback/)
    expect(mismatch({ ...pricedCard, money: { ...pricedCard.money, lowUsd: 33.46 } }, ARCH_CARD)).toMatch(/money/)
    expect(mismatch({ ...moves, periodDays: '29' }, ARCH_MOVES)).toMatch(/periodDays/)
  })
})
