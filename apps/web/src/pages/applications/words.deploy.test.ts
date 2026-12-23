// Standard S45: customer words are in words.ts, and a short list of words never reaches a customer
// screen. `npm run size` repeats the check on the built JavaScript (scripts/check-bundle-size.mjs).
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, it } from 'vitest'

import { BANNED, bannedIn } from '../../../scripts/check-bundle-size.mjs'
import {
  DEPLOY,
  EXTRA_QUESTIONS,
  HOW,
  OPT_IN,
  TUNE,
  busyWords,
  paybackText,
  savingText,
} from './words'
import { rangeTable } from '../../api/deploy'

const SOURCE = readFileSync(join(import.meta.dirname, 'words.ts'), 'utf8')

describe('customer words', () => {
  it('no banned word in words.ts', () => {
    expect(bannedIn(SOURCE)).toEqual([])
  })

  it('the banned list is the plan list, and the scan catches each', () => {
    expect(BANNED.map((b) => b.name)).toEqual(['FinOps', 'topology', 'allocation key', 'showback', 'Monte Carlo', 'P50'])
    expect(bannedIn('a FinOps b').map((b) => b.name)).toEqual(['FinOps'])
    expect(bannedIn('Topology and SHOWBACK').map((b) => b.name)).toEqual(['topology', 'showback'])
    expect(bannedIn('the Allocation  Key').map((b) => b.name)).toEqual(['allocation key'])
    expect(bannedIn('run a monte carlo').map((b) => b.name)).toEqual(['Monte Carlo'])
    expect(bannedIn('the P50 column').map((b) => b.name)).toEqual(['P50'])
    // A property name in minified code is not customer text.
    expect(bannedIn('a.p50+b.p50')).toEqual([])
  })

  it('the words the plan names are present exactly', () => {
    expect(DEPLOY.askToBuild).toBe('Ask Cloudboosta to build this')
    expect(DEPLOY.askToBuildNote).toBe('A separate paid project. Cloudoptics never changes anything in your account.')
    expect(DEPLOY.paused).toBe("Paused: this month's CloudWatch read limit is reached")
    expect(DEPLOY.beingChecked).toBe('Being checked by Cloudboosta')
    expect(DEPLOY.reviewed).toBe('Reviewed by Cloudboosta')
    expect(DEPLOY.advisory).toBe('Your team builds it from this plan')
    expect(DEPLOY.estimateDays).toBe('our estimate, engineer-days')
    expect(DEPLOY.couldntCheck).toBe("couldn't check")
    expect(DEPLOY.noPayback).toBe("doesn't pay back")
    expect([DEPLOY.low, DEPLOY.likely, DEPLOY.high]).toEqual(['low', 'likely', 'high'])
    expect(DEPLOY.dayRateNote).toBe('We use this only to show payback. There is no default.')
    expect(DEPLOY.moreQuestions).toBe('Moves that replace servers need question 5.')
    expect(EXTRA_QUESTIONS[0].legend).toBe('Can any running copy of this app be replaced at any moment without losing data?')
    expect(EXTRA_QUESTIONS[0].why).toBe(
      "Why we ask: Whether a server keeps data on its own disk or in memory can't be seen from settings or metrics. A wrong guess could lose data.",
    )
    expect(EXTRA_QUESTIONS[1].legend).toBe('Can users wait about a second on the first request after a quiet spell?')
    expect(EXTRA_QUESTIONS[1].why).toBe(
      'Why we ask: Some ways of running an app take up to a second to wake up after a quiet spell. No metric shows whether your users can wait.',
    )
  })

  it('every customer string in the objects passes the scan', () => {
    const strings: string[] = []
    const walk = (v: unknown) => {
      if (typeof v === 'string') strings.push(v)
      else if (typeof v === 'function') strings.push(String((v as (x: never) => string)('x' as never)))
      else if (v && typeof v === 'object') Object.values(v).forEach(walk)
    }
    ;[DEPLOY, HOW, OPT_IN, TUNE, EXTRA_QUESTIONS].forEach(walk)
    expect(strings.length).toBeGreaterThan(60)
    expect(bannedIn(strings.join('\n'))).toEqual([])
  })

  it('range words', () => {
    const t = rangeTable([{ p10: '40', p50: '70', p90: '95' }], null, 'usd')
    expect(savingText(t.rows[0]!)).toBe('likely $70.00, between $40.00 and $95.00 a month')
    const cost = rangeTable([{ p10: '-20', p50: '-12', p90: '-4' }], null, 'usd')
    expect(savingText(cost.rows[0]!)).toBe('costs $12.00 more a month (between $20.00 more and $4.00 more)')
    const mixed = rangeTable([{ p10: '-20', p50: '-12', p90: '5' }], null, 'usd')
    expect(savingText(mixed.rows[0]!)).toContain('a saving of $5.00')
    expect(paybackText({ p10: null, p50: null, p90: null })).toBe("doesn't pay back")
    expect(paybackText({ p10: '2', p50: '5', p90: null })).toContain("At the slow end it doesn't pay back")
    expect(paybackText({ p10: '2.2', p50: '5.1', p90: '9' })).toBe('Likely pays back in about 5.1 months (between 2.2 and 9 months).')
    expect(busyWords(0.34)).toBe('busy about a third of the time')
    expect(busyWords(0.97)).toBe('busy nearly all of the time')
  })
})
