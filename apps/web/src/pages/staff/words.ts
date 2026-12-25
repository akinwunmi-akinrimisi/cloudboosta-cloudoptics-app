// Plain words for Cloudboosta's staff pages of deployment advice (plan Task 35). They load with
// those lazy pages; Staff.tsx (in the first bundle for the support banner) uses only the link names
// in navWords.ts. The same scan of words we never use covers both files (words.deploy.test.ts,
// npm run size).

import { buildRequestGone } from '../../api/deploy'
import { ApiError } from '../../api/types'
import { STAFF_NAV } from './navWords'

/** Counts use the same locale as the money formatter (lib/currency.ts). */
export const num = (n: number) => n.toLocaleString('en')

export const STAFF = {
  ...STAFF_NAV,
  brand: 'Cloudoptics staff',
  figures: (title: string) => `${title}: figures`,
  audit: "Each view is recorded in that workspace's audit log.",
  loading: 'Loading…',
  problem: 'Something went wrong. Try again.',
  // Review queue
  reviewsTitle: 'Other ways to run it: reviews',
  reviewsIntro: 'A re-platform option reaches the customer only after a Cloudboosta technical lead approves it.',
  statusFilter: 'Show',
  noReviews: 'Nothing here.',
  colWorkspace: 'Workspace',
  colApplication: 'Application',
  colPart: 'Part',
  colOption: 'Option',
  colAsked: 'Asked on',
  colStatus: 'Status',
  openReview: (option: string, app: string) => `Open the review of ${option} for ${app}`,
  backToReviews: 'Back to the reviews',
  reviewTitle: (option: string, app: string) => `${option} for ${app}`,
  optionTitle: 'The option',
  profileTitle: 'How it runs',
  gateTitle: 'Model check',
  factsTitle: 'Figures the wording may use',
  narrativeTitle: 'Wording the customer will see',
  noNarrative: 'No stored wording for this option: the customer sees plain wording.',
  beforeTitle: 'Before you move',
  noProfile: 'No profile for this part yet.',
  approve: 'Approve',
  reject: 'Reject',
  note: 'Note',
  noteHint: 'Say why. A rejection needs a note; the note stays with the review.',
  noteRequired: 'A rejection needs a note.',
  // True before and after the follow-up PR in which a rejection queues a report too.
  approved: 'Approved. The customer sees this once their report updates.',
  rejected: 'Rejected. The customer sees this once their report updates.',
  decided: (decision: string, by: string | null, day: string) => `${decision}${by ? ` by ${by}` : ''} on ${day}.`,
  // The page reads the review again on a 409, so nobody needs to reload it.
  conflict: 'This recommendation changed or was already decided. The page now shows its latest state.',
  stale: 'The latest report no longer has this recommendation as it was queued, so a decision can’t be recorded. It comes back to the queue under its new figures.',
  colFact: 'Fact',
  colValue: 'Value',
  noOption: 'The option is not in the latest report.',
  // Build requests
  buildsTitle: 'Build requests',
  buildsIntro: 'Customers who asked Cloudboosta to build an option or a move. Contact them, then close the request.',
  noBuilds: 'No build requests.',
  colItem: 'Asked for',
  colChange: 'Set status',
  changed: 'Changed',
  changedNote: 'The recommendation changed after the customer asked.',
  fromEmail: 'The request from the email',
  setStatus: (item: string, workspace: string) => `Status of the request for ${item} from ${workspace}`,
  save: 'Save',
  statusSaved: (status: string) => `Saved: ${status}.`,
  /** #199 leaves closed requests out of the working list, so the row goes. */
  closedGone: (item: string, workspace: string) => `Closed the request for ${item} from ${workspace}. Closed requests leave this list.`,
  /** The API's 409 (BUILD_MOVES) for a request closed in the meantime, which the list read again leaves out. */
  closedMeanwhile: (said: string, item: string, workspace: string) =>
    `${said} The request for ${item} from ${workspace} was closed in the meantime, so it has left this list.`,
  // The email's link to a request not in the list (3d-10c): closed since, or gone.
  emailNotListed: (item: string, workspace: string, status: string) =>
    `The request from the email, for ${item} from ${workspace}, is not in this list. Its status: ${status}.`,
  emailGone: 'The request from the email no longer exists.',
  emailBadLink: 'The link from the email does not name a request. Check that the whole link was copied.',
  // When staff contacted it and closed it, and who closed it (0096; 3d-10d). A null time is told
  // apart by the status: a contacted request with none was contacted before 0096, a closed one with
  // no close time was closed before it ("not recorded"; the workspace's audit log has each status
  // change, when and by whom, since 0041). Otherwise a null time is left out, never "not yet": a
  // closed request with no contact time may have been closed straight from open.
  contactedOn: 'Contacted on',
  closedOn: 'Closed on',
  closedBy: 'Closed by',
  // Read after its term: "Contacted on: Not recorded (see the workspace's audit log)", which has
  // each status change, when and by whom.
  notRecorded: "Not recorded (see the workspace's audit log)",
  // Acceptance
  acceptanceTitle: 'Acceptance',
  acceptanceIntro: 'Counts only: no workspace, application or resource is named here.',
  judgeA: 'Judge (a): our model against the bill',
  judgeACounts: (within: number, judged: number, confirmed: number) =>
    `${num(within)} of ${num(judged)} judged applications within 5% of the bill (${num(confirmed)} confirmed).`,
  judgeANeeds: 'Passes only when at least 20 applications are judged.',
  judgeA2: 'Judge (a2): staging round trips',
  noRoundtrips: 'No round trips run yet.',
  colPair: 'Pair',
  colMove: 'Move',
  colPassed: 'Result',
  colError: 'Error share',
  colRun: 'Run on',
  passedYes: 'Passed',
  passedNo: 'Failed',
  passedNone: 'Not run',
  judgeB: 'Judge (b): back-test against later bills',
  judgeBCounts: (reported: number, inBand: number, banded: number, mae: string) =>
    `${num(reported)} reported. ${num(inBand)} of ${num(banded)} billed months inside the range. Mean error ${mae}.`,
  judgeBHolds: (still: number, notNow: number) => `${num(still)} still hold, ${num(notNow)} no longer hold.`,
  judgeBSkipped: (history: number, notComparable: number, other: number) =>
    `Not judged: ${num(history)} without enough history, ${num(notComparable)} not comparable, ${num(other)} other.`,
  judgeC: 'Judge (c): AWS Compute Optimizer',
  judgeCCounts: (agree: number, compared: number, workloads: number) =>
    `Agreed on ${num(agree)} of ${num(compared)} comparisons across ${num(workloads)} parts.`,
  judgeCSkipped: (notOptedIn: number, unread: number) => `${num(notOptedIn)} accounts not opted in; ${num(unread)} not read.`,
  judgeD: 'Judge (d): checks in CI',
  judgeDLink: 'See the CI runs',
  newTab: '(opens in a new tab)',
  priceTitle: 'Weekly price checks',
  priceNone: 'No price check failed in the last run.',
  priceFailed: 'Price check failed',
  colRegion: 'Region',
  colReason: 'Why',
  effortTitle: 'C1: effort estimates against actual days',
  noEffort: 'No effort reports yet.',
  colEstimate: 'Our estimate (days)',
  colActual: 'Actual (days)',
  estimate: (low: string, likely: string, high: string) => `${likely} (between ${low} and ${high})`,
  noEstimate: 'No estimate',
  noValue: '—',
}

