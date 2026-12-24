// The Task 27 captures of PR #192, written by its API tests (apps/api/tests/test_deploy_routes_read.py
// and test_deploy_review.py), and PR #193's drift capture: each parses as the type the screens
// declare, field for field.
//   - src/api/__fixtures__/deploy.moves.json, deploy.options.json, deploy.optiondetail.json,
//     deploy.breakeven.json, deploy.report.json and deploy.reviews.json (the queue and one review)
//   - deploy.drift.json (#193, on main as edff80c)
// TODO(#199): deploy.buildrequest.json and the staff build-request list once Task 28 lands.
// (A comment, not a test: nothing to cite yet.)
import { describe, expect, it } from 'vitest'

import breakEven from './__fixtures__/deploy.breakeven.json'
import drift from './__fixtures__/deploy.drift.json'
import moves from './__fixtures__/deploy.moves.json'
import optionDetail from './__fixtures__/deploy.optiondetail.json'
import options from './__fixtures__/deploy.options.json'
import report from './__fixtures__/deploy.report.json'
import reviews from './__fixtures__/deploy.reviews.json'
import { mismatch } from './captureShape'
import { BREAK_EVEN, DRIFT, MOVES, OPTION_DETAIL, OPTIONS, REPORT, REVIEW_DETAIL, REVIEW_SUMMARY } from './deployShapes'

describe("#192's captures", () => {
  it('captures parse as the declared types: moves, options, option detail, break-even, report, reviews', () => {
    expect(mismatch(moves, MOVES)).toBeNull()
    expect(mismatch(options, OPTIONS)).toBeNull()
    expect(mismatch(optionDetail, OPTION_DETAIL)).toBeNull()
    expect(mismatch(breakEven, BREAK_EVEN)).toBeNull()
    expect(mismatch(report, REPORT)).toBeNull()
    expect(mismatch(reviews, { list: [REVIEW_SUMMARY], detail: REVIEW_DETAIL })).toBeNull()
  })

  it("#193's drift capture parses as DriftView: the plan item id, a state, a date and a decimal string", () => {
    expect(mismatch(drift, DRIFT)).toBeNull()
    expect(mismatch({ workloads: [{ ...drift.workloads[0]!, marginPct: 12 }] }, DRIFT)).toMatch(/marginPct/)
  })

  it('a report whose summary fell back to template text has no model id (null), and still parses', () => {
    expect(mismatch({ ...report, modelId: null }, REPORT)).toBeNull()
  })

  it('the checker catches the shapes the screens once guessed', () => {
    // A legend of sentences, or couldn't-see rows inside the sections, is not the API's.
    expect(mismatch({ ...report, legend: 'web service 1 is shop-web.' }, REPORT)).toMatch(/legend: not an array/)
    expect(mismatch({ ...report, legend: ['web service 1 is shop-web.'] }, REPORT)).toMatch(/legend\[0\]: not an object/)
    expect(mismatch({ ...report, narrativeSource: { summary: 'model' } }, REPORT)).toMatch(/narrativeSource\.summary/)
    expect(mismatch({ ...options, workloads: [{ ...options.workloads[0]!, options: [{ ...options.workloads[0]!.options[0]!, review: 'maybe' }] }] }, OPTIONS)).toMatch(/review/)
  })

  it("the report's own rows: couldn't-see keys are the stable ADR-024 section 11 keys, and a legend name is one name", () => {
    expect(report.couldntSee.map((r) => r.key)).toEqual(['scaling_settings', 'workloads_over_limit', 'lambda_config', 'request_limits'])
    expect(report.sections.couldntSee.split('\n')).toEqual(report.couldntSee.map((r) => r.item))
    expect(report.legend).toEqual([{ label: 'worker 1', name: 'checkout. v2 (blue)' }])
  })
})
