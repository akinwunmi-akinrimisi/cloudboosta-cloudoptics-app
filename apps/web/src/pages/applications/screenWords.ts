// Plain words for the deployment-advice screens of PR 10b (plan Tasks 33 and 34): other ways to
// run it, the option detail, the break-even chart, the report and its wording settings. Kept out
// of words.ts, which the first page loads (CloudWatchOptIn is on the workspace page), so these
// load only with the lazy pages that use them (PR #196 review: bundle headroom). The same scan of
// words we never use covers this file (words.deploy.test.ts, npm run size).

import { adviceOff, groupGone, notAvailable, reportNotYet, type OptionRow } from '../../api/deploy'
import { ApiError, untitled } from '../../api/types'
import { deployProblem, num } from './words'

// --- PR 10b: other ways to run it, the option detail and the break-even chart (plan Task 33) -----

/** "2.4 times today's traffic"; "today's traffic" where it reads 1. */
export function trafficTimes(k: number): string {
  // A tiny level that rounds to 0 still isn't none.
  const n = k >= 10 ? String(Math.round(k)) : k >= 1 ? String(Number(k.toFixed(1))) : k > 0 && k < 0.005 ? 'under 0.01' : String(Number(k.toFixed(2)))
  return n === '1' ? "today's traffic" : `${n} times today's traffic`
}

export const OTHER = {
  title: 'Other ways to run it',
  intro: 'Other AWS services that could run this application, compared at your traffic. They are alternatives, so their savings do not add up.',
  tableName: (label: string) => `Other ways to run ${label}`,
  caption: (label: string) => `Other ways to run ${label}: cost, saving, effort, payback, confidence and status`,
  colOption: 'Option',
  colCost: 'Cost a month at your traffic today',
  colSaving: 'Saving a month',
  colEffort: 'Effort',
  colPayback: 'Payback',
  colConfidence: 'Confidence',
  colStatus: 'Status',
  empty: 'No other ways to show for this application yet.',
  noNumbers: 'No figures',
  knownTitle: 'Other AWS options we know about',
  trafficChanged: 'Traffic changed',
  trafficChangedOn: (day: string) => `Traffic changed on ${day}`,
  trafficChangedNote: 'Your traffic has changed enough to change this comparison. A new report is on its way.',
  gateFailed: "We couldn't check our model against your bill for this application, so other ways to run it are not compared.",
  reportLink: 'Read the full report',
}

export const DETAIL = {
  back: (app: string) => `Back to ${app}`,
  moveLine: (id: string) => `Move ${id}`,
  variantLine: (v: string) => `Version: ${v}`,
  // A 404 can't tell a gone option from one under review or turned down: no "checking" here.
  notFound: "This option is not in the latest report, or Cloudboosta's review holds it back.",
  /** The API's 404 "Group not found". */
  groupGone: 'This application is no longer in your cost map.',
  /** The API's 404 "Not available for this workspace." (deployment advice is off). */
  adviceOff: 'Deployment advice is not turned on for this workspace.',
  /** PR #199's 404 for an ask: the item is not in the latest report (any more). */
  askGone: "This option isn't in the latest report any more, so it can't be asked for.",
  /** Fallbacks for #199's 409 when its body has no title (askProblem). */
  askRefused: "Cloudboosta can't take a request for this option now. Reload the page to see the latest report.",
  askWithdrawn: "Your traffic has changed and this option no longer saves money, so it can't be asked for.",
  costTitle: 'Cost',
  listCost: (amount: string) => `At list price: ${amount} a month`,
  effectiveCost: (amount: string) => `With your discounts and commitments: ${amount} a month`,
  savingLine: (text: string) => `Saving: ${text}.`,
  /** A saving below zero: `text` is savingText's "costs $x more a month (…)". */
  /** "costs $20.00 more a month (between …)" as a sentence: "Costs $20.00 more a month (between …)." */
  costsMore: (text: string) => `${String(text).charAt(0).toUpperCase()}${String(text).slice(1)}.`,
  oneOff: (text: string) => `One-off cost to move: ${text}.`,
  oneOffRange: (likely: string, low: string, high: string) => `likely ${likely}, between ${low} and ${high}`,
  strandedTitle: 'Commitments you would stop using',
  stranded: (month: string, total: string) =>
    `${month} a month of your Savings Plans or Reserved Instances would no longer be used: ${total} until they end.`,
  checksTitle: 'Checks we ran',
  migrationTitle: 'Moving over',
  dualRun: (lo: number, hi: number) => `Run the old and the new side by side for ${lo} to ${hi} days.`,
  chartTitle: 'Cost as your traffic changes',
  notComputed: 'Break-even not worked out for this option in this report',
  pathsTitle: 'Two ways to make this change',
  advisoryNote: 'Everything you need is on this page: the steps, the template and how to go back.',
  askedOn: (day: string) => `Asked on ${day}. Cloudboosta will contact you.`,
  askSent: 'Request sent. Cloudboosta will contact you.',
  viewerCannotAsk: 'Only members and admins can ask Cloudboosta to build this.',
}