export const REVIEW_STATUS: Record<'pending' | 'approved' | 'rejected' | 'superseded', string> = {
  pending: 'Waiting',
  approved: 'Approved',
  rejected: 'Rejected',
  superseded: 'Replaced by a newer report',
}

export const BUILD_STATUS: Record<'open' | 'contacted' | 'closed', string> = {
  open: 'Open',
  contacted: 'Contacted',
  closed: 'Closed',
}

/**
 * What to say when the email's request can't be read, by the staff route's answer
 * (review_routes `build_request_detail`, read 24 Dec 2026): a 404 "Build request not found" once
 * it is gone (deleted with its workspace or application), a 422 for an id that is not one (a cut
 * link). Null for any other refusal (403 "Cloudoptics staff only", 401 MFA, deployment advice
 * off), which the page gives in the API's own words (`staffProblem`).
 */
export function emailLinkProblem(error: unknown): string | null {
  if (buildRequestGone(error)) return STAFF.emailGone
  if (error instanceof ApiError && error.status === 422) return STAFF.emailBadLink
  return null
}

export const JUDGE_STATUS: Record<'passed' | 'not_yet_passed' | 'failed', string> = {
  passed: 'Passed',
  not_yet_passed: 'not yet passed',
  failed: 'Failed',
}

/** Judge (a) passes only on 20 or more judged applications (Task 38); below that it reads "not yet passed". */
export const JUDGE_A_MINIMUM = 20
