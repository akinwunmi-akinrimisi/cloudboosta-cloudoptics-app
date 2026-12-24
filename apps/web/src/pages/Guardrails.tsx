import { Link } from '@tanstack/react-router'
import { useQuery } from '@tanstack/react-query'
import { ExternalLink } from 'lucide-react'
import { useId } from 'react'

import { useApi } from '../app/context'
import type { GuardrailCaveat, GuardrailCheck, GuardrailReason } from '../api/types'

/*
 * PRD v2 GRD AC3, AC4 and AC6 (ADR-026): the budget guardrail item, first on the Overview.
 *
 * Every claim about AWS Budgets below is from the AWS Budgets user guide and pricing page and the
 * Amazon SNS developer guide, read 24 Dec 2026 (the links in AWS_SOURCES). A "couldn't check" is never
 * worded as missing, and a found alert is never worded as one that reaches someone: AWS emails only
 * verified addresses, an SNS topic must let AWS Budgets publish and its email and web subscribers must
 * confirm, and Cloudoptics cannot see any of that.
 */

export const AWS_SOURCES = {
  create: 'https://docs.aws.amazon.com/cost-management/latest/userguide/create-cost-budget.html',
  recipients: 'https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-email-recipients.html',
  snsTopic: 'https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-sns-policy.html',
  snsConfirm: 'https://docs.aws.amazon.com/sns/latest/dg/sns-create-subscribe-endpoint-to-topic.html',
  managing: 'https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-managing-costs.html',
  controls: 'https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-controls.html',
  bedrock: 'https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-action-block-bedrock.html',
  bestPractices: 'https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-best-practices.html',
  pricing: 'https://aws.amazon.com/aws-cost-management/aws-budgets/pricing/',
} as const

const CONSOLE = 'https://console.aws.amazon.com/cost-management/home'

/** What a found alert does not tell us (AC4, cleared state, guide). */
export const RECIPIENTS_NOTE =
  "AWS Budgets emails only addresses verified for that AWS account. A new address needs someone to open its verification link while signed in to the account; an address already verified for the account through another AWS service, and a recipient listed as Active (legacy) from before AWS added verification, get alerts without that step. An SNS topic gets alerts only if its access policy lets AWS Budgets publish to it, and its email or web subscribers get nothing until they confirm the subscription. Cloudoptics can't see any of this: the budget's page in the Budgets console shows each email recipient's status (Active, Active (legacy), Pending or Inactive), and the SNS console shows the topic's policy and subscriptions."

const NOT_CHECKED = "Other alarms, such as a CloudWatch billing alarm, aren't checked."

function day(iso: string): string {
  return new Date(iso).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' })
}

function account(check: GuardrailCheck): string {
  return check.accountId ? `AWS account ${check.accountId}` : 'this AWS account'
}

function managementAccount(check: GuardrailCheck): boolean {
  return check.caveats.includes('org_members')
}

function management(check: GuardrailCheck): string {
  return `the management account${check.accountId ? ` ${check.accountId}` : ''}`
}

/** What was read, in plain words: no budget, or budgets without an alert with a recipient. */
function foundText(check: GuardrailCheck): string {
  const found =
    check.reason === 'no_budget'
      ? 'no cost or usage budget'
      : `${check.budgetCount === 1 ? 'one cost or usage budget' : `${check.budgetCount ?? 'some'} cost or usage budgets`}, but no alert on ${check.budgetCount === 1 ? 'it' : 'any of them'} with an email recipient or an SNS topic`
  // A Bedrock block of an AI cost budget is not counted on its own (ADR-026).
  const actions = check.hasAction === false ? ", and no budget action (a block on Amazon Bedrock alone isn't counted)" : ''
  return `${check.checkedAt ? `On ${day(check.checkedAt)} it` : 'It'} read AWS Budgets and found ${found}${actions}.`
}

/** Why there is no guardrail, in plain words (status `missing` only): what was checked, and what wasn't. */
export function missingText(check: GuardrailCheck): string {
  if (managementAccount(check)) {
    return `Cloudoptics found no AWS Budgets alert in ${management(check)}. ${foundText(check)} Budgets that member accounts set for themselves aren't visible from here. ${NOT_CHECKED}`
  }
  return `Cloudoptics found no AWS Budgets alert on ${account(check)}. ${foundText(check)} ${NOT_CHECKED}`
}

