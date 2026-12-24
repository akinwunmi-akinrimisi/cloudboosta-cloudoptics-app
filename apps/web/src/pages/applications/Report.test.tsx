import { readFileSync } from 'node:fs'
import { join } from 'node:path'

import { cleanup, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { CouldntSee, GroupDetail } from '../../api/costmap'
import { demoMoves, demoOptions, type DemoApp } from '../../api/demoDeploy'
import { breakEvenFor, reportFor } from '../../api/demoDeployScreens'
import capturedMoves from '../../api/__fixtures__/deploy.moves.json'
import capturedOptions from '../../api/__fixtures__/deploy.options.json'
import capturedReport from '../../api/__fixtures__/deploy.report.json'
import type { MovesView, OptionsView, ReportView } from '../../api/deploy'
import { API_ERROR, httpError } from '../../api/deployShapes'
import { ApiError } from '../../api/types'
import { COULDNT_SEE_LINK, DEPLOY, FIX_TEXT, deployProblem } from './words'
import { DETAIL, REPORT } from './screenWords'
import { DRIFT_REASON, detailFor, open, workspace } from './testing'

// Plan Task 34: the in-app report, in ADR-023 §10.6 order as built (X4), from the Task 27
// ReportView of PR #192: six text sections, the couldn't-see rows with their keys, the range line
// and the legend rows. The data is the demo's sample reports, and #192's capture
// (__fixtures__/deploy.report.json) for the report as the API sends it.

// The ADR-024 §11 rows as the application's couldn't-see lines (apps/api costmap/deploy_couldnt_see.py
// TEXT, read 24 Dec 2026), plus question 5's row (report/copy.py), in the API's order (review I7).
// The report's section is their item text, one per line.
const UPDATE = 'We read these with the map on and access version 2.3.0 or later'
const ALL_ELEVEN: CouldntSee[] = [
  { key: 'scaling_settings', item: 'Scaling settings', detail: UPDATE, link: 'map_role' },
  { key: 'profiles_paused', item: 'How your apps ran this month (paused)', detail: "This month's CloudWatch read limit is reached. An admin can raise it", link: 'cw_limit' },
  { key: 'workloads_over_limit', item: '2 more parts of this application', detail: 'Not offered: we look at the 50 most costly parts across your account', link: null },
  { key: 'ecs_schedules', item: 'ECS schedules and forecasts', detail: UPDATE, link: 'map_role' },
  { key: 'lmi_limits', item: 'Lambda Managed Instances limits', detail: "Not available yet: we can't yet tell which functions run on Lambda Managed Instances", link: null },
  { key: 'startup_time', item: 'How long your servers take to start', detail: UPDATE, link: 'map_role' },
  { key: 'lambda_config', item: 'Lambda memory, runtime and timeout', detail: 'Not offered: we work out memory from your bill', link: null },
  { key: 'k8s_autoscalers', item: 'Kubernetes autoscaling', detail: 'Not available yet', link: null },
  { key: 'memory_use', item: 'Server memory use', detail: 'The CloudWatch agent shows this (your choice, extra AWS cost)', link: null },
  { key: 'request_limits', item: 'Largest request size and how long connections stay open', detail: "Metrics don't show these: check them before you move (listed under each option)", link: null },
  { key: 'compute_optimizer', item: 'A second opinion from AWS Compute Optimizer', detail: 'Free in your AWS account; its enhanced metrics are paid', link: 'compute_optimizer' },
  { key: 'replaceable', item: 'Whether a running copy can be replaced without losing data', detail: 'Answer question 5 to see moves that replace servers', link: null },
]

async function mount(
  app: DemoApp,
  over: (r: ReportView) => ReportView = (r) => r,
  couldntSee?: CouldntSee[],
  report?: Promise<ReportView>,
  optionsOver: (o: OptionsView) => OptionsView = (o) => o,
  moves: MovesView = demoMoves(app, () => false, () => false),
) {
  const ws = await workspace('member')
  const g = detailFor(ws.connectionId, couldntSee ? { couldntSee } : {})
  vi.spyOn(ws.api, 'getApplication').mockResolvedValue(g)
  vi.spyOn(ws.api, 'getDeployReport').mockImplementation(() => report ?? Promise.resolve(over(reportFor(app))))
  vi.spyOn(ws.api, 'getMoves').mockResolvedValue(moves)
  vi.spyOn(ws.api, 'getOptions').mockResolvedValue(optionsOver(demoOptions(app)))
  const breakEven = vi.spyOn(ws.api, 'getBreakEven').mockImplementation(async (_t, _g, _w, o) => breakEvenFor(o))
  const t = await ws.api.getTenant(ws.tenantId)
  vi.spyOn(ws.api, 'getTenant').mockResolvedValue({ ...t, deployAdvice: true })
  const o = open(ws.api, `/applications/${g.id}/report`)
  // The first page of a file loads its lazy route modules: a slow machine can take a few seconds.
  await screen.findByRole('heading', { level: 1, name: REPORT.title(g.name) }, { timeout: 10_000 })
  return { ...ws, ...o, g, breakEven }
}

const section = (name: string) => screen.getByRole('region', { name })

/** The report page with each read set by the test, without waiting for the report to show. */
async function start(
  reads: {
    application?: () => Promise<GroupDetail>
    report?: () => Promise<ReportView>
    moves?: () => Promise<MovesView>
    options?: () => Promise<OptionsView>
  } = {},
) {
  const ws = await workspace('member')
  const g = detailFor(ws.connectionId)
  vi.spyOn(ws.api, 'getApplication').mockImplementation(reads.application ?? (async () => g))
  const report = vi.spyOn(ws.api, 'getDeployReport').mockImplementation(reads.report ?? (async () => reportFor('shop')))
  const moves = vi.spyOn(ws.api, 'getMoves').mockImplementation(reads.moves ?? (async () => demoMoves('shop', () => false, () => false)))
  const options = vi.spyOn(ws.api, 'getOptions').mockImplementation(reads.options ?? (async () => demoOptions('shop')))
  vi.spyOn(ws.api, 'getBreakEven').mockImplementation(async (_t, _g, _w, o) => breakEvenFor(o))
  const t = await ws.api.getTenant(ws.tenantId)
  vi.spyOn(ws.api, 'getTenant').mockResolvedValue({ ...t, deployAdvice: true })
  open(ws.api, `/applications/${g.id}/report`)
  return { g, report, moves, options }
}

function remount() {
  cleanup()
  vi.restoreAllMocks()
  localStorage.clear()
}

beforeEach(() => localStorage.clear())
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('Report', () => {
  it('sections in order and pending items say being checked', async () => {
    const { breakEven } = await mount('orders')
    // "How to read this report" first, then the six sections.
    const order = [REPORT.legendTitle, REPORT.summary, REPORT.howItRuns, REPORT.tune, REPORT.otherWays, REPORT.couldntSee, REPORT.appendix]
    expect(screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent)).toEqual(order)
    const other = section(REPORT.otherWays)
    // The API's line for the item being checked: named, no amount, and no chart is asked for.
    const line = within(other).getByText('A recommendation for function 1 is being checked by Cloudboosta.').closest('[data-report-item]')!
    expect(line.textContent).not.toMatch(/[$₦%]|save/)
    expect(breakEven).not.toHaveBeenCalledWith(expect.anything(), expect.anything(), expect.anything(), 'ecs_fargate', expect.anything())
    // Its row in the table keeps the title and shows no number.
    const pendingRow = within(other).getAllByRole('row').find((r) => r.textContent!.includes(DEPLOY.beingChecked))!
    expect(pendingRow.textContent).toContain('ECS on Fargate')
    expect(pendingRow.textContent).not.toMatch(/[$₦]|\d/)
  })

  it("couldn't-see rows each have how to let us see more, matched by key", async () => {
    const rows = [...ALL_ELEVEN.map(({ key, item }) => ({ key: key!, item })), { key: 'gone_key', item: 'A line the map no longer has' }]
    // The map's own words for a row may differ from the report's (a "couldn't check yet" variant):
    // the key decides (PR #192).
    const live = ALL_ELEVEN.map((l) => (l.key === 'scaling_settings' ? { ...l, item: "Scaling settings: couldn't check yet" } : l))
    const { g } = await mount('shop', (r) => ({ ...r, couldntSee: rows, sections: { ...r.sections, couldntSee: rows.map((x) => x.item).join('\n') } }), live)
    const list = within(section(REPORT.couldntSee)).getByRole('list')
    const items = within(list).getAllByRole('listitem')
    expect(items).toHaveLength(13)
    ALL_ELEVEN.forEach((l, i) => {
      expect(items[i]!.textContent).toContain(l.item)
      expect(items[i]!.textContent).toContain(`${REPORT.howToSeeMore}: ${l.detail}`)
    })
    expect(items[0]!.textContent).not.toContain("couldn't check yet")
    // A line with nothing to match says only what it says.
    expect(items[12]!.textContent).toBe('A line the map no longer has')
    const link = (i: number) => within(items[i]!).queryByRole('link')
    // Template updates: Settings, Connections. Paused profiles: the read limit. Question 5.
    expect(link(0)!.textContent).toBe(FIX_TEXT.update_access)
    expect(link(0)!.getAttribute('href')).toBe('/settings/connections')
    expect(link(1)!.textContent).toBe(FIX_TEXT.raise_limit)
    expect(link(1)!.getAttribute('href')).toBe('/settings/connections')
    expect(link(5)!.textContent).toBe(FIX_TEXT.update_access)
    expect(link(10)!.textContent).toContain(COULDNT_SEE_LINK.computeOptimizer)
    expect(link(10)!.getAttribute('target')).toBe('_blank')
    expect(link(11)!.textContent).toBe(REPORT.answerQ5)
    expect(link(11)!.getAttribute('href')).toBe(`/applications/${g.id}#four-questions`)
    for (const i of [2, 4, 6, 7, 8, 9, 12]) expect(link(i)).toBeNull()
  })

  it("a rejected option: the label and no number in the table, on screen and on paper; the API's line as text", async () => {
    await mount(
      'shop',
      (r) => ({
        ...r,
        sections: { ...r.sections, otherWays: `${r.sections.otherWays}\n\nCloudboosta reviewed moving web service 1 to ECS on Fargate and doesn't recommend it.` },
      }),
      undefined,
      undefined,
      (o) => ({
        ...o,
        workloads: o.workloads.map((w) => ({ ...w, options: w.options.map((x) => (x.optionId === 'ecs_fargate' ? { ...x, review: 'rejected' as const, reason: "Not recommended after Cloudboosta's review" } : x)) })),
      }),
    )
    const other = section(REPORT.otherWays)
    const row = within(other).getAllByRole('row').find((r) => r.textContent!.includes('ECS on Fargate'))!
    expect(within(row).getByText(DEPLOY.notRecommended)).toBeTruthy()
    expect(row.textContent).not.toMatch(/[$₦%]/)
    // Not hidden from print, and no chart is drawn for it.
    expect(row.closest('[data-print-hide]')).toBeNull()
    expect(within(other).queryByRole('img')).toBeNull()
    const line = within(other).getByText("Cloudboosta reviewed moving web service 1 to ECS on Fargate and doesn't recommend it.")
    expect(line.closest('[data-report-item]')!.textContent).not.toMatch(/[$₦%]/)
    // The demo's own rejected row, still "recommended" in the plan as #192 sends it: not a
    // recommendation here (no chart is asked for), its label from the API, its line as text.
    remount()
    const { breakEven } = await mount('shop')
    const express = within(section(REPORT.otherWays))
      .getAllByRole('row')
      .find((r) => r.textContent!.includes('ECS Express Mode'))!
    expect(within(express).getByText("Not recommended after Cloudboosta's review")).toBeTruthy()
    expect(express.textContent).not.toMatch(/[$₦%]|\d/)
    expect(breakEven).not.toHaveBeenCalledWith(expect.anything(), expect.anything(), expect.anything(), 'ecs_express_mode', expect.anything())
    expect(within(section(REPORT.otherWays)).getByText("Cloudboosta reviewed moving web service 1 to ECS Express Mode and doesn't recommend it.")).toBeTruthy()
  })

  it("the drift check's states read as the API's words in the report's table; only a row under review says it is being checked", async () => {
    await mount('shop', undefined, undefined, undefined, (o) => ({
      ...o,
      workloads: o.workloads.map((w) => ({
        ...w,
        options: w.options.map((x) =>
          x.optionId === 'ecs_fargate'
            ? { ...x, reason: DRIFT_REASON.trafficRechecking }
            : x.review === 'rejected'
              ? x
              : { ...x, status: 'listed' as const, review: null, reason: DRIFT_REASON.savingNotSteady },
        ),
      })),
    }))
    const other = section(REPORT.otherWays)
    const fargate = within(other).getAllByRole('row').find((r) => r.textContent!.includes('ECS on Fargate'))!
    expect(within(fargate).getByText(DRIFT_REASON.trafficRechecking)).toBeTruthy()
    expect(within(other).getAllByText(DRIFT_REASON.savingNotSteady).length).toBeGreaterThan(0)
    expect(other.textContent).not.toContain(DEPLOY.beingChecked)
    expect(other.textContent).not.toMatch(/Cloudboosta is (still )?checking/i)
  })

  it('legend shown when names were redacted: the range line, then one line per label', async () => {
    await mount('shop')
    expect(screen.getByRole('heading', { level: 2, name: REPORT.legendTitle })).toBeTruthy()
    const legend = section(REPORT.legendTitle)
    expect(within(legend).getAllByRole('paragraph')[0]!.textContent).toBe(
      'Each range shows a low, a likely and a high amount: our estimate is likely to fall between the low and the high.',
    )
    expect(within(within(legend).getByRole('list')).getAllByRole('listitem').map((li) => li.textContent)).toEqual([
      REPORT.legendLine('web service 1', 'shop-web'),
      REPORT.legendLine('load balancer 1', 'shop-alb'),
    ])
    remount()
    // Real names were allowed: legend [] (PR #192), so the range line only, still shown.
    await mount('legacy')
    const rangeOnly = section(REPORT.legendTitle)
    expect(rangeOnly.textContent).toContain('Each range shows a low, a likely and a high amount')
    expect(within(rangeOnly).queryByRole('list')).toBeNull()
    // No couldn't-see rows: the section's own line, and no list (not an empty labelled one).
    const unseen = section(REPORT.couldntSee)
    expect(within(unseen).getByText('We could see everything we needed for this report.')).toBeTruthy()
    expect(within(unseen).queryByRole('list')).toBeNull()
    remount()
    await mount('legacy', (r) => ({ ...r, rangeLegend: '', legend: [] }))
    expect(screen.queryByRole('region', { name: REPORT.legendTitle })).toBeNull()
  })

  it("renders #192's captured report: keyed couldn't-see rows, the range line and a legend name with a full stop in it", async () => {
    const live = [
      { key: 'scaling_settings', item: "Scaling settings: couldn't check yet", detail: UPDATE, link: 'map_role' as const },
      ALL_ELEVEN.find((l) => l.key === 'request_limits')!,
    ]
    await mount('shop', () => capturedReport as unknown as ReportView, live, undefined, () => capturedOptions as unknown as OptionsView, capturedMoves as unknown as MovesView)
    const legend = section(REPORT.legendTitle)
    expect(legend.textContent).toContain(capturedReport.rangeLegend)
    // One name, not split at its ". ".
    expect(within(within(legend).getByRole('list')).getAllByRole('listitem').map((li) => li.textContent)).toEqual([REPORT.legendLine('worker 1', 'checkout. v2 (blue)')])
    const items = within(within(section(REPORT.couldntSee)).getByRole('list')).getAllByRole('listitem')
    expect(items.map((li) => li.textContent!.split(REPORT.howToSeeMore)[0])).toEqual(capturedReport.couldntSee.map((r) => r.item))
    expect(items[0]!.textContent).toContain(`${REPORT.howToSeeMore}: ${UPDATE}`)
    expect(items[3]!.textContent).toContain(REPORT.howToSeeMore)
    for (const i of [1, 2]) expect(items[i]!.textContent).not.toContain(REPORT.howToSeeMore)
    // The captured options: the recommendation still being checked shows no amount (its variant,
    // x86_64, is its name).
    const other = section(REPORT.otherWays)
    const pending = within(other).getAllByRole('row').find((r) => r.textContent!.includes(DEPLOY.beingChecked))!
    expect(pending.textContent).not.toMatch(/[$₦%]/)
    expect(document.body.textContent).not.toMatch(/\[(F|P)-/)
  })

  it('wording source line per section', async () => {
    await mount('shop')
    const line = (name: string) => within(section(name)).getAllByTestId('wording-source').map((p) => p.textContent)
    expect(line(REPORT.summary)).toEqual([REPORT.wordingClaude])
    // The Fargate why: Claude's (narrativeSource "why:P-…"); the rejected option's line is ours.
    expect(line(REPORT.otherWays)).toEqual([REPORT.wordingClaude, REPORT.wordingPlain])
    for (const name of [REPORT.howItRuns, REPORT.tune, REPORT.couldntSee, REPORT.appendix]) expect(line(name)).toEqual([REPORT.wordingPlain])
    // The evidence ids the checker reads are not shown.
    expect(document.body.textContent).not.toMatch(/\[(F|P)-/)
    remount()
    // Two why: paragraphs, one Claude's and one ours, each with its own line.
    await mount('legacy')
    expect(line(REPORT.otherWays)).toEqual([REPORT.wordingClaude, REPORT.wordingPlain])
    remount()
    await mount('orders')
    // The note is under each section with its wording line (plan Task 34), once per section.
    for (const name of [REPORT.summary, REPORT.howItRuns, REPORT.tune, REPORT.otherWays, REPORT.couldntSee, REPORT.appendix]) {
      expect(within(section(name)).getAllByText('Some wording is plain because it took too long')).toHaveLength(1)
    }
    expect(line(REPORT.summary)).toEqual([REPORT.wordingPlain])
  })

  it("Claude's wording ('llm') always carries the drafted-by-Claude line; 'template' reads plain", async () => {
    // narrativeSource is 'template' | 'llm' (PR #192). Text Claude wrote never reads as ours.
    const every = (v: 'llm' | 'template') => (r: ReportView): ReportView => ({
      ...r,
      narrativeSource: Object.fromEntries(Object.keys(r.narrativeSource).map((k) => [k, v])),
    })
    const line = (name: string) => within(section(name)).getAllByTestId('wording-source').map((p) => p.textContent)
    await mount('legacy', every('llm'))
    expect(line(REPORT.summary)).toEqual([REPORT.wordingClaude])
    expect(line(REPORT.otherWays)).toEqual([REPORT.wordingClaude, REPORT.wordingClaude])
    expect(within(section(REPORT.appendix)).getByText(REPORT.claudeWrote(`${REPORT.summary}, ${REPORT.otherWays}`))).toBeTruthy()
    remount()
    await mount('legacy', every('template'))
    expect(line(REPORT.summary)).toEqual([REPORT.wordingPlain])
    expect(line(REPORT.otherWays)).toEqual([REPORT.wordingPlain, REPORT.wordingPlain])
    expect(within(section(REPORT.appendix)).getByText(REPORT.claudeWroteNone)).toBeTruthy()
  })

  it('appendix: the model check, lists, simulated months, model and advisory notice', async () => {
    const { g } = await mount('shop')
    const appendix = section(REPORT.appendix)
    // The API's gate line names what it checks: shown as it is, without a label that says it twice.
    expect(within(appendix).getByText('Our model of this application is within 5% of your bill.')).toBeTruthy()
    expect(appendix.textContent!.match(/Our model of/g)).toHaveLength(1)
    expect(appendix.textContent).toContain('Prices for AmazonEC2-us-east-1 are from the AWS Price List, version 20261211093000.')
    expect(within(appendix).getByText('2,000 simulated months per option')).toBeTruthy()
    expect(within(appendix).getByText(REPORT.seedRule)).toBeTruthy()
    expect(within(appendix).getByText(REPORT.model('claude-opus-5-5'))).toBeTruthy()
    expect(within(appendix).getByText(REPORT.claudeWrote(`${REPORT.summary}, ${REPORT.otherWays}`))).toBeTruthy()
    expect(within(appendix).getByText(REPORT.advisory)).toBeTruthy()
    expect(screen.getByRole('link', { name: REPORT.seeDiagram }).getAttribute('href')).toBe(`/applications/${g.id}/diagram`)
  })

  it('before the first report: "Report not found" reads not available yet', async () => {
    const ws = await workspace('member')
    const g = detailFor(ws.connectionId)
    vi.spyOn(ws.api, 'getApplication').mockResolvedValue(g)
    vi.spyOn(ws.api, 'getDeployReport').mockRejectedValue(new ApiError(404, 'Report not found'))
    const t = await ws.api.getTenant(ws.tenantId)
    vi.spyOn(ws.api, 'getTenant').mockResolvedValue({ ...t, deployAdvice: true })
    open(ws.api, `/applications/${g.id}/report`)
    expect(await screen.findByText(REPORT.notYet)).toBeTruthy()
    expect(screen.queryByRole('heading', { level: 1, name: REPORT.title(g.name) })).toBeNull()
  })

  it("each 404 says what is missing: not yet, the application, or deployment advice (the API's bodies through the HTTP client)", async () => {
    const lines: [keyof typeof API_ERROR, string][] = [
      ['reportNotYet', REPORT.notYet],
      ['groupGone', DETAIL.groupGone],
      ['adviceOff', DETAIL.adviceOff],
    ]
    for (const [body, line] of lines) {
      const error = await httpError(API_ERROR[body])
      await start({ report: () => Promise.reject(error) })
      expect(await screen.findByText(line, {}, { timeout: 10_000 })).toBeTruthy()
      for (const [, other] of lines) if (other !== line) expect(screen.queryByText(other)).toBeNull()
      // "Worked out after the map and the traffic reading" is said only of a report not made yet.
      expect(screen.queryByText(REPORT.none) !== null).toBe(body === 'reportNotYet')
      remount()
    }
  })

  it("when the application can't be read, the page says so instead of showing nothing", async () => {
    await start({ application: () => Promise.reject(new ApiError(500, 'Server error')) })
    expect(await screen.findByText(deployProblem(new ApiError(500, 'Server error')), {}, { timeout: 10_000 })).toBeTruthy()
    remount()
    const gone = await httpError(API_ERROR.groupGone)
    await start({ application: () => Promise.reject(gone) })
    expect(await screen.findByText(DETAIL.groupGone, {}, { timeout: 10_000 })).toBeTruthy()
  })

  it('two rejected variants of one option give two lines, each its own item (keyed by place, not by text)', async () => {
    const line = "Cloudboosta reviewed moving web service 1 to ECS Express Mode and doesn't recommend it."
    const errors = vi.spyOn(console, 'error')
    await mount('shop', (r) => ({ ...r, sections: { ...r.sections, otherWays: `${line}\n\n${line}` } }))
    const items = within(section(REPORT.otherWays)).getAllByText(line)
    expect(items).toHaveLength(2)
    expect(new Set(items.map((p) => p.closest('[data-report-item]'))).size).toBe(2)
    expect(errors.mock.calls.flat().join(' ')).not.toMatch(/same key/)
  })

  it("couldn't-see rows sharing a key are matched by key and item text, each of the map's lines once", async () => {
    // ADR-024 section 11: ecs_schedules has its old-ARN line as well; memory_use has memory_use_ecs.
    const OLD_ARN = 'One ECS service uses the older ARN format and we couldn\'t read its cluster'
    const AGENT = 'The CloudWatch agent shows this (your choice, extra AWS cost)'
    const CONTAINER = "We don't read container memory yet"
    const live: CouldntSee[] = [
      { key: 'ecs_schedules', item: 'ECS schedules and forecasts', detail: UPDATE, link: 'map_role' },
      { key: 'ecs_schedules', item: 'ECS schedules and forecasts', detail: OLD_ARN, link: null },
      { key: 'memory_use', item: 'Server memory use', detail: AGENT, link: null },
      { key: 'memory_use', item: 'ECS task sizes', detail: CONTAINER, link: null },
    ]
    const rows = [
      { key: 'ecs_schedules', item: 'ECS schedules and forecasts' },
      { key: 'ecs_schedules', item: 'ECS schedules and forecasts' },
      { key: 'memory_use', item: 'ECS task sizes' },
      { key: 'memory_use', item: 'Server memory use' },
    ]
    await mount('shop', (r) => ({ ...r, couldntSee: rows, sections: { ...r.sections, couldntSee: rows.map((x) => x.item).join('\n') } }), live)
    const items = within(within(section(REPORT.couldntSee)).getByRole('list')).getAllByRole('listitem').map((li) => li.textContent!)
    expect(items[0]).toContain(UPDATE)
    expect(items[0]).not.toContain(OLD_ARN)
    expect(items[1]).toContain(OLD_ARN)
    expect(items[2]).toContain(CONTAINER)
    expect(items[2]).not.toContain(AGENT)
    expect(items[3]).toContain(AGENT)
  })

  it('reads of two different reports: read again once, then show the one report', async () => {
    // A new report can land between the four reads (report, moves, options, break-even).
    const older = { ...demoMoves('shop', () => false, () => false), reportId: 'rep-older' }
    let reads = 0
    const { g, moves } = await start({ moves: async () => (++reads === 1 ? older : demoMoves('shop', () => false, () => false)) })
    expect(await screen.findByRole('heading', { level: 1, name: REPORT.title(g.name) }, { timeout: 10_000 })).toBeTruthy()
    expect(moves).toHaveBeenCalledTimes(2)
    expect(screen.queryByText(REPORT.mixed)).toBeNull()
  })

  it('still two reports after the second read: says the report just updated, and shows neither', async () => {
    const older = { ...demoOptions('shop'), reportId: 'rep-older' }
    const { g, options, report } = await start({ options: async () => older })
    expect(await screen.findByText(REPORT.mixed, {}, { timeout: 10_000 })).toBeTruthy()
    expect(screen.queryByRole('heading', { level: 1, name: REPORT.title(g.name) })).toBeNull()
    // Read again once, not over and over.
    await new Promise((r) => setTimeout(r, 300))
    expect(options).toHaveBeenCalledTimes(2)
    expect(report).toHaveBeenCalledTimes(2)
  })

  it('a report without a model id (the summary fell back to template text) has no model line', async () => {
    await mount('shop', (r) => ({ ...r, modelId: null, narrativeSource: Object.fromEntries(Object.keys(r.narrativeSource).map((k) => [k, 'template'])) }))
    const appendix = section(REPORT.appendix)
    expect(appendix.textContent).not.toContain(REPORT.model(''))
    expect(appendix.textContent).not.toContain('null')
    expect(within(appendix).getByText(REPORT.claudeWroteNone)).toBeTruthy()
  })

  it('print stylesheet hides navigation; the print button prints', async () => {
    const css = readFileSync(join(import.meta.dirname, 'report.print.css'), 'utf8')
    const print = /@media print\s*{([\s\S]*)}\s*$/.exec(css.trim())![1]!
    const hiding = /([^{}]+){\s*display:\s*none\s*!important;?\s*}/.exec(print)![1]!
    for (const sel of ['nav', 'header', 'aside', '[data-print-hide]']) expect(hiding).toContain(sel)
    // The back link sits outside the report article: the print-hide rule is scoped to the page
    // holding the report, not to the article.
    expect(hiding).toContain('body:has([data-deploy-report]) [data-print-hide]')
    // Tailwind's preflight hides [hidden] with !important in @layer base, and an important rule in a
    // layer beats an unlayered one: the print rule must sit in that layer, more specific, to win.
    expect(print).toMatch(/@layer base\s*{\s*\[data-deploy-report\] \[data-chart-table\]\[hidden\][^{]*{\s*display:\s*block\s*!important/)
    expect(print).toMatch(/break-inside:\s*avoid/)
    const { user } = await mount('shop')
    const report = document.querySelector('[data-deploy-report]')!
    expect(report).not.toBeNull()
    const button = screen.getByRole('button', { name: REPORT.print })
    expect(button.closest('[data-print-hide]')).not.toBeNull()
    expect(screen.getByRole('link', { name: new RegExp(REPORT.back('')) }).closest('[data-print-hide]')).not.toBeNull()
    const printed = vi.spyOn(window, 'print').mockImplementation(() => {})
    await user.click(button)
    expect(printed).toHaveBeenCalledTimes(1)
    // Every chart's table is in the page (hidden on screen), so it prints.
    expect(report.querySelectorAll('[data-chart-table]').length).toBeGreaterThan(0)
  })
})
