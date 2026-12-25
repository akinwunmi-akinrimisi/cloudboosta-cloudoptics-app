// The Task 27 captures of PR #192, written by its API tests (apps/api/tests/test_deploy_routes_read.py
// and test_deploy_review.py), PR #193's drift capture and PR #199's build requests: each parses as
// the type the screens declare, field for field.
//   - src/api/__fixtures__/deploy.moves.json, deploy.options.json, deploy.optiondetail.json,
//     deploy.breakeven.json, deploy.report.json and deploy.reviews.json (the queue and one review)
//   - deploy.drift.json (#193, on main as edff80c)
//   - deploy.buildrequest.json and deploy.buildrequests.staff.json (#199, Task 28, on main as
//     0297a64; written by apps/api/tests/test_deploy_build_requests.py)
//   - deploy.options.withdrawn.json and deploy.buildrequest.staff.closed.json (3d-10c; written by
//     the same file): an option the drift check withdrew, and the email link's closed request
//   - deploy.options.payback.json (#204: the options with a day rate, so rows carry a payback;
//     written by test_deploy_routes_read.py::test_options_capture_with_payback)
import { afterEach, describe, expect, it, vi } from 'vitest'

import breakEven from './__fixtures__/deploy.breakeven.json'
import buildRequest from './__fixtures__/deploy.buildrequest.json'
import staffBuilds from './__fixtures__/deploy.buildrequests.staff.json'
import staffClosed from './__fixtures__/deploy.buildrequest.staff.closed.json'
import drift from './__fixtures__/deploy.drift.json'
import moves from './__fixtures__/deploy.moves.json'
import optionDetail from './__fixtures__/deploy.optiondetail.json'
import options from './__fixtures__/deploy.options.json'
import optionsPayback from './__fixtures__/deploy.options.payback.json'
import optionsWithdrawn from './__fixtures__/deploy.options.withdrawn.json'
import report from './__fixtures__/deploy.report.json'
import reviews from './__fixtures__/deploy.reviews.json'
import { WITHDRAWN_REASON, askable } from '../pages/applications/screenWords'
import { STAFF, emailLinkProblem } from '../pages/staff/words'
import { mismatch } from './captureShape'
import { BUILD_REQUEST_NOT_FOUND, adviceOff, buildRequestGone, type OptionRow, type OptionsView } from './deploy'
import { API_ERROR, BREAK_EVEN, BUILD_REQUEST, DRIFT, MOVES, OPTION_DETAIL, OPTIONS, REPORT, REVIEW_DETAIL, REVIEW_SUMMARY, STAFF_BUILD_REQUEST, httpError } from './deployShapes'
import { demoSetBuildStatus, demoStaffBuild, emptyStaffState } from './demoStaff'
import { HttpApi } from './http'
import { ApiError } from './types'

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

describe('3d-10c: the withdrawn reason, tied to the API', () => {
  const rows = (view: unknown) => (view as OptionsView).workloads.flatMap((w) => w.options) as OptionRow[]

  it('the capture of an option the daily drift check withdrew parses as OptionsView', () => {
    expect(mismatch(optionsWithdrawn, OPTIONS)).toBeNull()
  })

  it("askable reads the API's own rows: not the option the drift check withdrew; a recommended one and a listed one, yes", () => {
    // Fargate as the drift check leaves it (rank.TRAFFIC_CHANGED): still listed, with the API's reason.
    const withdrawn = rows(optionsWithdrawn).find((r) => r.itemId === 'ecs_fargate/x86_64')!
    expect(withdrawn.status).toBe('listed')
    // Should the API's words change, the capture changes with them and this says what they are now.
    expect(withdrawn.reason).toBe(WITHDRAWN_REASON)
    expect(askable(withdrawn)).toBe(false)
    // The same report's other listed option ("lower_ranked") can still be asked for.
    const listed = rows(optionsWithdrawn).find((r) => r.itemId === 'lambda_event/x86_64')!
    expect([listed.status, listed.reason === WITHDRAWN_REASON]).toEqual(['listed', false])
    expect(askable(listed)).toBe(true)
    // And the recommendation before the drift check withdrew it (deploy.options.json).
    const recommended = rows(options).find((r) => r.itemId === 'ecs_fargate/x86_64')!
    expect(recommended.status).toBe('recommended')
    expect(askable(recommended)).toBe(true)
  })
})