/** The heading of a `couldnt_check` item: what is true, never "missing". */
export function couldntCheckHeading(check: GuardrailCheck): string {
  switch (check.reason) {
    case 'template_too_old':
      return `No budget alert found on ${account(check)}; budget actions not checked`
    case 'too_many_budgets':
      return `Couldn't finish checking budget alerts on ${account(check)}`
    case 'budgets_elsewhere':
      return `Couldn't see every budget for ${account(check)}`
    case 'org_unreadable':
      return `No budget alert found on ${account(check)}; AWS Organization not checked`
    case 'budget_unhealthy':
      return `Budget alert or budget action found on ${account(check)}, but AWS marks its budget unhealthy`
    case 'budget_list_not_found':
      return `Couldn't read the budget list for ${account(check)}`
    case 'action_type_unknown':
      return `Budget action of an unknown kind found on ${account(check)}`
    case 'not_checked_yet':
      return `Budget alerts on ${account(check)} not checked yet`
    case 'stale':
      return `Budget alert check out of date for ${account(check)}`
    default:
      return `Couldn't check budget alerts on ${account(check)}`
  }
}

/** Why the check could not finish (status `couldnt_check`), in plain words. */
export function couldntCheckText(check: GuardrailCheck): string {
  switch (check.reason) {
    case 'access_denied':
      return 'AWS refused to let the Cloudoptics role read your budgets. The role may have been changed, or a policy in your organization blocks it.'
    case 'throttled':
      return 'AWS asked Cloudoptics to slow down before the check finished. It runs again tomorrow.'
    case 'template_too_old':
      return "Cloudoptics read your budgets and alerts and found no alert with an email recipient or an SNS topic. Your Cloudoptics access can't read budget actions yet, so if you rely on a budget action, Cloudoptics can't see it."
    case 'too_many_budgets':
      return 'This account has more than 100 cost and usage budgets, and none of the first 100 has an alert with an email recipient or an SNS topic. Cloudoptics stopped there.'
    case 'budgets_elsewhere':
      return "This account is part of an AWS Organization. A budget the management account set for it isn't visible from here. Connect the management account, or add a budget in this account."
    case 'org_unreadable':
      return "Cloudoptics read your budgets and found no alert with an email recipient or an SNS topic. Cloudoptics couldn't check whether this account is in an AWS Organization, and a budget an organization's management account sets for a member account isn't visible from the member account, so Cloudoptics can't say there is none. The check runs again tomorrow."
    case 'budget_unhealthy':
      return `Every budget alert or budget action Cloudoptics found on ${account(check)} belongs to a budget that AWS Budgets marks as unhealthy. AWS may not be updating that budget, so its alert may never come, and Cloudoptics doesn't count it. ${UNHEALTHY_FIX}`
    case 'budget_list_not_found':
      return "AWS Budgets answered \"not found\" when Cloudoptics asked for this account's budgets. AWS doesn't document when it gives that answer, so Cloudoptics doesn't take it to mean there are none. If the Budgets page in the AWS console shows no budget for this account, the guide below sets one up. The check runs again tomorrow."
    case 'action_type_unknown':
      return "Cloudoptics read your budgets and found no alert with an email recipient or an SNS topic. It found a budget action of a kind it doesn't know yet, so it can't say whether that action guards your spending. Check the budget actions on the Budgets page in the AWS console, or add a budget alert (the guide below). The check runs again tomorrow."
    case 'not_connected':
      return 'The connection to this account is not working, so Cloudoptics could not read its budgets.'
    case 'not_checked_yet':
      return "Cloudoptics hasn't read this account's budgets yet. It checks when an account connects, then every day."
    case 'stale':
      return check.checkedAt
        ? `Cloudoptics last read this account's budgets on ${day(check.checkedAt)}, more than two days ago, so that answer may be out of date. It checks every day.`
        : "Cloudoptics' last check of this account's budgets is more than two days old, so it may be out of date. It checks every day."
    default:
      return 'Something went wrong while reading AWS Budgets. The check runs again tomorrow.'
  }
}

