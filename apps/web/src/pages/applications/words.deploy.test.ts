// Standard S45: customer words are in words.ts, and a short list of words never reaches a customer
// screen. `npm run size` repeats the check on the built JavaScript (scripts/check-bundle-size.mjs).
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, it } from 'vitest'

import { BANNED, bannedIn } from '../../../scripts/check-bundle-size.mjs'
import { DEPLOY, EXTRA_QUESTIONS, HOW, OPT_IN, TUNE, busyWords, paybackText, savingText } from './words'
import { CHART, DETAIL, OTHER, REPORT, VETO_OUTCOME, WORDING, plainWording, trafficTimes } from './screenWords'
import { BUILD_STATUS, JUDGE_STATUS, REVIEW_STATUS, STAFF } from '../staff/words'
import { rangeTable } from '../../api/deploy'

// The screen words and the staff link names live in their own files (bundle headroom): one scan.
const SOURCE = ['words.ts', 'screenWords.ts'].map((f) => readFileSync(join(import.meta.dirname, f), 'utf8')).join('\n')
const STAFF_SOURCE = ['words.ts', 'navWords.ts'].map((f) => readFileSync(join(import.meta.dirname, '..', 'staff', f), 'utf8')).join('\n')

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
    const t = rangeTable([{ p10: '40', p50: '70', p90: '95' }], null, 'USD')
    expect(savingText(t.rows[0]!)).toBe('likely $70.00, between $40.00 and $95.00 a month')
    const cost = rangeTable([{ p10: '-20', p50: '-12', p90: '-4' }], null, 'USD')
    expect(savingText(cost.rows[0]!)).toBe('costs $12.00 more a month (between $20.00 more and $4.00 more)')
    const mixed = rangeTable([{ p10: '-20', p50: '-12', p90: '5' }], null, 'USD')
    expect(savingText(mixed.rows[0]!)).toContain('a saving of $5.00')
    expect(paybackText({ p10: null, p50: null, p90: null })).toBe("doesn't pay back")
    expect(paybackText({ p10: '2', p50: '5', p90: null })).toContain("At the slow end it doesn't pay back")
    expect(paybackText({ p10: '2.2', p50: '5.1', p90: '9' })).toBe('Likely pays back in about 5.1 months (between 2.2 and 9 months).')
    expect(busyWords(0.34)).toBe('busy about a third of the time')
    expect(busyWords(0.97)).toBe('busy nearly all of the time')
  })
})

