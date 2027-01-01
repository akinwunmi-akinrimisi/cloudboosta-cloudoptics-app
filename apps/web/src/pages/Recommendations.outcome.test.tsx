import { cleanup, render } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import type { Recommendation } from '../api/types'
import words from '../lib/check-words.json'
import { checkSaid, notVerifiedSaid } from '../lib/checkWords'
import { Outcome } from './Recommendations'

// Review of #235, round 3 (N-r3-1): the page says what the verification saw in the API's words
// (check-words.json, kept equal to the API's by apps/api/tests/test_bill_rules_4c2.py), with the
// Region for R19 under Kinesis On-demand Advantage, where the bill cannot show a deletion.

// Round 6: true in the bill month that bills Advantage and in the month after, which carries it.
const ADVANTAGE =
  'This account was billed for Kinesis in eu-west-1 under On-demand Advantage this bill month or the month before. On-demand Advantage has no per-stream charge, so the bill cannot show whether the stream was deleted.'

function rec(status: Recommendation['status'], check: string, outcome = 'not_implemented'): Recommendation {
  return {
    id: 'r1',
    ruleId: 'R19_idle_kinesis_stream',
    provider: 'aws',
    accountId: '111111111111',
    regionId: 'eu-west-1',
    status,
    savingsUsdMonth: 29.2,
    doneAt: '2026-10-01T07:00:00Z',
    verification: { check, outcome, checkedAt: '2026-10-06T12:00:00Z' },
  } as Recommendation
}

const usd = (amount: number) => `USD ${amount}`
const shown = (r: Recommendation) => render(<Outcome rec={r} money={usd} />).container.textContent ?? ''

afterEach(cleanup)

describe('what the verification saw, in the API words', () => {
  it('has words for every code, and a not-verified reason only for a code with words', () => {
    for (const [code, text] of Object.entries(words.said)) expect(text, code).toMatch(/^[A-Z].*\.$/)
    for (const code of Object.keys(words.notVerified)) expect(Object.keys(words.said)).toContain(code)
    expect(checkSaid('kinesis_on_demand_advantage', 'af-south-1')).toBe(ADVANTAGE.replace('eu-west-1', 'af-south-1'))
    expect(checkSaid('no_such_code', 'eu-west-1')).toBeNull()
    expect(notVerifiedSaid('unchanged', 'eu-west-1')).toBeNull()
  })

  it('marked done under On-demand Advantage: why it cannot be verified yet, with the Region', () => {
    expect(shown(rec('done', 'kinesis_on_demand_advantage'))).toContain(ADVANTAGE)
  })

  it('not verified under On-demand Advantage: the reason, not "the scans do not show the change"', () => {
    const text = shown(rec('not_verified', 'kinesis_on_demand_advantage'))
    expect(text).toBe(words.notVerified.kinesis_on_demand_advantage.replace('{region}', 'eu-west-1'))
    expect(text).toContain(ADVANTAGE)
    expect(shown(rec('not_verified', 'unchanged'))).toContain('72 hours later the scans still do not show the change')
  })

  it('not verified under a changed rule: that it cannot be confirmed and when it ends (review of #269, round 1: S1)', () => {
    const text = shown(rec('not_verified', 'rule_changed'))
    expect(text).toBe(words.notVerified.rule_changed)
    expect(text).toContain('10 days')
    expect(text).not.toContain('verified as soon as a scan sees it')
    expect(shown(rec('done', 'rule_changed'))).toContain(words.said.rule_changed)
  })

  it('verified from the bill: the check words, not its code', () => {
    const text = shown(rec('verified', 'kinesis_stream_not_billed', 'implemented'))
    expect(text).toContain('The bill shows no hours for the stream on two full days.')
    expect(text).not.toContain('kinesis_stream_not_billed')
  })
})