/**
 * What to fix when AWS marks a budget unhealthy: the reasons AWS documents (API reference,
 * HealthStatus, read 24 Dec 2026), in plain words. Cloudoptics keeps only that the budget is
 * unhealthy, not which reason AWS gave, so all of them are listed.
 */
export const UNHEALTHY_FIX =
  "Open Budgets in the AWS console and find the budget with a health warning. AWS gives one of these reasons: the billing view the budget uses no longer lets this account read it, or is itself unhealthy; the budget's filter names an account this account can no longer see; multi-year historical data is turned off in your Cost Management preferences; or the IAM Identity Center instance the budget uses no longer matches your Cost Management preferences. Fix what it says, or set up a new budget with an alert (the guide below)."

/** What the budget an answer rests on leaves out (second review, SHOULD-FIX 1). */
const PARTIAL: Partial<Record<GuardrailCaveat, string>> = {
  partial_filter: 'it is filtered, by service, tag, account or similar',
  partial_ai: 'it is an AI cost budget, which counts only Amazon Bedrock, Kiro and AWS Quick usage',
  partial_metric: "it uses a cost measure Cloudoptics doesn't know yet",
  partial_people:
    'it counts only the spend of the people or roles it is assigned to (IAM Identity Center users or IAM principals), and may give each of them their own limit',
  partial_view: "it uses a billing view other than this account's own, so it counts a different set of costs",
}

/** Notes on an answer, in plain words, from the budget the answer rests on. */
export function caveatText(check: GuardrailCheck): string[] {
  const notes: string[] = []
  const parts = check.caveats.flatMap((c) => PARTIAL[c] ?? [])
  if (parts.length > 0) {
    const which = check.reason === 'action' ? 'with the budget action' : 'with that alert'
    // An unknown cost measure may cover everything: say "may" unless something else is known to be left out.
    const known = check.caveats.some((c) => c !== 'partial_metric' && PARTIAL[c] !== undefined)
    const watches = known ? 'only watches' : 'may watch only'
    notes.push(`${account(check)}: the budget ${which} ${watches} part of the spend: ${parts.join('; ')}.`)
  }
  if (check.caveats.includes('forecast_alert')) {
    notes.push(
      `${account(check)}: the budget alert Cloudoptics counted is a forecast alert. AWS needs about 5 weeks of usage data before it can forecast, so on a new account it can't fire yet.`,
    )
  }
  return notes
}

function SourceLink({ href, children }: { href: string; children: string }) {
  return (
    <a href={href} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1 font-medium underline">
      {children}
      <ExternalLink size={14} aria-hidden="true" />
      <span className="sr-only">(opens in a new tab)</span>
    </a>
  )
}

/** AC3: how to set one up, from "Creating a cost budget" and "Adding email recipients" in the AWS Budgets user guide. */
export function AwsBudgetGuide({ accountId }: { accountId: string | null }) {
  return (
    <ol className="ml-5 list-decimal space-y-1">
      <li>
        Sign in to AWS{accountId ? ` as account ${accountId}` : ''} and open the{' '}
        <SourceLink href={CONSOLE}>Billing and Cost Management console</SourceLink>.
      </li>
      <li>
        In the navigation pane choose <strong>Budgets</strong>, then <strong>Create budget</strong>.
      </li>
      <li>
        Choose <strong>Customize (advanced)</strong> and <strong>Cost budget</strong>, then <strong>Next</strong>.
      </li>
      <li>
        Give it a name. Keep the period <strong>Monthly</strong> and <strong>Recurring budget</strong>, choose{' '}
        <strong>Fixed</strong>, and enter the most you plan to spend in a month. Choose <strong>Next</strong>.
      </li>
      <li>
        Choose <strong>Add an alert threshold</strong>: 80% of the budgeted amount, <strong>Actual</strong>. Add a
        second one at 100%, <strong>Forecasted</strong>, to hear before the month ends (a forecast alert needs about 5
        weeks of usage data first).
      </li>
      <li>
        Under <strong>Email recipients</strong> add an address your team reads, such as a shared list. Unless the
        address is already verified for this account through another AWS service, AWS emails it a verification link,
        and someone must open that link while signed in to {accountId ? `account ${accountId}` : 'this AWS account'}.
        AWS Budgets sends nothing to an address until then.
      </li>
      <li>
        Choose <strong>Next</strong>, skip or add a budget action (below), then <strong>Create budget</strong>.
      </li>
      <li>
        Cloudoptics checks again every day, and this warning clears once it finds an alert with a recipient. It
        can&apos;t see whether the address is verified: the budget&apos;s page shows each recipient&apos;s status, which
        should read <strong>Active</strong>.
      </li>
    </ol>
  )
}

