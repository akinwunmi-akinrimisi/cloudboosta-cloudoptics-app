import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { cleanup, render, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { DemoApi } from '../api/demo'
import type { GuardrailCheck, Guardrails } from '../api/types'
import { ApiProvider } from '../app/context'
import { createAppRouter } from '../app/router'
import { caveatText, couldntCheckHeading, couldntCheckText, missingText, RECIPIENTS_NOTE } from './Guardrails'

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

  it('GRD-AC6 an old access template says what is true, shows the guide and points to the optional update', async () => {
    const old = check({ status: 'couldnt_check', reason: 'template_too_old', budgetCount: 2, hasAction: null, lastVerdict: null, lastVerdictAt: null })
    mount({ enabled: true, checks: [{ ...old, updateAvailable: true }] })
    const heading = await screen.findByRole('heading', {
      name: 'No budget alert found on AWS account 123456789012; budget actions not checked',
    })
    const item = heading.closest('section') as HTMLElement
    const link = within(item).getByRole('link', { name: 'Update your Cloudoptics access' })
    expect(link.getAttribute('href')).toBe('/settings/connections')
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
    expect(item.textContent).toMatch(/didn't let it check whether this account belongs to an AWS Organization/)
    expect(item.textContent).not.toMatch(/refused to let the Cloudoptics role read your budgets/)
    expect(within(item).getByText('How to set up a budget alert in AWS')).toBeTruthy()
    expect(screen.queryByRole('heading', { name: /^No budget alert on/ })).toBeNull()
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

  it('GRD-AC6 shows nothing while loading or when the first load fails', async () => {
    const api = new DemoApi(0)
    api.openSample()
    const [first] = answers(api, 1)
    const queryClient = mountWith(api)
    await screen.findByRole('heading', { name: 'Overview', level: 1 })
    await vi.waitFor(() => expect(api.getGuardrails).toHaveBeenCalled())
    expect(screen.queryByTestId('guardrails')).toBeNull()
    expect(screen.queryByText(/Checking budget alerts/)).toBeNull()
    first!.reject(new Error('network'))
    const [query] = queryClient.getQueryCache().findAll({ queryKey: ['guardrails'] })
    await vi.waitFor(() => expect(query!.state.status).toBe('error'))
    expect(screen.queryByTestId('guardrails')).toBeNull()
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('GRD-AC6 with the check off the Overview shows nothing at all, even when a reload fails', async () => {
    const api = new DemoApi(0)
    api.openSample()
    const [first, second] = answers(api, 2)
    const queryClient = mountWith(api)
    await screen.findByRole('heading', { name: 'Overview', level: 1 })
    expect(screen.queryByTestId('guardrails')).toBeNull()
    await vi.waitFor(() => expect(api.getGuardrails).toHaveBeenCalled())
    expect(screen.queryByText(/Checking budget alerts/)).toBeNull()
    first!.resolve({ enabled: false, checks: [check()] })
    const [query] = queryClient.getQueryCache().findAll({ queryKey: ['guardrails'] })
    await vi.waitFor(() => expect(query!.state.status).toBe('success'))
    expect(screen.queryByTestId('guardrails')).toBeNull()
    const reload = queryClient.refetchQueries({ queryKey: ['guardrails'] })
    second!.reject(new Error('network'))
    await reload
    expect(query!.state.status).toBe('error')
    expect(screen.queryByTestId('guardrails')).toBeNull()
    expect(screen.queryByText(/Couldn't load the budget alert check/)).toBeNull()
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
  })

  it('GRD-AC5 once every account has an alert the warning clears, saying what was found and what is not known', async () => {
    const api = mount({
      enabled: true,
      checks: [check({ status: 'ok', reason: 'alert', budgetCount: 1, alerting: true, lastVerdict: 'ok', caveats: ['filtered_budgets', 'forecast_alert'] })],
    })
    await vi.waitFor(() => expect(api.getGuardrails).toHaveBeenCalled())
    const items = await screen.findByText(/Found in AWS Budgets/)
    const found = items.parentElement as HTMLElement
    expect(within(found).queryAllByRole('heading')).toEqual([])
    expect(found.textContent).toContain('AWS account 123456789012 (a budget alert with a recipient)')
    expect(found.textContent).toContain(RECIPIENTS_NOTE)
    expect(found.textContent).toMatch(/your budget only watches part of this account's spending/)
    expect(found.textContent).toMatch(/the only budget alert Cloudoptics found is a forecast alert\. AWS needs about 5 weeks/)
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
      "Cloudoptics found no AWS Budgets alert on AWS account 123456789012. On 24 Dec 2026 it read AWS Budgets and found no cost or usage budget, and no budget action. Other alarms, such as a CloudWatch billing alarm, aren't checked.",
    )
    expect(missingText(check({ reason: 'no_alert', budgetCount: 1 }))).toMatch(
      /found one cost or usage budget, but no alert on it with an email recipient or an SNS topic, and no budget action\. Other alarms/,
    )
    expect(missingText(check({ reason: 'no_alert', budgetCount: 3, hasAction: null }))).toMatch(
      /found 3 cost or usage budgets, but no alert on any of them with an email recipient or an SNS topic\. Other alarms/,
    )
  })

  it('GRD-AC3 a management account says member accounts\' own budgets are not visible', () => {
    expect(missingText(check({ caveats: ['org_members'] }))).toBe(
      "Cloudoptics found no AWS Budgets alert in the management account 123456789012. On 24 Dec 2026 it read AWS Budgets and found no cost or usage budget, and no budget action. Budgets that member accounts set for themselves aren't visible from here. Other alarms, such as a CloudWatch billing alarm, aren't checked.",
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
      ...(['template_too_old', 'too_many_budgets'] as const).map((reason) => couldntCheckText(check({ status: 'couldnt_check', reason }))),
      ...caveatText(check({ caveats: ['filtered_budgets', 'forecast_alert'] })),
      RECIPIENTS_NOTE,
    ]
    for (const text of all) expect(text).not.toMatch(/reach(es)? (someone|anyone)|emails someone|warn you/i)
  })
})
