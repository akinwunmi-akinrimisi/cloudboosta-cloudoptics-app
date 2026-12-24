// The Task 27 captures of PR #192, written by its API tests (apps/api/tests/test_deploy_routes_read.py
// and test_deploy_review.py), PR #193's drift capture and PR #199's build requests: each parses as
// the type the screens declare, field for field.
//   - src/api/__fixtures__/deploy.moves.json, deploy.options.json, deploy.optiondetail.json,
//     deploy.breakeven.json, deploy.report.json and deploy.reviews.json (the queue and one review)
//   - deploy.drift.json (#193, on main as edff80c)
//   - deploy.buildrequest.json and deploy.buildrequests.staff.json (#199, Task 28, on main as
//     0297a64; written by apps/api/tests/test_deploy_build_requests.py)
//   - deploy.options.payback.json (#204: the options with a day rate, so rows carry a payback;
//     written by test_deploy_routes_read.py::test_options_capture_with_payback)
import { afterEach, describe, expect, it, vi } from 'vitest'

import breakEven from './__fixtures__/deploy.breakeven.json'
import buildRequest from './__fixtures__/deploy.buildrequest.json'
import staffBuilds from './__fixtures__/deploy.buildrequests.staff.json'
import drift from './__fixtures__/deploy.drift.json'
import moves from './__fixtures__/deploy.moves.json'
import optionDetail from './__fixtures__/deploy.optiondetail.json'
import options from './__fixtures__/deploy.options.json'
import optionsPayback from './__fixtures__/deploy.options.payback.json'
import report from './__fixtures__/deploy.report.json'
import reviews from './__fixtures__/deploy.reviews.json'
import { mismatch } from './captureShape'
import { BREAK_EVEN, BUILD_REQUEST, DRIFT, MOVES, OPTION_DETAIL, OPTIONS, REPORT, REVIEW_DETAIL, REVIEW_SUMMARY, STAFF_BUILD_REQUEST } from './deployShapes'
import { HttpApi } from './http'

describe("#192's captures", () => {
  it('captures parse as the declared types: moves, options, option detail, break-even, report, reviews', () => {
    expect(mismatch(moves, MOVES)).toBeNull()
    expect(mismatch(options, OPTIONS)).toBeNull()
    expect(mismatch(optionsPayback, OPTIONS)).toBeNull()
    expect(mismatch(optionDetail, OPTION_DETAIL)).toBeNull()
    expect(mismatch(breakEven, BREAK_EVEN)).toBeNull()
    expect(mismatch(report, REPORT)).toBeNull()
    expect(mismatch(reviews, { list: [REVIEW_SUMMARY], detail: REVIEW_DETAIL })).toBeNull()
  })

  it("#193's drift capture parses as DriftView: the plan item id, a state, a date and a decimal string", () => {
    expect(mismatch(drift, DRIFT)).toBeNull()
    expect(mismatch({ workloads: [{ ...drift.workloads[0]!, marginPct: 12 }] }, DRIFT)).toMatch(/marginPct/)
  })

  it("#204's payback capture reaches the payback's own fields: P10, P50, P90 and the share that never pays back", () => {
    const paid = optionsPayback.workloads.flatMap((w) => w.options).filter((o) => o.payback !== null)
    expect(paid.map((o) => Object.keys(o.payback!).sort())).toContainEqual(['p10', 'p50', 'p90', 'shareNever'])
    // A share sent as a number, not the API's decimal string, fails at the payback itself.
    const wrong = {
      ...optionsPayback,
      workloads: optionsPayback.workloads.map((w) => ({
        ...w,
        options: w.options.map((o) => (o.payback === null ? o : { ...o, payback: { ...o.payback, shareNever: 0 } })),
      })),
    }
    expect(mismatch(wrong, OPTIONS)).toMatch(/\.payback: matches none/)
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

describe("#199's captures (Task 28)", () => {
  afterEach(() => vi.unstubAllGlobals())

  it("the customer's build request parses as BuildRequest (the 201 answer and the list), and the staff list as StaffBuildRequest", () => {
    expect(buildRequest.status).toBe(201)
    expect(mismatch(buildRequest.response, BUILD_REQUEST)).toBeNull()
    expect(mismatch(buildRequest.list, [BUILD_REQUEST])).toBeNull()
    expect(mismatch(staffBuilds, [STAFF_BUILD_REQUEST])).toBeNull()
  })

  it('HttpApi sends the captured request body and reads the captured answer', async () => {
    const sent: unknown[] = []
    vi.stubGlobal('fetch', async (_url: string, init: RequestInit) => {
      sent.push(JSON.parse(String(init.body)))
      return new Response(JSON.stringify(buildRequest.response), { status: buildRequest.status, headers: { 'content-type': 'application/json' } })
    })
    const made = await new HttpApi('/api').requestBuild('t', 'g', buildRequest.request.workloadId, buildRequest.request.itemId)
    expect(sent).toEqual([buildRequest.request])
    expect(made).toEqual(buildRequest.response)
  })

  it('the checker catches a drift in either shape: a title that can be null, a field gone or added, a new status', () => {
    const row = staffBuilds[0]!
    expect(mismatch([{ ...row, itemTitle: null }], [STAFF_BUILD_REQUEST])).toMatch(/itemTitle: null is not string/)
    const { requestedByEmail: _gone, ...noEmail } = row
    expect(mismatch([noEmail], [STAFF_BUILD_REQUEST])).toMatch(/requestedByEmail: missing/)
    expect(mismatch({ ...buildRequest.response, status: 'done' }, BUILD_REQUEST)).toMatch(/status: "done" is not one of/)
    expect(mismatch({ ...buildRequest.response, kind: 'option' }, BUILD_REQUEST)).toMatch(/kind: not in the declared type/)
  })
})