export const VETO_OUTCOME: Record<string, string> = {
  passed: 'Passed',
  blocked: 'Not possible here',
  caveat: 'Check this yourself',
}

export const CHART = {
  title: (option: string) => `Cost a month as traffic changes: how it runs now and ${option}`,
  now: 'How it runs now',
  bands: 'Shaded bands run from low to high. The line is the likely cost.',
  today: 'your traffic today',
  range12w: (n: number) => `your traffic over the last ${n} weeks`,
  range12wLine: (n: number, lo: string, hi: string) => `Over the last ${n} weeks your traffic ran from ${lo} to ${hi}.`,
  trend: (k: string) => `At the six-month trend, traffic would be ${k} in six months.`,
  crossing: (k: number, altCheaperAbove: boolean, option: string) =>
    altCheaperAbove
      ? `Above ${trafficTimes(k)}, ${option} likely costs less.`
      : `Above ${trafficTimes(k)}, how it runs now likely costs less.`,
  alwaysAlt: (option: string) => `${option} likely costs less at every traffic level shown.`,
  alwaysNow: 'How it runs now likely costs less at every traffic level shown.',
  vetoed: (reason: string) => `not possible at this traffic: ${reason}`,
  vetoedLine: (option: string, reason: string, stretch: string) => `${option} is not possible ${stretch}: ${reason}.`,
  axisX: "Traffic, as times today's",
  tableShow: 'Show the figures as a table',
  tableHide: 'Hide the table',
  tableName: (option: string) => `Cost at each traffic level: how it runs now and ${option}`,
  tableCaption: (option: string) => `Cost a month at each traffic level, low, likely and high: how it runs now and ${option}`,
  colTraffic: "Traffic (times today's)",
  colNow: (which: string) => `Now, ${which}`,
  colAlt: (option: string, which: string) => `${option}, ${which}`,
  colNote: 'Note',
  notPossible: 'Not possible at this traffic',
  todayNote: 'Your traffic today',
  key: 'Key',
  trendKey: 'six-month trend',
  crossingKey: 'where the two cross',
  stretch: (lo: number, hi: number) => `from ${trafficTimes(lo)} to ${trafficTimes(hi)}`,
  tick: (k: number) => `${k}×`,
}

// --- PR 10b: the report page and its wording settings (plan Task 34) ----------------------------

/** The report's wording without the evidence ids the checker reads ("[F-…]", "[P-…]"), and "[[label]]" as label. */
export function plainWording(text: string): string {
  return text
    .replace(/\s*\[(?:F|P)-[^\]\s]*\]/g, '')
    .replace(/\[\[([^\]]+)\]\]/g, '$1')
    .replace(/\s+([.,;:])/g, '$1')
    .replace(/[,;:]+(?=\.)/g, '')
    .trim()
}

