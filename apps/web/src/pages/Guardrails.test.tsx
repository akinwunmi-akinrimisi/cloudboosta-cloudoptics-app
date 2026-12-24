import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { cleanup, render, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { DemoApi } from '../api/demo'
import type { GuardrailCheck, Guardrails } from '../api/types'
import { ApiProvider } from '../app/context'
import { createAppRouter } from '../app/router'
import {
  caveatText,
  couldntCheckHeading,
  couldntCheckText,
  missingText,
  RECIPIENTS_NOTE,
  UNHEALTHY_FIX,
} from './Guardrails'

// PRD v2 GRD (stage 3b, AWS only; ADR-026): the budget guardrail item on the Overview.

function check(change: Partial<GuardrailCheck> = {}): GuardrailCheck {
  return {
    connectionId: 'c-1',
    provider: 'aws',
    accountId: '123456789012',
    status: 'missing',
    reason: 'no_budget',
    budgetCount: 0,
    alerting: false,
    hasAction: false,
    caveats: [],
    updateAvailable: false,
    checkedAt: '2026-12-24T07:23:00Z',
    statusSince: '2026-12-20T07:23:00Z',
    lastVerdict: 'missing',
    lastVerdictAt: '2026-12-24T07:23:00Z',
    ...change,
  }
}

function mount(guardrails?: Guardrails) {
  const api = new DemoApi(0)
  api.openSample()
  if (guardrails) vi.spyOn(api, 'getGuardrails').mockResolvedValue(guardrails)
  mountWith(api)
  return api
}

/** The workspace says the guardrail check is off (the API's default until the owner turns it on). */
function switchedOff(api: DemoApi) {
  const real = api.getTenant.bind(api)
  vi.spyOn(api, 'getTenant').mockImplementation(async (id) => ({ ...(await real(id)), guardrailCheck: false }))
}

function mountWith(api: DemoApi) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = createAppRouter({ api, queryClient }, createMemoryHistory({ initialEntries: ['/overview'] }))
  render(
    <ApiProvider api={api}>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </ApiProvider>,
  )
  return queryClient
}

/** getGuardrails answers each call with the next promise, settled by the test. */
function answers(api: DemoApi, count: number) {
  const settle: { resolve: (g: Guardrails) => void; reject: (e: Error) => void }[] = []
  const spy = vi.spyOn(api, 'getGuardrails')
  for (let i = 0; i < count; i++) {
    spy.mockReturnValueOnce(
      new Promise<Guardrails>((resolve, reject) => {
        settle.push({ resolve, reject })
      }),
    )
  }
  return settle
}