/** AC4: what AWS budgets do and do not stop. */
export function AwsBudgetLimits() {
  return (
    <ul className="ml-5 list-disc space-y-1">
      <li>
        <strong>A budget alert does not stop or cap spending.</strong> It sends an email or an SNS message when actual
        or forecast costs pass the line you set. {RECIPIENTS_NOTE}
      </li>
      <li>
        Alerts can come late. AWS updates budget figures up to three times a day, so costs can pass the line before
        the alert arrives, and they keep growing afterwards. A forecast alert can&apos;t fire until AWS has about 5
        weeks of usage data for the account.
      </li>
      <li>
        A <strong>budget action</strong> does only what you set it up to do, automatically or after you approve it:
        apply an IAM policy or a service control policy (for example one that stops anyone starting new resources), or
        stop the specific EC2 or RDS instances you choose.
      </li>
      <li>
        An <strong>AI cost budget</strong> created in an AWS Organizations management account can also block new
        Amazon Bedrock requests when it reaches its limit. Work already running carries on, and the block does not
        apply to the management account itself.
      </li>
      <li>
        Only a management account can apply a service control policy to another account, and an action cannot stop
        instances in another account. An instance stopped inside an Auto Scaling group is started again, or replaced,
        by Auto Scaling.
      </li>
      <li>
        Budgets and alerts are free. The first two budgets with actions are free each month; each one after that
        costs USD 0.10 a day.
      </li>
    </ul>
  )
}

function Sources() {
  return (
    <p className="text-xs">
      From the AWS Budgets user guide (read 24 Dec 2026):{' '}
      <SourceLink href={AWS_SOURCES.create}>creating a cost budget</SourceLink>,{' '}
      <SourceLink href={AWS_SOURCES.recipients}>email recipients</SourceLink>,{' '}
      <SourceLink href={AWS_SOURCES.snsTopic}>SNS topics for budget alerts</SourceLink>,{' '}
      <SourceLink href={AWS_SOURCES.managing}>managing costs</SourceLink>,{' '}
      <SourceLink href={AWS_SOURCES.controls}>budget actions</SourceLink>,{' '}
      <SourceLink href={AWS_SOURCES.bedrock}>blocking Amazon Bedrock</SourceLink>,{' '}
      <SourceLink href={AWS_SOURCES.bestPractices}>best practices</SourceLink> and{' '}
      <SourceLink href={AWS_SOURCES.pricing}>pricing</SourceLink>; and the Amazon SNS developer guide:{' '}
      <SourceLink href={AWS_SOURCES.snsConfirm}>subscribing to a topic</SourceLink>.
    </p>
  )
}

function GuideAndLimits({ check }: { check: GuardrailCheck }) {
  return (
    <>
      <details>
        <summary className="cursor-pointer font-medium">How to set up a budget alert in AWS</summary>
        <div className="mt-2">
          <AwsBudgetGuide accountId={check.accountId} />
        </div>
      </details>
      <details>
        <summary className="cursor-pointer font-medium">What AWS budgets do and do not stop</summary>
        <div className="mt-2">
          <AwsBudgetLimits />
        </div>
      </details>
      <Sources />
    </>
  )
}

function Missing({ check }: { check: GuardrailCheck }) {
  const heading = useId()
  return (
    <section aria-labelledby={heading} className="flex flex-col gap-3 rounded-sm bg-warning-soft px-4 py-3 text-sm text-warning-ink">
      <h2 id={heading} className="text-base font-semibold">
        {managementAccount(check) ? `No budget alert in ${management(check)}` : `No budget alert on ${account(check)}`}
      </h2>
      <p>{missingText(check)}</p>
      <GuideAndLimits check={check} />
    </section>
  )
}