export const REPORT = {
  title: (app: string) => `Report: ${app}`,
  created: (day: string) => `Worked out on ${day}`,
  print: 'Print or save as PDF',
  seeDiagram: 'See the diagram',
  back: (app: string) => `Back to ${app}`,
  /** The API's 404 "Report not found" before the first report exists. */
  notYet: 'Not available yet',
  none: 'A report is worked out after the map and the traffic reading are ready.',
  /** The page's reads came from two reports, and still did when read again. */
  mixed: 'The report just updated. Reload the page to see it.',
  summary: 'Summary',
  howItRuns: 'How it runs',
  tune: 'Tune what you have',
  otherWays: 'Other ways to run it',
  couldntSee: "What we couldn't see",
  appendix: 'Appendix',
  wordingClaude: 'Wording drafted by Claude from our figures',
  wordingPlain: 'Plain wording',
  legendTitle: 'How to read this report',
  /** One legend row (PR #192): what a label in the report stands for. */
  legendLine: (label: string, name: string) => `${label} is ${name}.`,
  howToSeeMore: 'How to let us see more',
  answerQ5: 'Answer question 5',
  simulated: (n: number) => `${num(n)} simulated months per option`,
  seedRule: 'The same figures always give the same results: each option starts from a fixed point, so this report can be worked out again exactly.',
  model: (id: string) => `Wording model: ${id}`,
  claudeWrote: (parts: string) => `Claude drafted: ${parts}.`,
  claudeWroteNone: 'Claude drafted none of the wording in this report.',
  advisory:
    'This report is advice. Cloudoptics never changes anything in your account. Your team builds it from this plan, or you can ask Cloudboosta to build it as a separate paid project.',
}

export const WORDING = {
  title: 'Report wording by Claude',
  intro: 'Claude drafts the wording of each report from our figures. We check every number and date it writes against ours.',
  on: 'Report wording by Claude',
  realNames: 'Send real resource names to Claude',
  realNamesNote: "Names are replaced by labels such as 'web service' unless you turn this on. Anthropic (US) processes the text.",
  realNamesNeedsWording: 'Turn on report wording by Claude first.',
  adminOnly: 'Only an admin can change these settings.',
  stateOn: 'On',
  stateOff: 'Off',
  saved: 'Saved.',
}

/** What a 404 is missing, by the API's words (PR #192 deploy_routes); `otherwise` for any other. */
export function missing(error: unknown, otherwise: string): string {
  if (reportNotYet(error)) return REPORT.notYet
  if (groupGone(error)) return DETAIL.groupGone
  if (adviceOff(error)) return DETAIL.adviceOff
  return otherwise
}

/**
 * The API's reason on an option the daily drift check withdrew (#193: `rank.TRAFFIC_CHANGED`, sent
 * as `OptionRow.reason` from report/copy.py `REASON_TEXT["traffic_changed"]`, read 24 Dec 2026).
 * The row stays `listed`, but it is not advice: #199 answers 409 to a request for it. The row has
 * no reason code, only this sentence, so it is tied to the API's (3d-10c): the API test
 * `test_options_capture_with_a_withdrawn_option` writes `deploy.options.withdrawn.json` from a real
 * answer and fails while the committed capture's sentence is not the API's; deployCaptures.test.ts
 * checks this constant and `askable` against that capture.
 */
export const WITHDRAWN_REASON = "This app's traffic has changed and this no longer saves money, so we no longer recommend it. We keep checking it every day."

/** Whether the team can ask Cloudboosta to build an option (#199): advised now, so recommended or
 *  listed, and not withdrawn by the drift check. */
export const askable = (r: OptionRow): boolean => (r.status === 'recommended' || r.status === 'listed') && r.reason !== WITHDRAWN_REASON

/**
 * #199's 409 to "Ask Cloudboosta to build this" (deploy_routes and report/copy.py on #199's head
 * 4fa127e, read 24 Dec 2026). The API's title says why and is what we show. This table is only the
 * fallback for a body without one, by problem code: `build_withdrawn` (BUILD_WITHDRAWN) is the one
 * with a code. BUILD_REJECTED, BUILD_NOT_ADVISED and BUILD_REQUEST_RACE have none, so they fall
 * back to DETAIL.askRefused.
 */
const ASK_REFUSED = new Map<string, string>([['build_withdrawn', DETAIL.askWithdrawn]])

/** Why an ask was refused: a 404 says what is gone; a 409 gives the API's title, else ASK_REFUSED. */
export function askProblem(error: unknown): string {
  if (notAvailable(error)) return missing(error, DETAIL.askGone)
  if (!(error instanceof ApiError) || error.status !== 409) return deployProblem(error)
  if (error.message !== '' && error.message !== untitled(409)) return error.message
  return ASK_REFUSED.get(error.code ?? '') ?? DETAIL.askRefused
}