// PR 10b (plan Tasks 33-35): the new screens' words, the exact lines the plan names, and the scan.
describe('PR 10b words', () => {
  it('the lines the plan names are exact', () => {
    expect(DETAIL.notComputed).toBe('Break-even not worked out for this option in this report')
    expect(CHART.vetoed('a task would need more than the largest Fargate size')).toBe(
      'not possible at this traffic: a task would need more than the largest Fargate size',
    )
    expect(CHART.today).toBe('your traffic today')
    expect(OTHER.knownTitle).toBe('Other AWS options we know about')
    expect(OTHER.trafficChanged).toBe('Traffic changed')
    expect(REPORT.wordingClaude).toBe('Wording drafted by Claude from our figures')
    expect(REPORT.wordingPlain).toBe('Plain wording')
    expect(REPORT.print).toBe('Print or save as PDF')
    expect(REPORT.seeDiagram).toBe('See the diagram')
    expect(REPORT.howToSeeMore).toBe('How to let us see more')
    expect(REPORT.simulated(2000)).toBe('2,000 simulated months per option')
    expect(WORDING.title).toBe('Report wording by Claude')
    expect(WORDING.realNames).toBe('Send real resource names to Claude')
    expect(WORDING.realNamesNote).toBe("Names are replaced by labels such as 'web service' unless you turn this on. Anthropic (US) processes the text.")
    expect(STAFF.audit).toBe("Each view is recorded in that workspace's audit log.")
    expect(STAFF.priceFailed).toBe('Price check failed')
    expect(JUDGE_STATUS.not_yet_passed).toBe('not yet passed')
    // The coordinator's lines for the Task 27 API (PR #192): no report yet, and a refused decision.
    expect(REPORT.notYet).toBe('Not available yet')
    // A recommendation Cloudboosta's review turned down (PR #192's fix round).
    expect(DEPLOY.notRecommended).toBe("Not recommended after Cloudboosta's review")
    // The page reads the review again on a 409, so nobody needs to reload it.
    expect(STAFF.conflict).toBe('This recommendation changed or was already decided. The page now shows its latest state.')
    expect(STAFF.conflict).not.toMatch(/reload/i)
    // A decision reaches the customer with their next report (true before and after the follow-up
    // PR in which a rejection queues one too), never "now".
    expect(STAFF.approved).toBe('Approved. The customer sees this once their report updates.')
    expect(STAFF.rejected).toBe('Rejected. The customer sees this once their report updates.')
    // No one recorded as deciding: the line leaves out "by".
    expect(STAFF.decided('Approved', 'reviewer@example.com', '17 Dec 2026')).toBe('Approved by reviewer@example.com on 17 Dec 2026.')
    expect(STAFF.decided('Approved', null, '17 Dec 2026')).toBe('Approved on 17 Dec 2026.')
  })

  it('every new string passes the scan', () => {
    expect(bannedIn(STAFF_SOURCE)).toEqual([])
    const strings: string[] = []
    const walk = (v: unknown) => {
      if (typeof v === 'string') strings.push(v)
      else if (typeof v === 'function') strings.push(String((v as (...x: never[]) => string)(...([3, 2, 1, 4] as never[]))))
      else if (v && typeof v === 'object') Object.values(v).forEach(walk)
    }
    ;[OTHER, DETAIL, VETO_OUTCOME, CHART, REPORT, WORDING, STAFF, REVIEW_STATUS, BUILD_STATUS, JUDGE_STATUS].forEach(walk)
    expect(strings.length).toBeGreaterThan(150)
    expect(bannedIn(strings.join('\n'))).toEqual([])
    // Only a recommendation under review says Cloudboosta is checking it (PR #193): a page that
    // can't tell why an option is missing (a 404, a rejected option) doesn't say so.
    const checking = /Cloudboosta is (still )?checking|being checked by Cloudboosta/i
    strings.length = 0
    ;[DEPLOY, TUNE, OTHER, DETAIL, VETO_OUTCOME, CHART, REPORT, WORDING].forEach(walk)
    expect(strings.filter((s) => checking.test(s))).toEqual([DEPLOY.beingChecked])
  })

  it('traffic in words', () => {
    expect(trafficTimes(1)).toBe("today's traffic")
    // Rounded first: a level that reads 1 is today's traffic, never "1 times" (review, optional).
    expect(trafficTimes(0.996)).toBe("today's traffic")
    expect(trafficTimes(1.04)).toBe("today's traffic")
    expect(trafficTimes(1.06)).toBe("1.1 times today's traffic")
    expect(trafficTimes(2.4371)).toBe("2.4 times today's traffic")
    expect(trafficTimes(0.0512)).toBe("0.05 times today's traffic")
    // A tiny level is not shown as none, and none is none.
    expect(trafficTimes(0.0004)).toBe("under 0.01 times today's traffic")
    expect(trafficTimes(0.0049)).toBe("under 0.01 times today's traffic")
    expect(trafficTimes(0.005)).toBe("0.01 times today's traffic")
    expect(trafficTimes(0)).toBe("0 times today's traffic")
    expect(trafficTimes(12.3)).toBe("12 times today's traffic")
  })

  it('the wording is shown without the ids the checker reads', () => {
    expect(plainWording('Fargate likely saves $70.00 a month [F-cost-1] [P-x-M24].')).toBe('Fargate likely saves $70.00 a month.')
    expect(plainWording('The [[web service 1]] runs all day [F-a], [F-b].')).toBe('The web service 1 runs all day.')
  })
})