describe("3d-10c: the email link's request, read by id", () => {
  afterEach(() => vi.unstubAllGlobals())

  /** What a demo call refuses with: [status, the API's title], as the screens get it. */
  const refusal = (run: () => unknown) => {
    try {
      run()
    } catch (e) {
      return e instanceof ApiError ? [e.status, e.message] : e
    }
    return null
  }

  it('a closed request parses as StaffBuildRequest, the same shape as the list rows', () => {
    expect(mismatch(staffClosed.closed, STAFF_BUILD_REQUEST)).toBeNull()
    expect(staffClosed.closed.status).toBe('closed')
    // 0096: it went open, contacted, closed, so when it was contacted and closed and who closed it
    // are all set (the staff list capture's open row has them null).
    const { contactedAt, closedAt, closedByEmail } = staffClosed.closed
    expect([contactedAt, closedAt, closedByEmail].map((v) => typeof v)).toEqual(['string', 'string', 'string'])
    expect([staffBuilds[0]!.contactedAt, staffBuilds[0]!.closedAt, staffBuilds[0]!.closedByEmail]).toEqual([null, null, null])
  })

  it('HttpApi reads it from the staff route by id', async () => {
    const urls: string[] = []
    vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
      urls.push(`${init.method} ${url}`)
      return new Response(JSON.stringify(staffClosed.closed), { status: 200, headers: { 'content-type': 'application/json' } })
    })
    const got = await new HttpApi('/api').getStaffBuildRequest(staffClosed.closed.id)
    expect(urls).toEqual([`GET /api/v1/admin/costmap/build-requests/${staffClosed.closed.id}`])
    expect(got).toEqual(staffClosed.closed)
  })

  it("the API's 404 for a request that is gone and its 422 for a cut link each get a plain line; any other refusal, none", async () => {
    const gone = await httpError([staffClosed.notFound.status, staffClosed.notFound.body])
    expect(buildRequestGone(gone)).toBe(true)
    expect(emailLinkProblem(gone)).toBe(STAFF.emailGone)
    const cut = await httpError([staffClosed.badId.status, staffClosed.badId.body])
    expect(emailLinkProblem(cut)).toBe(STAFF.emailBadLink)
    // Deployment advice off is a 404 too, but not this one: StaffLayout gives the API's words.
    const off = await httpError(API_ERROR.adviceOff)
    expect(adviceOff(off)).toBe(true)
    expect(buildRequestGone(off)).toBe(false)
    expect(emailLinkProblem(off)).toBeNull()
  })

  it("the not-found title is the API's own words: the web's BUILD_REQUEST_NOT_FOUND is the capture's title, and the demo answers both staff routes with it", () => {
    // Should the API's words change, the capture changes with them and this says what they are now.
    expect(staffClosed.notFound.body.title).toBe(BUILD_REQUEST_NOT_FOUND)
    // The demo's 404 for an unknown id, on the read (GET) and on the status change (PATCH), is the
    // API's (review_routes raises BUILD_REQUEST_NOT_FOUND on both), not words of the web's own.
    const api = [staffClosed.notFound.status, staffClosed.notFound.body.title]
    expect(refusal(() => demoStaffBuild('br-9999', emptyStaffState()))).toEqual(api)
    expect(refusal(() => demoSetBuildStatus('br-9999', 'closed', emptyStaffState()))).toEqual(api)
  })

  it("3d-10d: a status change the API refuses (BUILD_MOVES) is its 409, in its own words; the demo refuses the same moves with the same answer", async () => {
    // The two refusals the API test makes: contacted again, and a closed request reopened.
    const contacted = staffClosed.alreadyContacted
    const closed = staffClosed.alreadyClosed
    expect([contacted.status, contacted.body.title]).toEqual([409, 'This request is already contacted.'])
    expect([closed.status, closed.body.title]).toEqual([409, 'This request is already closed.'])
    for (const answer of [contacted, closed]) {
      const e = await httpError([answer.status, answer.body])
      expect(e instanceof ApiError ? [e.status, e.message] : e).toEqual([answer.status, answer.body.title])
    }
    // The demo's br-0002 is contacted and br-0003 closed in the sample.
    const staff = emptyStaffState()
    expect(refusal(() => demoSetBuildStatus('br-0002', 'contacted', staff))).toEqual([contacted.status, contacted.body.title])
    expect(refusal(() => demoSetBuildStatus('br-0003', 'contacted', staff))).toEqual([closed.status, closed.body.title])
    expect(refusal(() => demoSetBuildStatus('br-0003', 'closed', staff))).toEqual([closed.status, closed.body.title])
    // Refused: nothing changed.
    expect(staff).toEqual(emptyStaffState())
    // The moves it allows still go through: open to contacted, contacted to closed.
    expect(refusal(() => demoSetBuildStatus('br-0001', 'contacted', staff))).toBeNull()
    expect(refusal(() => demoSetBuildStatus('br-0001', 'closed', staff))).toBeNull()
    expect(demoStaffBuild('br-0001', staff).status).toBe('closed')
  })
})