beforeEach(() => localStorage.clear())
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('Guardrail check on the Overview', () => {
  it('GRD-AC3 the demo shows one account without a guardrail, first, and one with', async () => {
    mount()
    const heading = await screen.findByRole('heading', { name: 'No budget alert on AWS account 123456789012' })
    const overview = screen.getByRole('heading', { name: 'Overview', level: 1 })
    // First item: straight after the page heading, before every other notice and figure.
    const items = screen.getByTestId('guardrails')
    expect(overview.parentElement?.nextElementSibling).toBe(items)
    expect(within(items).getAllByRole('heading')[0]).toBe(heading)
    expect(items.textContent).toContain('Found in AWS Budgets: AWS account 210987654321 (a budget alert with a recipient)')
    expect(items.textContent).toContain(RECIPIENTS_NOTE)
    expect(items.textContent).toMatch(/Cloudoptics found no AWS Budgets alert on AWS account 123456789012\./)
  })

  it('GRD-AC3 the sample\'s second account is in the guardrail answer only, not a second connection (review N4)', async () => {
    const api = new DemoApi(0)
    api.openSample()
    const [tenant] = (await api.me()).memberships
    const connections = await api.listConnections(tenant!.tenantId)
    expect(connections.map((c) => c.awsAccountId)).toEqual(['123456789012'])
    const { enabled, checks } = await api.getGuardrails(tenant!.tenantId)
    expect(enabled).toBe(true)
    expect(checks.map((c) => [c.accountId, c.status])).toEqual([
      ['123456789012', 'missing'],
      ['210987654321', 'ok'],
    ])
    // The demo keeps the check visible (ADR-026), though the API's default is off.
    expect((await api.getTenant(tenant!.tenantId)).guardrailCheck).toBe(true)
  })

  it('GRD-AC3 gives the step-by-step AWS guide for that account', async () => {
    mount({ enabled: true, checks: [check()] })
    await screen.findByRole('heading', { name: /No budget alert/ })
    const guide = screen.getByText('How to set up a budget alert in AWS').closest('details') as HTMLElement
    const steps = within(guide).getAllByRole('listitem')
    expect(steps.length).toBeGreaterThanOrEqual(6)
    expect(guide.textContent).toContain('Sign in to AWS as account 123456789012')
    expect(guide.textContent).toMatch(/Create budget.*Customize \(advanced\).*Cost budget/s)
    expect(guide.textContent).toMatch(/Add an alert threshold/)
    // Verifying an address takes someone signed in to that AWS account (budgets-email-recipients).
    expect(guide.textContent).toMatch(/open that link while signed in to\s+account 123456789012/)
    expect(guide.textContent).toMatch(/sends nothing to an address until then/)
    expect(guide.textContent).toMatch(/Unless the address is already verified for this account through another AWS service/)
    expect(guide.textContent).toMatch(/can't see whether the address is verified/)
    expect(guide.textContent).toMatch(/Active/)
    const console = within(guide).getByRole('link', { name: /Billing and Cost Management console/ })
    expect(console.getAttribute('href')).toBe('https://console.aws.amazon.com/cost-management/home')
  })

  it('GRD-AC4 says plainly what AWS budgets do and do not stop, with AWS sources', async () => {
    mount({ enabled: true, checks: [check()] })
    await screen.findByRole('heading', { name: /No budget alert/ })
    const limits = screen.getByText('What AWS budgets do and do not stop').closest('details') as HTMLElement
    const text = limits.textContent ?? ''
    expect(text).toMatch(/A budget alert does not stop or cap spending/)
    expect(text).toContain(RECIPIENTS_NOTE)
    expect(text).toMatch(/up to three times a day/)
    expect(text).toMatch(/about 5\s+weeks of usage data/)
    expect(text).toMatch(/does only what you set it up to do/)
    expect(text).toMatch(/IAM policy or a service control policy/)
    expect(text).toMatch(/EC2 or RDS instances you choose/)
    // AI cost budgets can block new Amazon Bedrock requests (budgets-controls): not "nothing else".
    expect(text).toMatch(/block new\s+Amazon Bedrock requests/)
    expect(text).not.toMatch(/does not touch anything else/)
    expect(text).toMatch(/Auto Scaling/)
    const links = screen.getAllByRole('link').map((a) => a.getAttribute('href') ?? '')
    for (const page of [
      'create-cost-budget',
      'budgets-email-recipients',
      'budgets-sns-policy',
      'budgets-managing-costs',
      'budgets-controls',
      'budgets-action-block-bedrock',
      'budgets-best-practices',
    ]) {
      expect(links.some((href) => href.startsWith('https://docs.aws.amazon.com/') && href.includes(page))).toBe(true)
    }
    expect(links).toContain('https://docs.aws.amazon.com/sns/latest/dg/sns-create-subscribe-endpoint-to-topic.html')
  })

  it('GRD-AC6 "couldn\'t check" is never shown as missing, and keeps the last answer', async () => {
    mount({
      enabled: true,
      checks: [check({ status: 'couldnt_check', reason: 'access_denied', budgetCount: null, alerting: null, hasAction: null })],
    })
    const heading = await screen.findByRole('heading', { name: "Couldn't check budget alerts on AWS account 123456789012" })
    const item = heading.closest('section') as HTMLElement
    expect(item.textContent).toMatch(/AWS refused/)
    expect(item.textContent).toMatch(
      /Last complete check, on 24 Dec 2026: no budget alert with a recipient and no budget action was found/,
    )
    expect(screen.queryByRole('heading', { name: /No budget alert/ })).toBeNull()
    expect(within(item).getByRole('link', { name: 'Check the connection in Settings' }).getAttribute('href')).toBe(
      '/settings/connections',
    )
  })

  it('GRD-AC6 an old access template says what is true, shows the guide and points to the update in Settings', async () => {
    const old = check({ status: 'couldnt_check', reason: 'template_too_old', budgetCount: 2, hasAction: null, lastVerdict: null, lastVerdictAt: null })
    mount({ enabled: true, checks: [{ ...old, updateAvailable: true }] })
    const heading = await screen.findByRole('heading', {
      name: 'No budget alert found on AWS account 123456789012; budget actions not checked',
    })
    const item = heading.closest('section') as HTMLElement
    const link = within(item).getByRole('link', { name: 'Update your Cloudoptics access' })
    expect(link.getAttribute('href')).toBe('/settings/connections')
    // Second review, SHOULD-FIX 2: for an older stack the update is required, or also changes the
    // map role, so the Overview says no more than Settings does.
    expect(item.textContent).toMatch(/to let it read budget actions\. Settings says whether the update is required and what else it changes\./)
    expect(item.textContent).not.toMatch(/optional|only adds/)
    expect(item.textContent).toMatch(/Cloudoptics can't see it/)
    expect(item.textContent).not.toMatch(/Last complete check/)
    expect(within(item).getByText('How to set up a budget alert in AWS')).toBeTruthy()
    expect(within(item).getByText('What AWS budgets do and do not stop')).toBeTruthy()
    cleanup()
    mount({ enabled: true, checks: [old] })
    await screen.findByRole('heading', { name: /budget actions not checked/ })
    expect(screen.queryByRole('link', { name: 'Update your Cloudoptics access' })).toBeNull()
  })

  it('GRD-AC6 a member account says its management account\'s budgets are not visible, with the guide', async () => {
    mount({
      enabled: true,
      checks: [check({ status: 'couldnt_check', reason: 'budgets_elsewhere', lastVerdict: null, lastVerdictAt: null })],
    })
    const heading = await screen.findByRole('heading', { name: "Couldn't see every budget for AWS account 123456789012" })
    const item = heading.closest('section') as HTMLElement
    expect(item.textContent).toMatch(/part of an AWS Organization/)
    expect(item.textContent).toMatch(/Connect the management account, or add a budget in this account/)
    expect(within(item).getByText('How to set up a budget alert in AWS')).toBeTruthy()
    expect(screen.queryByRole('heading', { name: /^No budget alert on/ })).toBeNull()
  })

  it('GRD-AC6 an unreadable AWS Organization says the budgets were read, with the guide', async () => {
    mount({
      enabled: true,
      checks: [check({ status: 'couldnt_check', reason: 'org_unreadable', lastVerdict: null, lastVerdictAt: null })],
    })
    const heading = await screen.findByRole('heading', {
      name: 'No budget alert found on AWS account 123456789012; AWS Organization not checked',
    })
    const item = heading.closest('section') as HTMLElement
    expect(item.textContent).toMatch(/read your budgets and found no alert with an email recipient or an SNS topic/)
    // Review N1: the read may have been refused, throttled or cut off, so the words don't say which.
    expect(item.textContent).toMatch(/Cloudoptics couldn't check whether this account is in an AWS Organization/)
    expect(item.textContent).not.toMatch(/didn't let it|refused/)
    expect(within(item).getByText('How to set up a budget alert in AWS')).toBeTruthy()
    expect(screen.queryByRole('heading', { name: /^No budget alert on/ })).toBeNull()
  })

  it('GRD-AC6 an alert only on an unhealthy budget is not counted, and says what to fix in AWS', async () => {
    mount({
      enabled: true,
      checks: [check({ status: 'couldnt_check', reason: 'budget_unhealthy', budgetCount: 1, alerting: false, lastVerdict: null, lastVerdictAt: null })],
    })
    // Final-round nit 5: the heading names what the body names, an alert or a budget action.
    const heading = await screen.findByRole('heading', {
      name: 'Budget alert or budget action found on AWS account 123456789012, but AWS marks its budget unhealthy',
    })
    const item = heading.closest('section') as HTMLElement
    expect(item.textContent).toMatch(/belongs to a budget that AWS Budgets marks as unhealthy/)
    expect(item.textContent).toMatch(/Cloudoptics doesn't count it/)
    expect(item.textContent).toContain(UNHEALTHY_FIX)
    expect(within(item).getByText('How to set up a budget alert in AWS')).toBeTruthy()
    expect(screen.queryByText(/Found in AWS Budgets/)).toBeNull()
  })

  it('GRD-AC6 a budget action of an unknown kind is neither counted nor called missing, with the guide', async () => {
    // Final-round nit 3 (ADR-026 fail closed): an action type AWS adds later is not understood, so
    // Cloudoptics can't say whether it guards spending, nor that there is "no budget action".
    mount({
      enabled: true,
      checks: [check({ status: 'couldnt_check', reason: 'action_type_unknown', budgetCount: 1, alerting: false, hasAction: null, lastVerdict: null, lastVerdictAt: null })],
    })
    const heading = await screen.findByRole('heading', { name: 'Budget action of an unknown kind found on AWS account 123456789012' })
    const item = heading.closest('section') as HTMLElement
    expect(item.textContent).toMatch(/found a budget action of a kind it doesn't know yet, so it can't say whether that action guards your spending/)
    expect(item.textContent).not.toMatch(/no budget action|Something went wrong|missing/i)
    expect(within(item).getByText('How to set up a budget alert in AWS')).toBeTruthy()
    expect(screen.queryByText(/Found in AWS Budgets/)).toBeNull()
  })

  it('GRD-AC6 a budget list AWS answers "not found" for is neutral, with the guide, never "something went wrong"', async () => {
    mount({
      enabled: true,
      checks: [check({ status: 'couldnt_check', reason: 'budget_list_not_found', budgetCount: null, alerting: null, hasAction: null, lastVerdict: null, lastVerdictAt: null })],
    })
    const heading = await screen.findByRole('heading', { name: "Couldn't read the budget list for AWS account 123456789012" })
    const item = heading.closest('section') as HTMLElement
    expect(item.textContent).toMatch(/AWS doesn't document when it gives that answer, so Cloudoptics doesn't take it to mean there are none/)
    expect(item.textContent).not.toMatch(/Something went wrong/)
    expect(within(item).getByText('How to set up a budget alert in AWS')).toBeTruthy()
  })

  it('GRD-AC6 a connection not checked yet, or checked too long ago, is never shown as covered', async () => {
    mount({
      enabled: true,
      checks: [
        check({ connectionId: 'c-2', accountId: '210987654321', status: 'couldnt_check', reason: 'not_checked_yet', budgetCount: null, alerting: null, hasAction: null, checkedAt: null, statusSince: null, lastVerdict: null, lastVerdictAt: null }),
        check({ status: 'couldnt_check', reason: 'stale', checkedAt: '2026-12-20T07:23:00Z', statusSince: null, lastVerdict: 'ok', lastVerdictAt: '2026-12-20T07:23:00Z' }),
      ],
    })
    await screen.findByRole('heading', { name: 'Budget alerts on AWS account 210987654321 not checked yet' })
    const stale = screen.getByRole('heading', { name: 'Budget alert check out of date for AWS account 123456789012' })
    expect(stale.closest('section')?.textContent).toMatch(/last read this account's budgets on 20 Dec 2026, more than two days ago/)
    expect(screen.getByTestId('guardrails').textContent).not.toMatch(/Found in AWS Budgets/)
  })

  it('GRD-AC6 with the check on, nothing while it loads, and an error line when the first load fails (review N-d)', async () => {
    const api = new DemoApi(0)
    api.openSample()
    const [first] = answers(api, 1)
    mountWith(api)
    await screen.findByRole('heading', { name: 'Overview', level: 1 })
    await vi.waitFor(() => expect(api.getGuardrails).toHaveBeenCalled())
    expect(screen.queryByTestId('guardrails')).toBeNull()
    expect(screen.queryByText(/Checking budget alerts/)).toBeNull()
    first!.reject(new Error('network'))
    const error = await screen.findByRole('alert')
    expect(error.textContent).toMatch(/Couldn't load the budget alert check, so Cloudoptics can't say whether/)
    expect(screen.getByTestId('guardrails')).toBe(error)
  })

  it('GRD-AC6 nothing at all, and no check asked for, while the workspace loads', async () => {
    const api = new DemoApi(0)
    api.openSample()
    let release: () => void = () => {}
    const gate = new Promise<void>((resolve) => (release = resolve))
    const real = api.getTenant.bind(api)
    vi.spyOn(api, 'getTenant').mockImplementation(async (id) => {
      await gate
      return real(id)
    })
    const guardrails = vi.spyOn(api, 'getGuardrails')
    mountWith(api)
    await screen.findByRole('heading', { name: 'Overview', level: 1 })
    await vi.waitFor(() => expect(api.getTenant).toHaveBeenCalled())
    expect(screen.queryByTestId('guardrails')).toBeNull()
    expect(guardrails).not.toHaveBeenCalled()
    release()
    await screen.findByRole('heading', { name: /No budget alert/ })
  })

  it('GRD-AC6 with the check off the Overview shows nothing at all and never asks for it', async () => {
    const api = new DemoApi(0)
    api.openSample()
    switchedOff(api)
    const guardrails = vi.spyOn(api, 'getGuardrails').mockRejectedValue(new Error('network'))
    const queryClient = mountWith(api)
    await screen.findByRole('heading', { name: 'Overview', level: 1 })
    await vi.waitFor(() => expect(api.getTenant).toHaveBeenCalled())
    await screen.findByText(/Kola Pay/)
    expect(guardrails).not.toHaveBeenCalled()
    await queryClient.refetchQueries({ queryKey: ['guardrails'] })
    expect(guardrails).not.toHaveBeenCalled()
    expect(screen.queryByTestId('guardrails')).toBeNull()
    expect(screen.queryByText(/Couldn't load the budget alert check/)).toBeNull()
  })

  it('GRD-AC6 the route saying the check is off still shows nothing', async () => {
    const api = new DemoApi(0)
    api.openSample()
    const [first] = answers(api, 1)
    const queryClient = mountWith(api)
    await vi.waitFor(() => expect(api.getGuardrails).toHaveBeenCalled())
    first!.resolve({ enabled: false, checks: [check()] })
    const [query] = queryClient.getQueryCache().findAll({ queryKey: ['guardrails'] })
    await vi.waitFor(() => expect(query!.state.status).toBe('success'))
    expect(screen.queryByTestId('guardrails')).toBeNull()
  })

  it('GRD-AC6 a reload that fails after the check was on shows an error line, not the last answer', async () => {
    const api = new DemoApi(0)
    api.openSample()
    const [first, second] = answers(api, 2)
    const queryClient = mountWith(api)
    first!.resolve({ enabled: true, checks: [check()] })
    await screen.findByRole('heading', { name: /No budget alert/ })
    const reload = queryClient.refetchQueries({ queryKey: ['guardrails'] })
    second!.reject(new Error('network'))
    await reload
    const error = await screen.findByRole('alert')
    expect(error.textContent).toMatch(/Couldn't load the budget alert check, so Cloudoptics can't say whether/)
    expect(screen.getByTestId('guardrails')).toBe(error)
    expect(screen.queryByRole('heading', { name: /No budget alert/ })).toBeNull()
  })

  it('GRD-AC6 the demo lists only AWS connections the check runs for', async () => {
    const api = new DemoApi(0)
    await api.signIn('ada@example.com')
    const tenant = await api.createTenant({ name: 'Lagos Ledger', countryCode: 'NG' })
    const setup = await api.createConnection(tenant.id, {
      awsAccountId: '123123123123',
      accountType: 'standalone',
      createCurExport: true,
    })
    // Pending (and validating) connections are never checked, so they are not listed.
    expect((await api.getGuardrails(tenant.id)).checks).toEqual([])
    await api.validateConnection(tenant.id, setup.connection.id)
    const listed = (await api.getGuardrails(tenant.id)).checks
    expect(listed.map((c) => [c.connectionId, c.status])).toEqual([[setup.connection.id, 'missing']])
    // A workspace made in the demo has the check on too, as the sample has (review N4).
    expect(tenant.guardrailCheck).toBe(true)
    expect((await api.getTenant(tenant.id)).guardrailCheck).toBe(true)
  })

  it('GRD-AC6 turning the check off hides an answer already shown', async () => {
    const api = new DemoApi(0)
    api.openSample()
    const queryClient = mountWith(api)
    await screen.findByRole('heading', { name: /No budget alert/ })
    switchedOff(api)
    await queryClient.refetchQueries({ queryKey: ['tenant'] })
    await vi.waitFor(() => expect(screen.queryByTestId('guardrails')).toBeNull())
    expect(screen.queryByRole('heading', { name: /No budget alert/ })).toBeNull()
  })

  it('GRD-AC5 once every account has an alert the warning clears, saying what was found and what is not known', async () => {
    const api = mount({
      enabled: true,
      checks: [check({ status: 'ok', reason: 'alert', budgetCount: 1, alerting: true, lastVerdict: 'ok', caveats: ['partial_filter', 'forecast_alert'] })],
    })
    await vi.waitFor(() => expect(api.getGuardrails).toHaveBeenCalled())
    const items = await screen.findByText(/Found in AWS Budgets/)
    const found = items.parentElement as HTMLElement
    expect(within(found).queryAllByRole('heading')).toEqual([])
    expect(found.textContent).toContain('AWS account 123456789012 (a budget alert with a recipient)')
    expect(found.textContent).toContain(RECIPIENTS_NOTE)
    expect(found.textContent).toMatch(/the budget with that alert only watches part of the spend: it is filtered, by service, tag, account or similar\./)
    expect(found.textContent).toMatch(/the budget alert Cloudoptics counted is a forecast alert\. AWS needs about 5 weeks/)
  })

  it('GRD-AC5 a budget action alone needs no recipient note', async () => {
    mount({ enabled: true, checks: [check({ status: 'ok', reason: 'action', hasAction: true, lastVerdict: 'ok' })] })
    const items = await screen.findByText(/Found in AWS Budgets/)
    expect(items.textContent).toContain('AWS account 123456789012 (a budget action)')
    expect(screen.getByTestId('guardrails').textContent).not.toContain(RECIPIENTS_NOTE)
  })
})

describe('Guardrail wording', () => {
  it('GRD-AC3 says what was checked, and what was not', () => {
    expect(missingText(check())).toBe(
      "Cloudoptics found no AWS Budgets alert on AWS account 123456789012. On 24 Dec 2026 it read AWS Budgets and found no cost or usage budget, and no budget action (a block on Amazon Bedrock alone isn't counted). Other alarms, such as a CloudWatch billing alarm, aren't checked.",
    )
    expect(missingText(check({ reason: 'no_alert', budgetCount: 1 }))).toMatch(
      /found one cost or usage budget, but no alert on it with an email recipient or an SNS topic, and no budget action \(a block on Amazon Bedrock alone isn't counted\)\. Other alarms/,
    )
    expect(missingText(check({ reason: 'no_alert', budgetCount: 3, hasAction: null }))).toMatch(
      /found 3 cost or usage budgets, but no alert on any of them with an email recipient or an SNS topic\. Other alarms/,
    )
  })

  it('GRD-AC3 a management account says member accounts\' own budgets are not visible', () => {
    expect(missingText(check({ caveats: ['org_members'] }))).toBe(
      "Cloudoptics found no AWS Budgets alert in the management account 123456789012. On 24 Dec 2026 it read AWS Budgets and found no cost or usage budget, and no budget action (a block on Amazon Bedrock alone isn't counted). Budgets that member accounts set for themselves aren't visible from here. Other alarms, such as a CloudWatch billing alarm, aren't checked.",
    )
  })

  it('GRD-AC6 every reason has its own words, none says missing', () => {
    const reasons = [
      'access_denied',
      'throttled',
      'template_too_old',
      'too_many_budgets',
      'budgets_elsewhere',
      'org_unreadable',
      'budget_unhealthy',
      'budget_list_not_found',
      'action_type_unknown',
      'not_connected',
      'not_checked_yet',
      'stale',
      'error',
    ] as const
    const texts = reasons.map((reason) => couldntCheckText(check({ status: 'couldnt_check', reason })))
    expect(new Set(texts).size).toBe(reasons.length)
    for (const text of texts) expect(text).not.toMatch(/missing|no budget alert/i)
    const headings = reasons.map((reason) => couldntCheckHeading(check({ status: 'couldnt_check', reason })))
    for (const h of headings) expect(h).not.toMatch(/missing/i)
    expect(headings.filter((h) => /^No budget alert/.test(h))).toEqual([
      'No budget alert found on AWS account 123456789012; budget actions not checked',
      'No budget alert found on AWS account 123456789012; AWS Organization not checked',
    ])
  })

  it('GRD-AC4 the recipient note says who gets alerts without a new verification, and what an SNS topic needs', () => {
    // budgets-email-recipients: Active (legacy) and already-verified addresses; budgets-sns-policy:
    // the topic policy must let budgets.amazonaws.com publish; SNS: subscribers confirm.
    expect(RECIPIENTS_NOTE).toMatch(/already verified for the account through another AWS service/)
    expect(RECIPIENTS_NOTE).toMatch(/Active \(legacy\) from before AWS added verification, get alerts without that step/)
    expect(RECIPIENTS_NOTE).toMatch(/access policy lets AWS Budgets publish to it/)
    expect(RECIPIENTS_NOTE).toMatch(/get nothing until they confirm the subscription/)
  })

  it('GRD-AC6 no words claim an alert reaches someone', () => {
    const all = [
      missingText(check()),
      missingText(check({ reason: 'no_alert', budgetCount: 2 })),
      ...(['template_too_old', 'too_many_budgets', 'budget_unhealthy', 'action_type_unknown'] as const).map((reason) =>
        couldntCheckText(check({ status: 'couldnt_check', reason })),
      ),
      ...caveatText(
        check({ caveats: ['partial_filter', 'partial_ai', 'partial_metric', 'partial_people', 'partial_view', 'forecast_alert'] }),
      ),
      RECIPIENTS_NOTE,
    ]
    for (const text of all) expect(text).not.toMatch(/reach(es)? (someone|anyone)|emails someone|warn you/i)
  })

  it('GRD-AC1 a partial budget\'s note says what that budget leaves out, and nothing for a whole-account one', () => {
    expect(caveatText(check({ status: 'ok', reason: 'alert', caveats: [] }))).toEqual([])
    expect(caveatText(check({ status: 'ok', reason: 'alert', caveats: ['partial_ai', 'partial_people'] }))).toEqual([
      'AWS account 123456789012: the budget with that alert only watches part of the spend: it is an AI cost budget, which counts only Amazon Bedrock, Kiro and AWS Quick usage; it counts only the spend of the people or roles it is assigned to (IAM Identity Center users or IAM principals), and may give each of them their own limit.',
    ])
    expect(caveatText(check({ status: 'ok', reason: 'action', caveats: ['partial_view'] }))).toEqual([
      "AWS account 123456789012: the budget with the budget action only watches part of the spend: it uses a billing view other than this account's own, so it counts a different set of costs.",
    ])
    // A management account's note is part of the "missing" words, not a partial note.
    expect(caveatText(check({ caveats: ['org_members'] }))).toEqual([])
  })

  it('GRD-AC1 a budget on a cost measure Cloudoptics does not know says it may watch only part of the spend', () => {
    // Final-round nit 2: a metric outside the known whole-account ones is partial, never silently whole.
    expect(caveatText(check({ status: 'ok', reason: 'alert', caveats: ['partial_metric'] }))).toEqual([
      "AWS account 123456789012: the budget with that alert may watch only part of the spend: it uses a cost measure Cloudoptics doesn't know yet.",
    ])
    // With something known to be left out as well, it does watch only part.
    expect(caveatText(check({ status: 'ok', reason: 'action', caveats: ['partial_filter', 'partial_metric'] }))).toEqual([
      "AWS account 123456789012: the budget with the budget action only watches part of the spend: it is filtered, by service, tag, account or similar; it uses a cost measure Cloudoptics doesn't know yet.",
    ])
  })

  it('GRD-AC6 the unhealthy-budget fix names every reason AWS documents, in plain words', () => {
    // API reference, HealthStatus.StatusReason (read 24 Dec 2026).
    expect(UNHEALTHY_FIX).toMatch(/billing view the budget uses no longer lets this account read it, or is itself unhealthy/) // BILLING_VIEW_NO_ACCESS, BILLING_VIEW_UNHEALTHY
    expect(UNHEALTHY_FIX).toMatch(/filter names an account this account can no longer see/) // FILTER_INVALID
    expect(UNHEALTHY_FIX).toMatch(/multi-year historical data is turned off in your Cost Management preferences/) // MULTI_YEAR_HISTORICAL_DATA_DISABLED
    expect(UNHEALTHY_FIX).toMatch(/IAM Identity Center instance the budget uses no longer matches/) // IDENTITY_CENTER_PREFERENCE_CHANGED
  })
})