/** The "couldn't check" answers where adding a budget in AWS may be the fix, so the guide is shown. */
const WITH_GUIDE: ReadonlySet<GuardrailReason> = new Set([
  'template_too_old',
  'budgets_elsewhere',
  'org_unreadable',
  'budget_unhealthy',
  'budget_list_not_found',
  'action_type_unknown',
])

function CouldntCheck({ check }: { check: GuardrailCheck }) {
  const heading = useId()
  return (
    <section aria-labelledby={heading} className="flex flex-col gap-2 rounded-sm bg-surface-2 px-4 py-3 text-sm text-primary">
      <h2 id={heading} className="text-base font-semibold">
        {couldntCheckHeading(check)}
      </h2>
      <p>{couldntCheckText(check)}</p>
      {check.reason === 'template_too_old' && check.updateAvailable && (
        <p>
          <Link to="/settings/connections" className="font-medium underline">
            Update your Cloudoptics access
          </Link>{' '}
          to let it read budget actions. Settings says whether the update is required and what else it changes.
        </p>
      )}
      {(check.reason === 'access_denied' || check.reason === 'not_connected') && (
        <p>
          <Link to="/settings/connections" className="font-medium underline">
            Check the connection in Settings
          </Link>
        </p>
      )}
      {check.lastVerdict && check.lastVerdictAt && (
        <p className="text-secondary">
          Last complete check, on {day(check.lastVerdictAt)}:{' '}
          {check.lastVerdict === 'ok'
            ? 'a budget alert with a recipient, or a budget action, was found.'
            : 'no budget alert with a recipient and no budget action was found.'}
        </p>
      )}
      {WITH_GUIDE.has(check.reason) && <GuideAndLimits check={check} />}
    </section>
  )
}

/** The accounts where an alert or action was found, with what that does not prove. */
function Found({ checks }: { checks: GuardrailCheck[] }) {
  const notes = checks.flatMap(caveatText)
  return (
    <div className="flex flex-col gap-1 text-sm text-secondary">
      <p>
        Found in AWS Budgets:{' '}
        {checks.map((c) => `${account(c)} (${c.reason === 'action' ? 'a budget action' : 'a budget alert with a recipient'})`).join(', ')}.
      </p>
      {checks.some((c) => c.reason === 'alert') && <p>{RECIPIENTS_NOTE}</p>}
      {notes.map((note) => (
        <p key={note}>{note}</p>
      ))}
    </div>
  )
}

/**
 * The guardrail item. `on` is the workspace's `guardrailCheck` (review N-d): while the workspace loads,
 * and when the check is off (the default), nothing at all, and the check is not asked for. With it on,
 * nothing while the check loads, and an error line when a load fails, the first one included. Nothing
 * when there is no AWS account to check.
 */
export function GuardrailNotice({ tenantId, on }: { tenantId: string; on: boolean }) {
  const api = useApi()
  const guardrails = useQuery({
    queryKey: ['guardrails', tenantId],
    queryFn: () => api.getGuardrails(tenantId),
    enabled: on,
  })
  if (!on) return null
  if (guardrails.isError) {
    // The check is on but could not be loaded: the last answer, if any, is not repeated as current.
    return (
      <p role="alert" className="text-sm text-primary" data-testid="guardrails">
        Couldn&apos;t load the budget alert check, so Cloudoptics can&apos;t say whether your AWS accounts have one.
        Reload the page to try again.
      </p>
    )
  }
  if (!guardrails.data?.enabled) return null
  const checks = guardrails.data.checks
  if (checks.length === 0) return null
  const missing = checks.filter((c) => c.status === 'missing')
  const unknown = checks.filter((c) => c.status === 'couldnt_check')
  const covered = checks.filter((c) => c.status === 'ok')
  return (
    <div className="flex flex-col gap-3" data-testid="guardrails">
      {missing.map((c) => (
        <Missing key={c.connectionId} check={c} />
      ))}
      {unknown.map((c) => (
        <CouldntCheck key={c.connectionId} check={c} />
      ))}
      {covered.length > 0 && <Found checks={covered} />}
    </div>
  )
}
