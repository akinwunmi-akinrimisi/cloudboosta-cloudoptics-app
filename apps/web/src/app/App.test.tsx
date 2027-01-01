import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { DemoApi } from '../api/demo'
import { ApiError, MFA_REQUIRED_MESSAGE } from '../api/types'
import { ALL_ACTIONS } from '../components/permissions'
import { readAttribution } from '../lib/attribution'
import { decText, mulDec, parseDec, roundHalfEven } from '../lib/decimal'
import { formatAmount, showMoney } from '../lib/money'
import { AWS_MINUTES, STEPS } from '../pages/Onboarding'
import { ApiProvider } from './context'
import { createAppRouter } from './router'

// The site's claims file, read by Vite at test time. A glob rather than an import so that tsc in
// the web-only Docker build (no apps/site there) still compiles this file.
type Claim<T> = { value: T }
const claims = Object.values(
  import.meta.glob<{ wizardSteps: Claim<string[]>; awsMinutes: Claim<number>; firstCosts: Claim<string> }>(
    '../../../site/src/data/claims.json',
    { eager: true, import: 'default' },
  ),
)[0]

function renderApp(path = '/', setup?: (api: DemoApi) => void) {
  const api = new DemoApi(0)
  setup?.(api)
  return renderWith(api, path)
}

/** Signs in as a new user and creates a workspace, which opens the Connect AWS step. */
async function reachConnectStep() {
  const user = userEvent.setup()
  renderApp('/')
  await user.type(await screen.findByLabelText('Work email'), 'ada@example.com')
  await user.click(screen.getByRole('button', { name: 'Continue' }))
  await user.type(await screen.findByLabelText('Company or team name'), 'Lagos Ledger')
  await user.click(screen.getByRole('button', { name: 'Create workspace' }))
  return user
}

function renderWith(api: DemoApi, path: string) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = createAppRouter({ api, queryClient }, createMemoryHistory({ initialEntries: [path] }))
  render(
    <ApiProvider api={api}>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </ApiProvider>,
  )
  return { api, router }
}

describe('Cloudoptics web app', () => {
  beforeEach(() => {
    localStorage.clear()
    sessionStorage.clear()
  })

  it('sends signed-out visitors to sign in', async () => {
    renderApp('/overview')
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeTruthy()
  })

  it('opens the sample workspace on the Overview, marked as sample data (SITE-14)', async () => {
    renderApp('/', (api) => api.openSample())
    expect(await screen.findByRole('heading', { name: 'Overview' })).toBeTruthy()
    expect(await screen.findByText('Kola Pay')).toBeTruthy()
    expect(screen.getByRole('note').textContent).toMatch(/Sample data/)
    expect(screen.getByRole('link', { name: 'Start free' }).getAttribute('href')).toBe('/app/sign-in?intent=signup')
  })

  it('keeps a returning demo visitor in their own workspace', async () => {
    const first = new DemoApi(0)
    await first.signIn('ada@example.com')
    await first.createTenant({ name: 'Lagos Ledger', countryCode: 'KE' })
    const again = new DemoApi(0)
    again.openSample()
    expect((await again.me()).memberships.map((m) => m.tenantName)).toEqual(['Lagos Ledger'])
  })

  it('walks a new user through onboarding to a healthy connection', async () => {
    const user = userEvent.setup()
    renderApp('/')
    await user.type(await screen.findByLabelText('Work email'), 'ada@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))

    await user.type(await screen.findByLabelText('Company or team name'), 'Lagos Ledger')
    await user.selectOptions(screen.getByLabelText('Country'), 'KE')
    await user.click(screen.getByRole('button', { name: 'Create workspace' }))

    // No account ID to type: one link, and the stack reports which account it is in.
    expect(await screen.findByRole('heading', { name: 'Connect your AWS account' })).toBeTruthy()
    expect(screen.queryByLabelText('AWS account ID')).toBeNull()
    // One click is the way in; deploying the template by hand is the alternative underneath.
    const oneClick = await screen.findByRole('link', { name: /Open AWS and connect/ })
    expect(screen.getByText('Press the button')).toBeTruthy()
    expect(screen.getByText('AWS opens, filled in')).toBeTruthy()
    const alternative = screen.getByText('Prefer to deploy the template yourself?')
    await user.click(alternative)
    const download = screen.getByRole('link', { name: /Download template/ })
    expect(download.getAttribute('href')).toMatch(/cfn\/cloudoptics-access\.yaml$/)
    expect(screen.getByLabelText('Copy ConnectionRef')).toBeTruthy()

    await user.click(oneClick)
    expect(await screen.findByRole('heading', { name: 'Connected' })).toBeTruthy()
    expect(screen.getByText('Healthy')).toBeTruthy()
    expect(screen.getByText('Find the CUR 2.0 export')).toBeTruthy()
    expect(screen.getByText('within a day')).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Go to my workspace' }))
    expect(await screen.findByRole('heading', { name: 'Overview' })).toBeTruthy()
    // FXT AC1: outside Nigeria the bills are paid in USD until an admin says otherwise.
    await waitFor(() => expect(screen.getByText(/Lagos Ledger · bills paid in USD · Africa\/Nairobi/)).toBeTruthy())
  })

  it('lists every permission on the Connect AWS step, collapsed, with the public pages a click away', async () => {
    const user = await reachConnectStep()
    expect(await screen.findByRole('heading', { name: 'Connect your AWS account' })).toBeTruthy()

    const summary = screen.getByText('What Cloudoptics can read')
    const panel = summary.closest('details') as HTMLDetailsElement
    expect(panel.open).toBe(false)
    await user.click(summary)
    expect(panel.open).toBe(true)
    // Every action the CloudFormation template grants (the site's tests keep this copy in step
    // with the template), grouped by what it is used for.
    const listed = new Set(within(panel).getAllByRole('listitem').map((li) => li.textContent))
    for (const action of ALL_ACTIONS) expect(listed.has(action), action).toBe(true)
    expect(ALL_ACTIONS).toContain('ce:Get*')
    expect(ALL_ACTIONS).toContain('cloudformation:CreateStackSet')
    expect(within(panel).getByText('Connection health')).toBeTruthy()
    expect(within(panel).getByText('Create, change, stop or delete anything in your account')).toBeTruthy()

    const create = screen.getByRole('link', { name: /What will this create\?/ })
    expect(create.getAttribute('href')).toBe('/how-it-works#what-the-stack-creates')
    expect(create.getAttribute('target')).toBe('_blank')
    const every = screen.getByRole('link', { name: /Read every permission/ })
    expect(every.getAttribute('href')).toBe('/security#permissions')
    expect(every.getAttribute('target')).toBe('_blank')
  })

  it('still copies the one-click link with a short note, as the secondary hand-off', async () => {
    const user = await reachConnectStep()
    const oneClick = await screen.findByRole('link', { name: /Open AWS and connect/ })
    await user.click(screen.getByRole('button', { name: 'Or copy the AWS link' }))
    expect(await screen.findByText('Copied')).toBeTruthy()
    const text = await navigator.clipboard.readText()
    expect(text).toContain(oneClick.getAttribute('href'))
    expect(text).toContain(`${window.location.origin}/how-it-works#what-the-stack-creates`)
    expect(text).toContain('read-only and takes about 3 minutes')
    expect(text).toMatch(/It works until \d{1,2} [A-Z][a-z]+ \d{4}\./)
    // Only what the link already carries: no template values pasted in beside it.
    expect(text).not.toContain('CloudopticsPrincipalArn')
    // The page starts watching, so a stack the colleague creates moves it on (the demo connects at once).
    expect(await screen.findByRole('heading', { name: /Checking access|Connected/ })).toBeTruthy()
  })

  it('sends the AWS step to the cloud admin, who connects it without joining (demo)', async () => {
    const user = await reachConnectStep()
    // The role pre-check, then the hand-off.
    expect(await screen.findByText(/can create IAM roles and CloudFormation stacks/)).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Not you? Send this to your admin' }))
    await user.type(screen.getByLabelText("Your admin's email"), 'ops@example.com')
    await user.click(screen.getByRole('button', { name: 'Send' }))
    const status = await screen.findByText('ops@example.com')
    expect(within(status.closest('[role="status"]') as HTMLElement).getByText('Sent')).toBeTruthy()
    const link = screen.getByRole('link', { name: 'Open the link your admin gets' })
    const token = (link.getAttribute('href') ?? '').split('/').pop() as string
    cleanup()

    // The admin's page: who asked, the one step, then done. No workspace navigation.
    const api = new DemoApi(0)
    renderWith(api, `/connect-invite/${token}`)
    expect(await screen.findByText('For Lagos Ledger')).toBeTruthy()
    expect(screen.getByText(/asked you to connect AWS\. Read-only/)).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Not you? Send this to your admin' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Or copy the AWS link' })).toBeNull()
    expect(screen.queryByRole('navigation')).toBeNull()
    await user.click(await screen.findByRole('link', { name: /Open AWS and connect/ }))
    expect(await screen.findByRole('heading', { name: 'Done, you can close this page' }, { timeout: 8000 })).toBeTruthy()
    cleanup()

    // The sender sees it connected.
    renderWith(new DemoApi(0), '/settings/connections')
    const sent = await screen.findByRole('region', { name: 'Sent to cloud admins' })
    expect(await within(sent).findByText('Connected')).toBeTruthy()
    expect(within(sent).getByText('ops@example.com connected AWS.')).toBeTruthy()
  })

  it('refuses a link that does not work', async () => {
    renderApp('/connect-invite/nottherealtokenatall')
    expect(await screen.findByRole('heading', { name: 'This link does not work' })).toBeTruthy()
  })

  it('uses the same step names and times as the public site', async () => {
    if (!claims) throw new Error('apps/site/src/data/claims.json not found')
    expect(STEPS).toEqual(claims.wizardSteps.value)
    expect(AWS_MINUTES).toBe(claims.awsMinutes.value)
    expect(claims.firstCosts.value.startsWith('within a day')).toBe(true)
  })

  it('says "Create your account" for Start free and keeps where the visitor came from', async () => {
    const user = userEvent.setup()
    renderApp('/sign-in?intent=signup&utm_source=newsletter&utm_campaign=beta&ref=lagos-meetup&landing=%2Fhow-it-works')
    expect(await screen.findByRole('heading', { name: 'Create your account' })).toBeTruthy()
    await waitFor(() => expect(readAttribution().utm_source).toBe('newsletter'))
    expect(readAttribution()).toEqual({
      utm_source: 'newsletter',
      utm_campaign: 'beta',
      ref: 'lagos-meetup',
      landing: '/how-it-works',
    })
    await user.type(screen.getByLabelText('Work email'), 'ada@example.com')
    await user.click(screen.getByRole('button', { name: 'Create account' }))
    expect(await screen.findByRole('heading', { name: 'Create your workspace' })).toBeTruthy()
    // Still known after sign-up, for workspace creation to report (SITE-15).
    expect(readAttribution().utm_source).toBe('newsletter')
  })

  it('switches between signing in and creating an account', async () => {
    const user = userEvent.setup()
    renderApp('/sign-in')
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeTruthy()
    await user.click(screen.getByRole('link', { name: 'Create your account' }))
    expect(await screen.findByRole('heading', { name: 'Create your account' })).toBeTruthy()
    await user.click(screen.getByRole('link', { name: 'Sign in' }))
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeTruthy()
  })

  it('offers the sample workspace from sign-in and the first step, except inside the demo', async () => {
    const api = new DemoApi(0)
    Object.defineProperty(api, 'mode', { value: 'http' })
    renderWith(api, '/sign-in')
    const sample = await screen.findByRole('link', { name: 'Explore the sample workspace' })
    expect(sample.getAttribute('href')).toBe('/demo/')
    await api.signIn('ada@example.com')
    cleanup()
    renderWith(api, '/onboarding')
    expect(await screen.findByRole('heading', { name: 'Create your workspace' })).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Explore the sample workspace' }).getAttribute('href')).toBe('/demo/')

    cleanup()
    renderApp('/sign-in')
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeTruthy()
    expect(screen.queryByRole('link', { name: 'Explore the sample workspace' })).toBeNull()
  })

  it('creates another workspace from the menu; /onboarding is otherwise only for the first', async () => {
    const user = userEvent.setup()
    const { api, router } = renderApp('/sign-in')
    await api.signIn('tola@example.com')
    await api.createTenant({ name: 'First Co', countryCode: 'NG' })
    await user.type(await screen.findByLabelText('Work email'), 'tola@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    expect(await screen.findByRole('heading', { name: 'Overview' })).toBeTruthy()

    // Typing the URL does not drop a member back into the first-run setup.
    await router.navigate({ to: '/onboarding' })
    expect(await screen.findByRole('heading', { name: 'Overview' })).toBeTruthy()

    const [newWorkspace] = screen.getAllByRole('link', { name: 'New workspace' })
    await user.click(newWorkspace as HTMLElement)
    expect(await screen.findByRole('heading', { name: 'Create another workspace' })).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Back to First Co' })).toBeTruthy()
    await user.type(screen.getByLabelText('Company or team name'), 'Second Co')
    await user.click(screen.getByRole('button', { name: 'Create workspace' }))
    expect(await screen.findByRole('heading', { name: 'Connect your AWS account' })).toBeTruthy()

    await router.navigate({ to: '/overview' })
    const switcher = await screen.findByRole('combobox', { name: 'Workspace' })
    expect([...(switcher as HTMLSelectElement).options].map((o) => o.text)).toEqual(['First Co', 'Second Co'])
  })

  it('CUR-AC1 CUR-AC2 CUR-AC3 switches between USD, NGN and GBP from the top bar, saved for the person', async () => {
    const user = userEvent.setup()
    const { api } = renderApp('/sign-in')
    await api.signIn('kofi@example.com')
    const tenant = await api.createTenant({ name: 'Accra Apps', countryCode: 'GH' })
    const setup = await api.createConnection(tenant.id, {
      awsAccountId: '456456456456',
      accountType: 'standalone',
      createCurExport: true,
    })
    await api.validateConnection(tenant.id, setup.connection.id)
    await user.type(await screen.findByLabelText('Work email'), 'kofi@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))

    // Everyone starts on USD (AC2), whatever the workspace pays its bills in (GHS here).
    const group = await screen.findByRole('group', { name: 'Show amounts in' })
    expect(within(group).getAllByRole('button').map((b) => b.textContent)).toEqual(['USD', 'NGN', 'GBP'])
    expect(within(group).getByRole('button', { name: 'USD' }).getAttribute('aria-pressed')).toBe('true')
    expect((await screen.findAllByText(/^\$[\d,.]+$/)).length).toBeGreaterThanOrEqual(2)
    expect(screen.queryByText(/GH₵/)).toBeNull()

    await user.click(within(group).getByRole('button', { name: 'NGN' }))
    await waitFor(() => expect(within(group).getByRole('button', { name: 'NGN' }).getAttribute('aria-pressed')).toBe('true'))
    expect((await screen.findAllByText(/^₦[\d,.]+$/)).length).toBeGreaterThanOrEqual(2)
    expect(screen.getByText('1 USD = NGN 1,530.25')).toBeTruthy()
    // Saved on the server for this person (AC3).
    expect((await api.me()).currency).toBe('NGN')

    await user.click(within(group).getByRole('button', { name: 'GBP' }))
    expect((await screen.findAllByText(/^£[\d,.]+$/)).length).toBeGreaterThanOrEqual(2)
    expect((await api.me()).currency).toBe('GBP')
  })

  it('CUR-AC6 a converted amount shows its rate, date and basis on hover and focus, and Escape hides it', async () => {
    const user = userEvent.setup()
    const { api } = renderApp('/sign-in')
    await api.signIn('ngozi@example.com')
    const tenant = await api.createTenant({ name: 'Abuja Apps', countryCode: 'NG' })
    const setup = await api.createConnection(tenant.id, {
      awsAccountId: '456456456457',
      accountType: 'standalone',
      createCurExport: true,
    })
    await api.validateConnection(tenant.id, setup.connection.id)
    await api.updateMe('NGN')
    await user.type(await screen.findByLabelText('Work email'), 'ngozi@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))

    const [amount] = await screen.findAllByRole('button', { name: /^₦[\d,.]+$/ })
    const tip = document.getElementById(amount!.getAttribute('aria-describedby')!)!
    expect(tip.getAttribute('role')).toBe('tooltip')
    expect(tip.hidden).toBe(true)
    await user.hover(amount!)
    expect(tip.hidden).toBe(false)
    expect(tip.textContent).toBe('1 USD = NGN 1,530.25 on each day: the official rate.')
    await user.keyboard('{Escape}')
    expect(tip.hidden).toBe(true)
    await user.unhover(amount!)
    await user.tab()
    amount!.focus()
    // React applies the focus change after the event; the Overview's later queries can hold it.
    await waitFor(() => expect(tip.hidden).toBe(false))
  })

  it('explains how to fix it when the workspace requires MFA', async () => {
    const user = userEvent.setup()
    const { api } = renderApp('/sign-in')
    await api.signIn('nia@example.com')
    const tenant = await api.createTenant({ name: 'Kigali Cloud', countryCode: 'RW' })
    const setup = await api.createConnection(tenant.id, {
      awsAccountId: '123123123123',
      accountType: 'standalone',
      createCurExport: true,
    })
    await api.validateConnection(tenant.id, setup.connection.id)
    vi.spyOn(api, 'getTenant').mockRejectedValue(new ApiError(401, MFA_REQUIRED_MESSAGE, [], 'mfa_required'))
    await user.type(await screen.findByLabelText('Work email'), 'nia@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))

    expect(await screen.findByText(MFA_REQUIRED_MESSAGE)).toBeTruthy()
    expect(screen.queryByRole('heading', { name: 'Overview' })).toBeNull()
    const [, signOut] = screen.getAllByRole('button', { name: 'Sign out' })
    expect(signOut).toBeTruthy()
    await user.click(signOut as HTMLElement)
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeTruthy()
  })

  it('creates, edits and deletes a budget', async () => {
    const { api } = renderApp('/sign-in')
    await api.signIn('zola@example.com')
    const tenant = await api.createTenant({ name: 'Joburg Data', countryCode: 'ZA' })
    const setup = await api.createConnection(tenant.id, {
      awsAccountId: '210987654322',
      accountType: 'standalone',
      createCurExport: true,
    })
    await api.validateConnection(tenant.id, setup.connection.id)
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Work email'), 'zola@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('link', { name: /Budgets/ }))
    expect(await screen.findByText(/No budgets yet/)).toBeTruthy()

    await user.click(screen.getByRole('button', { name: 'New budget' }))
    await user.type(screen.getByLabelText('Name'), 'Company total')
    await user.type(screen.getByLabelText('Amount a month'), '100000')
    await user.selectOptions(screen.getByLabelText('Budget currency'), 'USD')
    expect(screen.getByLabelText('Threshold 4 measure')).toHaveProperty('value', 'forecast')
    await user.type(screen.getByLabelText('Other addresses'), 'finance@example.com')
    await user.click(screen.getByRole('button', { name: 'Create budget' }))
    expect(await screen.findByText('Company total')).toBeTruthy()
    expect(screen.getByText('On track')).toBeTruthy()
    expect(screen.getByRole('progressbar', { name: 'Company total: spent so far' })).toBeTruthy()
    const stored = (await api.listBudgets(tenant.id))[0]!
    expect(stored.recipients.emails).toEqual(['finance@example.com'])
    expect(stored.thresholds.map((t) => `${t.kind}:${t.percent}`)).toEqual([
      'actual:50',
      'actual:80',
      'actual:100',
      'forecast:100',
    ])

    // A budget far below this month's spend is over it.
    await user.click(screen.getByRole('button', { name: 'Edit' }))
    const amountField = screen.getByLabelText('Amount a month')
    await user.clear(amountField)
    await user.type(amountField, '1')
    await user.click(screen.getByRole('button', { name: 'Save changes' }))
    expect(await screen.findByText('Over budget')).toBeTruthy()

    await user.click(screen.getByRole('button', { name: 'Delete…' }))
    await user.click(screen.getByRole('button', { name: 'Delete Company total' }))
    expect(await screen.findByText(/No budgets yet/)).toBeTruthy()
  })

  it('CUR-AC8 a budget stays in its own currency and is shown beside it in the reader\'s at today\'s rate', async () => {
    const { api } = renderApp('/sign-in')
    await api.signIn('amara@example.com')
    const tenant = await api.createTenant({ name: 'Enugu Edge', countryCode: 'NG' })
    const setup = await api.createConnection(tenant.id, {
      awsAccountId: '210987654329',
      accountType: 'standalone',
      createCurExport: true,
    })
    await api.validateConnection(tenant.id, setup.connection.id)
    await api.createBudget(tenant.id, {
      name: 'Naira cap',
      scope: { type: 'tenant', accounts: [] },
      amount: 1530250,
      currency: 'NGN',
      thresholds: [{ kind: 'actual', percent: 80 }],
      recipients: { users: [], emails: [] },
    })
    await api.updateMe('GBP')
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Work email'), 'amara@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('link', { name: /Budgets/ }))
    // NGN 1,530,250 is USD 1,000 at today's rate, so GBP 790 at the demo's 0.79.
    expect(await screen.findByText(/^NGN 1,530,250\.00 a month \(about £790\.00 at today's rate\)/)).toBeTruthy()
    expect((await api.listBudgets(tenant.id))[0]).toMatchObject({ currency: 'NGN', amount: 1530250 })
    expect(screen.getByText(/^Spent NGN [\d,.]+ \(\d+(\.\d)?%\) · about £[\d,.]+ at today's rate/)).toBeTruthy()
  })

  it('triages an anomaly and changes the alert thresholds', async () => {
    const { api } = renderApp('/sign-in')
    await api.signIn('ada@example.com')
    const tenant = await api.createTenant({ name: 'Lagos Labs', countryCode: 'NG' })
    const setup = await api.createConnection(tenant.id, {
      awsAccountId: '210987654323',
      accountType: 'standalone',
      createCurExport: true,
    })
    await api.validateConnection(tenant.id, setup.connection.id)
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Work email'), 'ada@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('link', { name: /Anomalies/ }))
    expect(await screen.findByRole('tab', { name: 'Open (1)' })).toBeTruthy()
    await user.click(screen.getByRole('button', { name: /Amazon Elastic Compute Cloud in demo-dev/ }))
    expect(await screen.findByText('EU-BoxUsage:c5.4xlarge')).toBeTruthy()
    expect(await screen.findByRole('img', { name: /against the expected level/ })).toBeTruthy()
    await user.type(screen.getByLabelText('Note (optional)'), 'Planned load test')
    await user.click(screen.getByRole('button', { name: 'Mark expected' }))
    await waitFor(async () => expect((await api.listAnomalies(tenant.id, 'expected')).length).toBe(1))
    expect(await screen.findByRole('tab', { name: 'Open (0)' })).toBeTruthy()

    const minimum = screen.getByLabelText('Minimum above expected, per day')
    await user.clear(minimum)
    await user.type(minimum, '100')
    await user.selectOptions(screen.getByLabelText('And at least'), '50')
    await user.type(screen.getByLabelText('Also email'), 'Ops@Example.com')
    await user.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(async () =>
      expect((await api.getAlertSettings(tenant.id)).settings).toEqual({
        anomalyMinImpact: 100,
        anomalyMinImpactCurrency: 'USD',
        anomalyMinPercent: 50,
        anomalyEmails: ['ops@example.com'],
      }),
    )
  })

  it('lets members choose their emails and preview the weekly digest', async () => {
    const { api } = renderApp('/sign-in')
    await api.signIn('ada@example.com')
    const tenant = await api.createTenant({ name: 'Lagos Labs', countryCode: 'NG' })
    const setup = await api.createConnection(tenant.id, {
      awsAccountId: '210987654324',
      accountType: 'standalone',
      createCurExport: true,
    })
    await api.validateConnection(tenant.id, setup.connection.id)
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Work email'), 'ada@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('link', { name: /Settings/ }))
    const digest = await screen.findByRole('checkbox', { name: /Monday from 07:00/ })
    expect(digest).toHaveProperty('checked', true)
    // Review 5: the credits alert is an optional email for admins, on by default.
    expect(screen.getByRole('checkbox', { name: /days from running out/ })).toHaveProperty('checked', true)
    expect(screen.getByLabelText('Credits countdown by default')).toHaveProperty('checked', true)
    await user.click(digest)
    await waitFor(async () => expect((await api.getNotificationPreferences(tenant.id)).mine.weeklyDigest).toBe(false))
    await user.click(screen.getByLabelText('Anomaly alerts by default'))
    await waitFor(async () =>
      expect((await api.getNotificationPreferences(tenant.id)).defaults).toEqual({
        weeklyDigest: true,
        anomalyAlert: false,
        monthlyReport: true,
        commitmentExpiry: true,
        creditsAlert: true,
      }),
    )
    await user.click(screen.getByRole('button', { name: 'Preview last week’s digest' }))
    expect(await screen.findByText(/^Your AWS week: USD/)).toBeTruthy()
    expect(screen.getByTitle('Weekly digest preview')).toBeTruthy()
  })

  it('shows last month’s report as a draft, and sends it with extra recipients', async () => {
    const { api } = renderApp('/sign-in')
    await api.signIn('ada@example.com')
    const tenant = await api.createTenant({ name: 'Lagos Labs', countryCode: 'NG' })
    const setup = await api.createConnection(tenant.id, {
      awsAccountId: '210987654325',
      accountType: 'standalone',
      createCurExport: true,
    })
    await api.validateConnection(tenant.id, setup.connection.id)
    await api.createBudget(tenant.id, {
      name: 'Naira cap',
      scope: { type: 'tenant', accounts: [] },
      amount: 1530250.5,
      currency: 'NGN',
      thresholds: [{ kind: 'actual', percent: 80 }],
      recipients: { users: [], emails: [] },
    })
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Work email'), 'ada@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('link', { name: /Reports/ }))
    const doc = await screen.findByRole('article', { name: /Report for/ })
    expect(doc.textContent).toContain('Total spend')
    // Review r2 item 10: the budget in its own currency by the money formatter, not toLocaleString.
    expect(doc.textContent!.replace(/\u00a0/g, ' ')).toContain('Naira cap (NGN 1,530,250.50)')
    expect(doc.textContent).toContain('What changed most')
    expect(screen.getByText(/Draft from today/)).toBeTruthy()
    expect(screen.getByRole('button', { name: /Print or save as PDF/ })).toBeTruthy()

    await user.type(screen.getByLabelText('Also send to'), 'Board@Example.com')
    await user.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(async () => expect((await api.getReportSettings(tenant.id)).emails).toEqual(['board@example.com']))
    await user.click(screen.getByRole('button', { name: /Make and send now/ }))
    expect(await screen.findByText('Sent to 2 recipients.')).toBeTruthy()
    expect(await screen.findByText(/the figures stay as they were then/)).toBeTruthy()
    expect((await api.listReports(tenant.id)).reports).toHaveLength(1)
  })

  it('shows the credits runway and warns on the overview when they end soon', async () => {
    const { api } = renderApp('/sign-in')
    await api.signIn('ada@example.com')
    const tenant = await api.createTenant({ name: 'Lagos Labs', countryCode: 'NG' })
    const setup = await api.createConnection(tenant.id, {
      awsAccountId: '210987654326',
      accountType: 'standalone',
      createCurExport: true,
    })
    await api.validateConnection(tenant.id, setup.connection.id)
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Work email'), 'ada@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('link', { name: /Cost Explorer/ }))
    expect(await screen.findByText(/AWS does not report the balance left/)).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Enter the balance' }))
    // Review 1: AWS's "Amount remaining" is as of the last billing cycle, so the date starts at
    // the last day of last month; "Estimated amount remaining" is today's.
    const now = new Date()
    const lastMonthEnd = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), 0)).toISOString().slice(0, 10)
    expect(screen.getByLabelText('Amounts as of')).toHaveProperty('value', lastMonthEnd)
    expect(screen.getByText(/“Estimated amount remaining” instead, it is today’s figure/)).toBeTruthy()
    // Review 3: no Paused credits; a credit for some services only can end sooner.
    expect(screen.getByText(/Leave out Paused credits/)).toBeTruthy()
    expect(screen.getByText(/limited to some services \(see Applicable products\) can make the date earlier/)).toBeTruthy()
    fireEvent.change(screen.getByLabelText('Credit 1: Amount remaining (USD)'), { target: { value: '1000' } })
    // Review 2: every AWS credit has an expiry date, so it is required.
    expect(screen.getByLabelText('Credit 1: expires on')).toHaveProperty('required', true)
    fireEvent.change(screen.getByLabelText('Credit 1: expires on'), { target: { value: '2099-06-30' } })
    // The credits applied after the balance's date, up to yesterday, are taken off. On the 1st of
    // a month none has been applied since the last day of last month, so the balance is dated a
    // week ago here: some are taken off whatever today's date.
    const weekAgo = new Date(now.getTime() - 7 * 86_400_000).toISOString().slice(0, 10)
    fireEvent.change(screen.getByLabelText('Amounts as of'), { target: { value: weekAgo } })
    await user.click(screen.getByRole('button', { name: 'Save balance' }))
    expect(await screen.findByText(/in about \d+ days/)).toBeTruthy()
    const runway = await api.getCredits(tenant.id)
    expect(runway.status).toBe('ending_soon')
    // Dated a week ago, so the credits applied since then are already taken off.
    expect(runway.balance!.asOf).toBe(weekAgo)
    expect(runway.remainingUsd).toBeLessThan(1000)
    // PRD v2 CRD AC3, AC4: the first full month without credits, and what to cut before it.
    expect(await screen.findByText(/The first full month without them, \w+ \d{4}, is likely to cost about \$/)).toBeTruthy()
    expect(screen.getByText(/First full month without credits, \w+ \d{4}: about \$[\d,.]+ \(between \$/)).toBeTruthy()
    // Review 7: one figure for the bill without credits, the forecast month's.
    expect(screen.queryByText('Bill without credits')).toBeNull()
    expect(await screen.findByRole('heading', { name: 'Cut before the cliff' })).toBeTruthy()
    const cliff = await api.getCreditsCliff(tenant.id)
    expect(cliff.cuts!.length).toBeGreaterThan(0)
    expect(cliff.cuts!.map((x) => x.savingUsdMonth)).toEqual([...cliff.cuts!.map((x) => x.savingUsdMonth)].sort((a, b) => b - a))

    // Each credit with its own expiry date.
    await user.click(screen.getByRole('button', { name: 'Update the balance' }))
    await user.click(screen.getByRole('button', { name: 'Add another credit' }))
    fireEvent.change(screen.getByLabelText('Credit 1: Amount remaining (USD)'), { target: { value: '400' } })
    expect(screen.getByLabelText('Credit 1: expires on')).toHaveProperty('value', '2099-06-30') // kept
    fireEvent.change(screen.getByLabelText('Credit 2: Amount remaining (USD)'), { target: { value: '5000' } })
    fireEvent.change(screen.getByLabelText('Credit 2: expires on'), { target: { value: '2099-12-31' } })
    await user.click(screen.getByRole('button', { name: 'Save balance' }))
    expect(await screen.findByText(/in 2 credits/)).toBeTruthy()
    const two = await api.getCredits(tenant.id)
    expect(two.balance!.credits.map((p) => p.amountUsd).sort()).toEqual([400, 5000])
    expect(two.status).toBe('ok')

    await expect(api.setCreditBalance(tenant.id, { amountUsd: 1000 })).rejects.toThrow(/expir/)
    await api.setCreditBalance(tenant.id, { amountUsd: 1000, expiresOn: '2099-06-30' })
    await user.click(screen.getByRole('link', { name: /Overview/ }))
    expect(await screen.findByText(/Your AWS credits run out around \d+ \w+ \d{4}, in about \d+ days/)).toBeTruthy()
  })

  it('lists connections with their checks', async () => {
    const { api } = renderApp('/sign-in')
    await api.signIn('amina@example.com')
    const tenant = await api.createTenant({ name: 'Cairo Cloud', countryCode: 'EG' })
    const setup = await api.createConnection(tenant.id, {
      awsAccountId: '210987654321',
      accountType: 'standalone',
      createCurExport: true,
    })
    await api.validateConnection(tenant.id, setup.connection.id)
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Work email'), 'amina@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('link', { name: 'Connections' }))
    expect(await screen.findByText('AWS account 210987654321')).toBeTruthy()
    expect(screen.getByText('Read Savings Plans')).toBeTruthy()
    expect(await screen.findByText('1 of 1 accounts have cost data', { exact: false })).toBeTruthy()
  })

  it('lists the accounts discovered in the organization', async () => {
    const { api } = renderApp('/sign-in')
    await api.signIn('zola@example.com')
    const tenant = await api.createTenant({ name: 'Joburg Group', countryCode: 'ZA' })
    const setup = await api.createConnection(tenant.id, {
      awsAccountId: '999988887777',
      accountType: 'management',
      createCurExport: true,
    })
    await api.validateConnection(tenant.id, setup.connection.id)
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Work email'), 'zola@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('link', { name: 'Connections' }))
    expect(await screen.findByText('3 of 4 accounts have cost data', { exact: false })).toBeTruthy()
    expect(screen.getByText('sandbox')).toBeTruthy()
  })

  it('fills the spend and forecast tiles once cost data exists', async () => {
    const { api } = renderApp('/sign-in')
    await api.signIn('tunde@example.com')
    const tenant = await api.createTenant({ name: 'Ibadan Infra', countryCode: 'NG' })
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Work email'), 'tunde@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    expect(await screen.findByRole('heading', { name: 'Overview' })).toBeTruthy()
    expect((await screen.findAllByText('Waiting for first data')).length).toBe(2)

    const setup = await api.createConnection(tenant.id, {
      awsAccountId: '123123123123',
      accountType: 'standalone',
      createCurExport: true,
    })
    await api.validateConnection(tenant.id, setup.connection.id)
    expect(await api.costSummary(tenant.id)).toMatchObject({ status: 'ready' })
    await user.click(await screen.findByRole('link', { name: 'Connections' }))
    await user.click(await screen.findByRole('link', { name: 'Overview' }))
    expect(await screen.findByText(/Amortised, after credits · data to/)).toBeTruthy()
    expect(screen.getByText(/days' run rate \(\d+ of \d+ days\)/)).toBeTruthy()
    expect(await screen.findByRole('img', { name: /Daily spend, 30 days/ })).toBeTruthy()
    expect(await screen.findByText('Amazon Elastic Compute Cloud')).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Account' }))
    expect(await screen.findByText('demo-prod')).toBeTruthy()
    // Everyone starts in USD (CUR AC2), even in a Nigerian workspace: no rate to explain.
    expect(screen.getByText('Amounts are shown in US dollars')).toBeTruthy()
    expect(screen.getAllByText(/^\$[\d,.]+$/).length).toBeGreaterThanOrEqual(2)
    // A viewer who picks NGN sees the staff-set rate and naira amounts only (CUR AC3).
    await user.click(screen.getByRole('button', { name: 'NGN' }))
    expect(await screen.findByText(/^1 USD = NGN 1,530\.25$/)).toBeTruthy()
    expect(screen.getByText(/Official rate set by Cloudoptics staff/)).toBeTruthy()
    expect((await screen.findAllByText(/^₦[\d,.]+$/)).length).toBeGreaterThanOrEqual(2)
    expect(screen.queryByText(/^\$[\d,.]+ · ₦[\d,.]+$/)).toBeNull()
  })

  it('warns when totals do not reconcile with AWS', async () => {
    const { api } = renderApp('/sign-in')
    await api.signIn('nia@example.com')
    const tenant = await api.createTenant({ name: 'Kigali Kloud', countryCode: 'RW' })
    const setup = await api.createConnection(tenant.id, {
      awsAccountId: '121212121212',
      accountType: 'standalone',
      createCurExport: true,
    })
    await api.validateConnection(tenant.id, setup.connection.id)
    const real = await api.costSummary(tenant.id)
    vi.spyOn(api, 'costSummary').mockResolvedValue({
      ...real,
      reconciliation: {
        status: 'mismatch',
        month: '2026-09',
        differencePct: -1.83,
        accountsMismatched: 1,
        checkedAt: '2026-10-02T06:00:00Z',
      },
    })
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Work email'), 'nia@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    expect(
      await screen.findByText("September totals differ from AWS Cost Explorer by 1.8%. We're reconciling; figures may change."),
    ).toBeTruthy()
  })

  async function connectedWorkspace(email: string) {
    const { api } = renderApp('/sign-in')
    await api.signIn(email)
    const created = await api.createTenant({ name: 'Nairobi Nodes', countryCode: 'GB' })
    // Bills are paid in USD outside Nigeria until an admin says otherwise (FXT AC1): this one pays in GBP.
    const tenant = await api.updateTenant(created.id, { paidInCurrency: 'GBP' })
    const setup = await api.createConnection(tenant.id, {
      awsAccountId: '343434343434',
      accountType: 'standalone',
      createCurExport: true,
    })
    await api.validateConnection(tenant.id, setup.connection.id)
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Work email'), email)
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    await screen.findByRole('heading', { name: 'Overview' })
    return { api, tenant, user }
  }

  it('shows the Savings Plan advisory, the commitments held and R8 on the list', async () => {
    const { api, tenant, user } = await connectedWorkspace('kofi@example.com')
    await user.click(screen.getByRole('link', { name: 'Commitments' }))
    expect(await screen.findByRole('heading', { name: /Our option: Compute Savings Plan, 1 year, No Upfront/ })).toBeTruthy()
    expect(screen.getByText('Advisory only')).toBeTruthy()
    expect(screen.getByRole('meter', { name: 'Savings Plan coverage' })).toBeTruthy()
    expect(screen.getAllByText(/AWS recommends: 1 year/)).toHaveLength(4)
    expect(screen.getByRole('heading', { name: 'Buy it in steps' })).toBeTruthy()
    expect(screen.getAllByText(/within 7 days of buying it/).length).toBeGreaterThan(0)
    // GBP workspace: the commitment in pounds now and if sterling weakens 20% / 40%.
    expect(screen.getByRole('heading', { name: 'In GBP, if the currency weakens' })).toBeTruthy()
    expect(screen.getByText('GBP weakens 40%')).toBeTruthy()
    expect(screen.getByText('2 x m5.large Linux/UNIX')).toBeTruthy()
    expect(screen.getByText('28 days left')).toBeTruthy()
    // Words a margin alone kept apart read as one to screen readers ("202728 days left",
    // "No UpfrontSuggested"): each has a real space before it.
    expect(screen.getByText('28 days left').closest('td')!.textContent).toMatch(/^\d{1,2} [A-Za-z]{3,4} \d{4} 28 days left$/)
    const suggested = screen.getAllByText('Suggested')
    expect(suggested.length).toBeGreaterThan(0)
    for (const s of suggested) expect(s.closest('td')!.textContent).toMatch(/\S Suggested$/)
    expect(screen.queryByRole('button', { name: /Refresh now/ })).toBeTruthy()
    await user.click(screen.getByRole('button', { name: /Refresh now/ }))
    expect(await screen.findByText(/Read again from AWS just now/)).toBeTruthy()

    const advisory = await api.savingsPlanAdvisory(tenant.id)
    const [advice] = advisory.advice
    expect(advice?.status).toBe('ok')
    expect(advice?.default?.discountFromAws).toBe(true)
    expect(advice?.ladder[0]?.sharePercent).toBe(25)
    expect(advice?.options.filter((o) => o.source === 'ours')).toHaveLength(12)

    await user.click(screen.getByRole('link', { name: 'Recommendations' }))
    await user.click(await screen.findByRole('link', { name: /1-year Compute Savings Plan/ }))
    expect(await screen.findByText('Commits to paying for a year')).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Commitments page' })).toBeTruthy()
  })

  it('lists recommendations best first and walks one to done', async () => {
    const { user } = await connectedWorkspace('wanjiru@example.com')
    expect(await screen.findByText(/^10 open recommendations · .+\/mo realised$/)).toBeTruthy()

    await user.click(screen.getByRole('link', { name: 'Recommendations' }))
    // Most saved first: the Extended Support upgrade, then R8 (the Savings Plan advisory).
    const first = await screen.findByRole('link', { name: /Upgrade database reports-db off PostgreSQL 12/ })
    const links = screen.getAllByRole('link', { name: /\/mo$/ })
    expect(links[0]).toBe(first)
    expect(links[1]).toBe(screen.getByRole('link', { name: /1-year Compute Savings Plan/ }))
    expect(links[2]).toBe(screen.getByRole('link', { name: /Delete unattached gp2 volume build-cache/ }))

    await user.selectOptions(screen.getByLabelText('Type'), 'R2_idle_eip')
    expect(screen.getAllByRole('link', { name: /\/mo$/ })).toHaveLength(1)
    await user.selectOptions(screen.getByLabelText('Type'), 'all')

    await user.click(screen.getByRole('link', { name: /build-cache/ }))
    expect(await screen.findByRole('heading', { name: 'How to fix it' })).toBeTruthy()
    expect(screen.getByRole('link', { name: /Open in AWS console/ }).getAttribute('href')).toContain(
      '#VolumeDetails:volumeId=vol-0a1b2c3d4e5f60718',
    )
    expect(screen.getByText('Choose Actions, then Delete volume, and confirm.')).toBeTruthy()
    expect(screen.getByText(/Show the AWS CLI commands/)).toBeTruthy()
    expect(screen.getByText(/aws ec2 delete-volume --volume-id vol-0a1b2c3d4e5f60718/)).toBeTruthy()
    expect(screen.getByRole('heading', { name: 'What could go wrong' })).toBeTruthy()
    expect(screen.getByText('A backup snapshot is kept, so it can be restored from that.')).toBeTruthy()
    expect(screen.getByText('No snapshot in the last 30 days')).toBeTruthy()
    expect(screen.getByText('Reversible from the snapshot')).toBeTruthy()

    await user.click(screen.getByRole('button', { name: 'Dismiss…' }))
    expect((screen.getByRole('button', { name: 'Dismiss' }) as HTMLButtonElement).disabled).toBe(true)
    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    await user.click(screen.getByRole('button', { name: 'Mark as done' }))
    expect(await screen.findByText(/Done, waiting for verification/)).toBeTruthy()
    expect(screen.getByText(/marks it verified when it sees the change/)).toBeTruthy()

    await user.click(screen.getByRole('link', { name: /All recommendations/ }))
    await screen.findByRole('link', { name: /Change volume db-data/ })
    expect(screen.queryByRole('link', { name: /build-cache/ })).toBeNull()
    expect(screen.getByText('9')).toBeTruthy()
  })

  it('shows a non-production schedule: the tag to copy, the template and the database caveat', async () => {
    const { user } = await connectedWorkspace('ngozi@example.com')
    await user.click(screen.getByRole('link', { name: 'Recommendations' }))
    await user.selectOptions(await screen.findByLabelText('Type'), 'R7_schedule_ec2')
    await user.click(await screen.findByRole('link', { name: /Run non-production server staging-api/ }))
    expect(await screen.findByRole('heading', { name: /Run it 07:00 to 20:00, Monday to Friday/ })).toBeTruthy()
    // The schedule is in the workspace's time zone (this one is in the UK).
    expect(screen.getByText('07:00-20:00;MO-FR;Europe/London')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Copy tag value' })).toBeTruthy()
    expect(screen.getByRole('link', { name: /Download the scheduler template/ }).getAttribute('href')).toContain(
      'infra/cloudformation/scheduler/cloudoptics-scheduler.yaml',
    )
    expect(screen.getByText('Stopped outside office hours, so not there for anyone working late')).toBeTruthy()
    expect(screen.getByText('tagged Environment=staging')).toBeTruthy()
    expect(screen.queryByText(/AWS starts a stopped database again by itself/)).toBeNull()

    await user.click(screen.getByRole('link', { name: /All recommendations/ }))
    await user.selectOptions(await screen.findByLabelText('Type'), 'R7_schedule_rds')
    await user.click(await screen.findByRole('link', { name: /Run non-production database qa-orders-db/ }))
    expect(await screen.findByText('07:00-20:00 MO-FR Europe/London')).toBeTruthy()
    expect(screen.getByText(/AWS starts a stopped database again by itself after 7 days/)).toBeTruthy()

    // Office hours come from the rule settings.
    await user.click(screen.getByRole('link', { name: 'Settings' }))
    const end = await screen.findByLabelText('Office hours end')
    await user.clear(end)
    await user.type(end, '18:00')
    await user.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(true))
    await user.click(screen.getByRole('link', { name: 'Recommendations' }))
    expect(await screen.findAllByRole('link', { name: /07:00-18:00 weekdays, London time/ })).toHaveLength(2)
  })

  it('shows the billing-only findings: Extended Support and idle NAT gateways', async () => {
    const { user } = await connectedWorkspace('thandi@example.com')
    await user.click(screen.getByRole('link', { name: 'Recommendations' }))
    await user.click(await screen.findByRole('link', { name: /reports-db off PostgreSQL 12/ }))
    expect(await screen.findByRole('heading', { name: 'How to fix it' })).toBeTruthy()
    expect(screen.getByText(/Extended Support charge · account 111111111111/)).toBeTruthy()
    expect(screen.getByRole('link', { name: /Open in AWS console/ }).getAttribute('href')).toContain(
      '#database:id=reports-db;is-cluster=false',
    )
    expect(screen.getByText('A version upgrade, so test it on a copy first')).toBeTruthy()
    expect(screen.getByText('Reversible from the snapshot · needs a restart')).toBeTruthy()
    expect(screen.getByText('30 of the last 30')).toBeTruthy()
    expect(screen.getByText(/aws rds create-db-snapshot --db-instance-identifier reports-db/)).toBeTruthy()

    await user.click(screen.getByRole('link', { name: /All recommendations/ }))
    await user.selectOptions(await screen.findByLabelText('Type'), 'R10_idle_nat')
    expect(screen.getAllByRole('link', { name: /\/mo$/ })).toHaveLength(1)
    await user.click(screen.getByRole('link', { name: /Delete idle NAT gateway nat-0d1e2f3a4b5c6d7e8/ }))
    // Scanned with access 2.0.4: no route table sends traffic to it, so no routes risk.
    expect(await screen.findByText('No route tables send traffic to it.')).toBeTruthy()
    expect(screen.queryByText('Route tables may still send traffic to it')).toBeNull()
    expect(screen.getByText('Route tables sending traffic to it')).toBeTruthy()
    expect(screen.getByRole('link', { name: /Open in AWS console/ }).getAttribute('href')).toContain(
      '#NatGatewayDetails:natGatewayId=nat-0d1e2f3a4b5c6d7e8',
    )
  })

  it('shows verified recommendations and their realised savings', async () => {
    const { user } = await connectedWorkspace('ngozi@example.com')
    await user.click(screen.getByRole('link', { name: 'Recommendations' }))
    expect(await screen.findByText('Realised savings')).toBeTruthy()
    expect(await screen.findByText(/^2 verified · .+ estimated$/)).toBeTruthy()

    await user.click(screen.getByLabelText('Show done and dismissed'))
    await user.click(await screen.findByRole('link', { name: /analytics-scratch/ }))
    expect(await screen.findByRole('heading', { name: 'Change verified' })).toBeTruthy()
    expect(screen.getAllByText('Verified').length).toBeGreaterThan(0)
    expect(screen.getByText(/The volume is gp3 now\./)).toBeTruthy()
    expect(screen.getByText(/From your bills: .+ a day over 30 days before the change/)).toBeTruthy()

    await user.click(screen.getByRole('link', { name: /All recommendations/ }))
    await user.click(await screen.findByLabelText('Show done and dismissed'))
    await user.click(await screen.findByRole('link', { name: /198\.51\.100\.7/ }))
    expect(await screen.findByText('Estimated realised savings')).toBeTruthy()
  })

  it('assigns, comments, acts on several at once and changes the rules', async () => {
    const { user } = await connectedWorkspace('kofi@example.com')
    await user.click(screen.getByRole('link', { name: 'Recommendations' }))
    await user.click(await screen.findByRole('link', { name: /build-cache/ }))
    await user.selectOptions(await screen.findByLabelText('Assigned to'), screen.getByRole('option', { name: /^Me/ }))
    expect(await screen.findByText(/assigned it to/)).toBeTruthy()
    await user.type(screen.getByLabelText('Add a comment'), 'Checking with the data team')
    await user.click(screen.getByRole('button', { name: 'Comment' }))
    expect(await screen.findByText('Checking with the data team')).toBeTruthy()

    await user.click(screen.getByRole('link', { name: /All recommendations/ }))
    await user.selectOptions(await screen.findByLabelText('Assigned to'), 'me')
    expect(screen.getAllByRole('link', { name: /\/mo$/ })).toHaveLength(1)
    await user.selectOptions(screen.getByLabelText('Assigned to'), 'anyone')

    const boxes = screen.getAllByRole('checkbox', { name: /^Select / })
    await user.click(boxes[0] as HTMLElement)
    await user.click(boxes[1] as HTMLElement)
    expect(screen.getByText('2 selected')).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Dismiss…' }))
    await user.type(screen.getByLabelText(/Why are you dismissing them/), 'Kept on purpose')
    await user.click(screen.getByRole('button', { name: 'Dismiss' }))
    await waitFor(() => expect(screen.getAllByRole('link', { name: /\/mo$/ })).toHaveLength(8))
    expect(screen.getByRole('link', { name: /Release idle Elastic IP/ })).toBeTruthy()

    await user.click(screen.getByRole('link', { name: 'Settings' }))
    const eip = await screen.findByRole('checkbox', { name: 'Idle Elastic IP' })
    await user.click(eip)
    await user.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(true))
    await user.click(screen.getByRole('link', { name: 'Recommendations' }))
    await screen.findAllByRole('link', { name: /\/mo$/ })
    expect(screen.queryByRole('link', { name: /Release idle Elastic IP/ })).toBeNull()
  })

  it('explores costs by dimension and range', async () => {
    const { user } = await connectedWorkspace('otieno@example.com')
    await user.click(screen.getByRole('link', { name: 'Cost Explorer' }))
    expect(await screen.findByRole('heading', { name: 'Cost Explorer' })).toBeTruthy()
    expect(await screen.findByRole('img', { name: /Daily spend, 30 days/ })).toBeTruthy()
    expect(await screen.findByRole('cell', { name: /Amazon Relational Database Service/ })).toBeTruthy()
    // The service's name and its key are two words to a screen reader too, not
    // "Amazon Relational Database ServiceAmazonRDS" (a margin alone does not separate them).
    expect(screen.getByRole('row', { name: /^Amazon Relational Database Service AmazonRDS \$/ })).toBeTruthy()

    await user.click(screen.getByRole('button', { name: '90 days' }))
    expect(await screen.findByRole('img', { name: /Daily spend, 90 days/ })).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Region' }))
    expect(await screen.findByRole('cell', { name: /af-south-1/ })).toBeTruthy()
  })

  it('exports the cost table and the recommendation list, and lists the exports on Reports', async () => {
    const saved: string[] = []
    URL.createObjectURL = vi.fn(() => 'blob:csv')
    URL.revokeObjectURL = vi.fn()
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      saved.push(this.download)
    })
    const { user } = await connectedWorkspace('amara@example.com')
    await user.click(screen.getByRole('link', { name: 'Cost Explorer' }))
    expect(await screen.findByRole('cell', { name: /Amazon Relational Database Service/ })).toBeTruthy()
    await user.click(await screen.findByRole('button', { name: 'Export CSV' }))
    await waitFor(() => expect(saved).toHaveLength(1))
    expect(saved[0]).toMatch(/^cloudoptics-costs-\d{8}-\d{8}\.csv$/)

    await user.click(screen.getByRole('link', { name: 'Recommendations' }))
    await user.click(await screen.findByRole('button', { name: 'Export CSV' }))
    await waitFor(() => expect(saved).toHaveLength(2))
    expect(saved[1]).toMatch(/^cloudoptics-recommendations-\d{8}\.csv$/)

    await user.click(screen.getByRole('link', { name: 'Reports' }))
    const list = await screen.findByRole('region', { name: 'Your exports' })
    await waitFor(() => expect(list.querySelectorAll('tbody tr')).toHaveLength(2))
    expect(screen.getAllByText('Ready')).toHaveLength(2)
    click.mockRestore()
  })

  it('reviews a previous month on the Cost Explorer', async () => {
    const { api, tenant, user } = await connectedWorkspace('wanjiru@example.com')
    await user.click(screen.getByRole('link', { name: 'Cost Explorer' }))
    expect(await screen.findByRole('heading', { name: 'Forecast' })).toBeTruthy()
    const [, last] = (await api.costMonths(tenant.id)).months
    if (!last) throw new Error('the demo has ended months')
    const name = new Date(`${last.month}-01T00:00:00Z`).toLocaleDateString('en-GB', {
      month: 'long',
      year: 'numeric',
      timeZone: 'UTC',
    })

    await user.selectOptions(await screen.findByLabelText('Month'), last.month)
    expect(await screen.findByText(name, { selector: 'strong' })).toBeTruthy()
    expect(screen.getByText(/The forecast and AWS credits cover the current month only/)).toBeTruthy()
    expect(screen.getByRole('heading', { name: `Daily spend · ${name}` })).toBeTruthy()
    expect(await screen.findByRole('heading', { name: new RegExp(`Spend by service · ${name}`) })).toBeTruthy()
    expect(screen.queryByRole('button', { name: '90 days' })).toBeNull()
    await waitFor(() => expect(screen.queryByRole('heading', { name: 'Forecast' })).toBeNull())
    const report = screen.getByRole('link', { name: `Open the ${name} report` })
    expect(report.getAttribute('href')).toBe(`/reports?month=${last.month}`)
    // Back to this month: the forecast returns.
    await user.selectOptions(screen.getByLabelText('Month'), '')
    expect(await screen.findByRole('heading', { name: 'Forecast' })).toBeTruthy()
  })

  it('lets admins reload a connection’s bills, once an hour', async () => {
    const { user } = await connectedWorkspace('baraka@example.com')
    await user.click(screen.getByRole('link', { name: 'Connections' }))
    await user.click(await screen.findByRole('button', { name: 'Reload bills…' }))
    expect(screen.getByText(/open a support case/)).toBeTruthy()
    expect(screen.getByRole('option', { name: 'All months in the export' })).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Reload' }))
    expect(await screen.findByText(/Bills reloaded: all months in the export/)).toBeTruthy()
    expect(screen.getAllByText(/: Reloaded$/).length).toBeGreaterThan(0)
    expect(screen.getAllByText(/: Unchanged/).length).toBeGreaterThan(0)
    expect(screen.getByText(/You can reload again after/)).toBeTruthy()
    expect((screen.getByRole('button', { name: 'Reload' }) as HTMLButtonElement).disabled).toBe(true)
  })

  it('FXT-AC6 forecasts next month at today\'s rate and at a stressed rate, 15% weaker unless changed, and says what changed', async () => {
    const { api } = renderApp('/sign-in')
    await api.signIn('kemi@example.com')
    const tenant = await api.createTenant({ name: 'Abuja Apps', countryCode: 'NG' })
    const setup = await api.createConnection(tenant.id, {
      awsAccountId: '565656565656',
      accountType: 'standalone',
      createCurExport: true,
    })
    await api.validateConnection(tenant.id, setup.connection.id)
    // This viewer reads amounts in naira (CUR AC3).
    await api.updateMe('NGN')
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Work email'), 'kemi@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    // The Overview says what changed most this month, in the viewer's currency only.
    expect(await screen.findByRole('heading', { name: 'What changed' })).toBeTruthy()
    expect(
      await screen.findByText(/^Amazon Elastic Compute Cloud in eu-west-1 rose ₦[\d,.]+ \(\+\d+%\) mainly due to EU-BoxUsage:m5\.xlarge\.$/),
    ).toBeTruthy()
    expect(screen.getByText(/^Amazon Simple Storage Service in eu-west-1 fell/)).toBeTruthy()

    await user.click(screen.getByRole('link', { name: /Cost Explorer/ }))
    expect(await screen.findByRole('heading', { name: 'Forecast' })).toBeTruthy()
    const forecast = await api.costForecast(tenant.id)
    expect(forecast.months).toHaveLength(3)
    const nextMonth = forecast.months[0] ?? { amount: 0 }
    // Next month at today's rate and at the stressed rate, 15% weaker to start with: 1,530.25 x 1.15.
    // The amounts are the server's (POST /fx/show): the page lays them out and never converts.
    const usd = String(nextMonth.amount)
    const [today, stressed, tenWeaker] = (
      await api.showMoney(tenant.id, [{ usd }, { usd, move: 15 }, { usd, move: 10 }])
    ).amounts
    // The label names the formula (review r2 item 10): 15% more naira per dollar.
    expect(screen.getByText('Stressed rate: 15% more naira per dollar')).toBeTruthy()
    expect(screen.getByText(/stressed 1 USD = NGN 1,759\.7875\b/)).toBeTruthy()
    const amountToday = showMoney(today!, 'NGN')
    expect(amountToday).toMatch(/^₦[\d,]+\.\d{2}$/)
    expect(screen.getAllByText(amountToday).length).toBeGreaterThan(0)
    expect(screen.getAllByText(showMoney(stressed!, 'NGN')).length).toBeGreaterThan(0)
    // The person sets their own: 10% weaker.
    const percent = screen.getByLabelText('Movement in percent')
    await user.clear(percent)
    await user.type(percent, '10')
    expect(await screen.findByText('Stressed rate: 10% more naira per dollar')).toBeTruthy()
    expect(screen.getByText(/stressed 1 USD = NGN 1,683\.275\b/)).toBeTruthy()
    expect((await screen.findAllByText(showMoney(tenWeaker!, 'NGN'))).length).toBeGreaterThan(0)
    expect(screen.getByText(/from usage change and .* from FX change/)).toBeTruthy()
    expect(screen.getAllByRole('heading', { name: 'What changed' })).toHaveLength(1)
  })

  it('FXT-AC2 FXT-AC3 FXT-AC4 FXT-AC7 an admin enters the rate paid; naira readers get three bases and the month\'s gap', async () => {
    const { api } = renderApp('/sign-in')
    await api.signIn('bola@example.com')
    const tenant = await api.createTenant({ name: 'Ikeja Infra', countryCode: 'NG' })
    expect(tenant.paidInCurrency).toBe('NGN')
    const setup = await api.createConnection(tenant.id, {
      awsAccountId: '565656565657',
      accountType: 'standalone',
      createCurExport: true,
    })
    await api.validateConnection(tenant.id, setup.connection.id)
    await api.updateMe('NGN')
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Work email'), 'bola@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    // No rate paid yet: one basis, so nothing to pick.
    expect(await screen.findByRole('heading', { name: 'Overview' })).toBeTruthy()
    expect(screen.queryByLabelText('NGN at')).toBeNull()
    // Next month's forecast at today's official rate, as the server shows it.
    await user.click(screen.getByRole('link', { name: /Cost Explorer/ }))
    expect(await screen.findByRole('heading', { name: 'Forecast' })).toBeTruthy()
    const next = String((await api.costForecast(tenant.id)).months[0]!.amount)
    const [atOfficial] = (await api.showMoney(tenant.id, [{ usd: next }])).amounts
    expect(atOfficial!.estimated).toBe(false)
    expect((await screen.findAllByText(showMoney(atOfficial!, 'NGN'))).length).toBeGreaterThan(0)

    // AC2: the admin enters last month's rate from the statement; who and when are kept.
    const last = (await api.costMonths(tenant.id)).months.find((m) => m.state !== 'current')!
    await user.click(screen.getByRole('link', { name: 'Settings' }))
    expect(await screen.findByRole('heading', { name: 'Rate you paid' })).toBeTruthy()
    const month = screen.getByLabelText('Month')
    await user.clear(month)
    await user.type(month, last.month)
    await user.type(screen.getByLabelText('NGN per 1 USD'), '1600')
    await user.click(screen.getByRole('button', { name: 'Save rate' }))
    const list = await screen.findByRole('list', { name: 'Rates you paid' })
    expect(within(list).getByText(/Entered by bola@example\.com on/)).toBeTruthy()
    // The rate as the API keeps it: a decimal string, six places (never a float, review B1).
    expect((await api.ratesPaid(tenant.id)).months).toMatchObject([{ month: last.month, rate: '1600.000000', currency: 'NGN' }])
    expect(within(list).getByText(/1 USD = NGN 1,600\.00/)).toBeTruthy()

    // AC3: the naira view now offers three bases, rate paid first and chosen.
    await user.click(screen.getByRole('link', { name: 'Overview' }))
    const basis = (await screen.findByLabelText('NGN at')) as HTMLSelectElement
    expect([...basis.options].map((o) => o.text)).toEqual(['Rate you paid', 'Official rate', 'Market rate'])
    expect(basis.value).toBe('paid')
    // AC7: this month has no rate paid yet, so it reads at the market rate, marked estimated.
    // The demo's market rate is 3% above its official one: 1,530.25 x 1.03 = 1,576.1575.
    expect(await screen.findByText('1 USD = ≈NGN 1,576.1575')).toBeTruthy()
    expect(screen.getByText(/Market rate set by Cloudoptics staff · .* \(estimated\)/)).toBeTruthy()
    // Amounts shown before move to the new basis at once: the forecast now reads at the
    // market rate, estimated (the page's store of shown amounts is forgotten on saving).
    await user.click(screen.getByRole('link', { name: /Cost Explorer/ }))
    const [atMarket] = (await api.showMoney(tenant.id, [{ usd: next }])).amounts
    expect(atMarket!.estimated).toBe(true)
    expect((await screen.findAllByText(showMoney(atMarket!, 'NGN'))).length).toBeGreaterThan(0)
    expect(screen.queryByText(showMoney(atOfficial!, 'NGN'))).toBeNull()

    // AC4: last month's gap against the official rate, in naira.
    await user.selectOptions(await screen.findByLabelText('Month'), last.month)
    // The bill times (1,600 - 1,530.25), exact, rounded once half to even: no float on the way.
    const gap = formatAmount(decText(roundHalfEven(mulDec(parseDec(String(last.total)), parseDec('69.75')), 2)), 'NGN')
    expect(
      await screen.findByText(
        new RegExp(`^You paid ${gap.replace(/[.]/g, '\\.')} more than the official rate \\(NGN 1,600\\.00 per USD against NGN 1,530\\.25 on average\\)\\.$`),
      ),
    ).toBeTruthy()

    // A reader can pick another basis; it is saved for them.
    await user.selectOptions(screen.getByLabelText('NGN at'), 'official')
    await waitFor(async () => expect((await api.me()).fxBasis).toBe('official'))
  })

  it('FXT-AC2 FXT-AC3 r2 a rate far from the official average waits for the admin to confirm it, and budgets name the rate they are checked at', async () => {
    const { api } = renderApp('/sign-in')
    await api.signIn('kemi@example.com')
    const tenant = await api.createTenant({ name: 'Yaba Yards', countryCode: 'NG' })
    const setup = await api.createConnection(tenant.id, {
      awsAccountId: '575757575758',
      accountType: 'standalone',
      createCurExport: true,
    })
    await api.validateConnection(tenant.id, setup.connection.id)
    await api.createBudget(tenant.id, {
      name: 'Naira cap',
      scope: { type: 'tenant', accounts: [] },
      amount: 1530250,
      currency: 'NGN',
      thresholds: [{ kind: 'actual', percent: 100 }],
      recipients: { users: [], emails: [] },
    })
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Work email'), 'kemi@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    // Review r2 item 5: the card says which rate the budget is checked at.
    await user.click(await screen.findByRole('link', { name: /Budgets/ }))
    expect(await screen.findByText('Checked at the official rate: 1 USD = NGN 1,530.25')).toBeTruthy()

    // Review r2 item 6: the month's official average sits next to the rate typed.
    await user.click(screen.getByRole('link', { name: 'Settings' }))
    expect(await screen.findByRole('heading', { name: 'Rate you paid' })).toBeTruthy()
    expect(await screen.findByText(/^Official average for \w+ \d{4}: NGN 1,530\.25$/)).toBeTruthy()
    // 5,000 is more than 50% above it (a slipped digit?): held back until the admin confirms.
    await user.type(screen.getByLabelText('NGN per 1 USD'), '5000')
    await user.click(screen.getByRole('button', { name: 'Save rate' }))
    expect(await screen.findByText(/more than 50% away from .* official average of NGN 1,530\.25\./)).toBeTruthy()
    expect((await api.ratesPaid(tenant.id)).months).toEqual([])
    await user.click(screen.getByRole('button', { name: 'Save anyway' }))
    const list = await screen.findByRole('list', { name: 'Rates you paid' })
    expect(within(list).getByText(/1 USD = NGN 5,000\.00/)).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Save anyway' })).toBeNull()

    // The budget now reads this month's rate paid, the workspace's default basis.
    await user.click(screen.getByRole('link', { name: /Budgets/ }))
    expect(await screen.findByText('Checked at the rate you paid: 1 USD = NGN 5,000.00')).toBeTruthy()
    // Rounded once, half to even, to the minor unit, as the API does (review r3): 1,530,250 / 5,000.
    expect((await api.listBudgets(tenant.id))[0]).toMatchObject({
      rate: 5000,
      rateBasis: 'paid',
      rateEstimated: false,
      rateWords: 'the rate you paid',
      amountUsd: 306.05,
    })
  })

  it('FXT r3 a budget without a rate paid or market rate is checked at the official rate in words; with no rate at all it says it sends no alerts', async () => {
    const { api, user } = await connectedWorkspace('ngozi@example.com')
    const words = 'the official rate (estimated: no rate paid for December 2026 and no recent market rate)'
    const common = {
      scope: { type: 'tenant' as const, accounts: [] },
      recipients: { users: [], emails: [] },
      isActive: true,
      createdAt: '2026-12-01T00:00:00Z',
      period: '2026-12-01',
      dataThrough: '2026-12-24',
      actualUsd: 1100,
      forecast: null,
      forecastUsd: null,
      forecastPercent: null,
    }
    vi.spyOn(api, 'listBudgets').mockResolvedValue([
      {
        ...common,
        id: 'b-official',
        name: 'Lagos',
        amount: 1000000,
        currency: 'NGN',
        status: 'over',
        rate: 1500,
        rateBasis: 'official',
        rateEstimated: true,
        rateWords: words,
        amountUsd: 666.67,
        actual: 1650000,
        actualPercent: 165,
        thresholds: [{ kind: 'actual', percent: 100, crossed: true, alerted: true }],
      },
      {
        ...common,
        id: 'b-none',
        name: 'Nairobi',
        amount: 100000,
        currency: 'KES',
        status: 'no_rate',
        rate: null,
        rateBasis: null,
        rateEstimated: false,
        rateWords: null,
        amountUsd: null,
        actual: null,
        actualPercent: null,
        thresholds: [{ kind: 'actual', percent: 100, crossed: false, alerted: false }],
      },
    ])
    await user.click(screen.getByRole('link', { name: /Budgets/ }))
    expect(await screen.findByText(`Checked at ${words}: 1 USD = NGN 1,500.00`)).toBeTruthy()
    expect(
      screen.getByText(/^There is no KES exchange rate for today, so this budget is not checked and sends no alerts\. Spend so far is .*1,100\.00\.$/),
    ).toBeTruthy()
    expect(screen.getByText('No exchange rate')).toBeTruthy()
    expect(screen.getAllByText(/^Checked at /)).toHaveLength(1)
  })

  it('lets admins invite people and cancel invites in settings', async () => {
    const { user } = await connectedWorkspace('chidi@example.com')
    await user.click(screen.getByRole('link', { name: 'Settings' }))
    expect(await screen.findByRole('heading', { name: 'Members' })).toBeTruthy()
    expect(screen.getByRole('combobox', { name: 'Role for chidi@example.com' })).toBeTruthy()
    await user.type(screen.getByLabelText('Invite by email'), 'Claude-Review@Example.com')
    await user.click(screen.getByRole('button', { name: 'Invite' }))
    expect(await screen.findByText(/Invited claude-review@example.com/)).toBeTruthy()
    expect(await screen.findByText(/claude-review@example.com · viewer/)).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Cancel invite' }))
    await waitFor(() => expect(screen.queryByText(/claude-review@example.com · viewer/)).toBeNull())
  })

  it('shows the audit log to admins in settings', async () => {
    const { user } = await connectedWorkspace('amina@example.com')
    await user.click(screen.getByRole('link', { name: 'Settings' }))
    expect(await screen.findByRole('heading', { name: 'Audit log' })).toBeTruthy()
    expect(await screen.findByText(/Created the workspace/)).toBeTruthy()
    expect(screen.getByText(/Connected an AWS account/)).toBeTruthy()
    expect(screen.getByText('pending → healthy')).toBeTruthy()
  })

  it('lets admins set up a connection again, disconnect it and reconnect it', async () => {
    const { api, tenant, user } = await connectedWorkspace('folake@example.com')
    await user.click(screen.getByRole('link', { name: 'Connections' }))
    expect(await screen.findByText('AWS account 343434343434')).toBeTruthy()

    await user.click(screen.getByRole('button', { name: 'Set up again' }))
    expect(await screen.findByRole('heading', { name: 'Move to the single CloudOptics stack' })).toBeTruthy()
    expect(screen.getByText('Sign in to AWS account 343434343434')).toBeTruthy()
    await user.click(screen.getByRole('link', { name: 'Back to Connections' }))
    await user.click(await screen.findByRole('link', { name: 'Connections' }))
    await user.click(await screen.findByRole('button', { name: 'Disconnect…' }))
    expect(screen.getByText(/Disconnect AWS account 343434343434\?/)).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Disconnect' }))
    expect(await screen.findByText(/Disconnected\. Cloudoptics no longer reads this account/)).toBeTruthy()
    const [gone] = await api.listConnections(tenant.id)
    expect(gone?.status).toBe('disconnected')

    const before = (await api.getSetup(tenant.id, gone!.id)).externalId
    await user.click(screen.getByRole('button', { name: 'Reconnect' }))
    expect(await screen.findByRole('heading', { name: 'Move to the single CloudOptics stack' })).toBeTruthy()
    const [conn] = await api.listConnections(tenant.id)
    expect(conn?.status).toBe('pending')
    expect((await api.getSetup(tenant.id, conn!.id)).externalId).not.toBe(before)
  })

  it('offers connections on the older stacks a move to the single stack', async () => {
    const { user } = await connectedWorkspace('amara@example.com')
    await user.click(screen.getByRole('link', { name: 'Connections' }))
    expect(await screen.findByText('Move to the single CloudOptics stack')).toBeTruthy()
    expect(screen.getByText(/covers your bill, recommendations and this account/)).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Move to the single stack' }))
    expect(await screen.findByRole('heading', { name: 'Move to the single CloudOptics stack' })).toBeTruthy()
    expect(screen.getByText(/Cloudoptics removes the old stacks for you/i)).toBeTruthy()
    expect(screen.getByRole('link', { name: /Open AWS and connect/ })).toBeTruthy()
    await user.click(screen.getByText('Prefer to deploy the template yourself?'))
    expect(screen.getByRole('link', { name: /Download template/ }).getAttribute('href')).toMatch(
      /cloudoptics-access\.yaml$/,
    )
  })

  it('offers payer accounts on the older stacks the whole organization in one move', async () => {
    const { api } = renderApp('/sign-in')
    await api.signIn('kofi@example.com')
    const tenant = await api.createTenant({ name: 'Accra Apps', countryCode: 'GH' })
    const setup = await api.createConnection(tenant.id, {
      awsAccountId: '565656565656',
      accountType: 'management',
      createCurExport: true,
    })
    await api.validateConnection(tenant.id, setup.connection.id)
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Work email'), 'kofi@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('link', { name: 'Connections' }))
    expect(await screen.findByText(/every account in your organization/)).toBeTruthy()
  })

  it('shows resource access once on the single stack', async () => {
    const { api } = renderApp('/sign-in')
    await api.signIn('efua@example.com')
    const tenant = await api.createTenant({ name: 'Tema Tech', countryCode: 'GH' })
    const link = await api.createIntent(tenant.id)
    const intent = await api.getIntent(tenant.id, link.intent.id)
    expect(intent.status).toBe('connected')
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Work email'), 'efua@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('link', { name: 'Connections' }))
    expect(await screen.findByText(/Resource access in this account/)).toBeTruthy()
    expect(screen.queryByText('Move to the single CloudOptics stack')).toBeNull()

    // With access everywhere, admins can still scan straight away and see what it found.
    await user.click(screen.getByRole('button', { name: 'Scan now' }))
    expect(await screen.findByText(/Last scan .*: 12 resources in 17 regions across 1 of 1 accounts/)).toBeTruthy()

    // A scan still running shows its progress, also after leaving the page and coming back.
    const real = api.resourceSummary.bind(api)
    const running = vi.spyOn(api, 'resourceSummary').mockImplementation(async (t) => {
      const summary = await real(t)
      return {
        ...summary,
        scans: summary.scans.map((s) => ({ ...s, status: 'running' as const, progress: { regionsDone: 10, regionsTotal: 34 } })),
      }
    })
    await user.click(screen.getByRole('link', { name: 'Overview' }))
    await user.click(await screen.findByRole('link', { name: 'Connections' }))
    expect(await screen.findByText('Scanning resources: 10 of 34 regions')).toBeTruthy()
    expect(screen.getByRole('progressbar', { name: 'Resource scan' }).getAttribute('aria-valuenow')).toBe('29')
    expect((screen.getByRole('button', { name: 'Scanning…' }) as HTMLButtonElement).disabled).toBe(true)
    await user.click(screen.getByRole('link', { name: 'Overview' }))
    await user.click(await screen.findByRole('link', { name: 'Connections' }))
    expect(await screen.findByText('Scanning resources: 10 of 34 regions')).toBeTruthy()

    // When it finishes, the page shows the result without a reload.
    running.mockRestore()
    expect(
      await screen.findByText(/Last scan .*: 12 resources/, undefined, { timeout: 5_000 }),
    ).toBeTruthy()
    expect(screen.queryByRole('progressbar')).toBeNull()
  })

  it('notices a stack update without reloading the page, and refreshes on request', async () => {
    const { api } = renderApp('/sign-in')
    await api.signIn('efua@example.com')
    const tenant = await api.createTenant({ name: 'Tema Tech', countryCode: 'GH' })
    const link = await api.createIntent(tenant.id)
    const intent = await api.getIntent(tenant.id, link.intent.id)
    expect(intent.status).toBe('connected')
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Work email'), 'efua@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('link', { name: 'Connections' }))
    expect(await screen.findByText(/Resource access in this account/)).toBeTruthy()
    expect(screen.queryByText('Move to the single CloudOptics stack')).toBeNull()

    // An update is offered while AWS is still updating the stack ...
    const real = api.getSetup.bind(api)
    let updated = false
    vi.spyOn(api, 'getSetup').mockImplementation(async (t, c) => {
      const s = await real(t, c)
      return updated ? s : { ...s, updateAvailable: true, latestStackVersion: '9.9.9' }
    })
    await user.click(screen.getByRole('button', { name: 'Refresh' }))
    expect(await screen.findByText('Update Cloudoptics access to version 9.9.9')).toBeTruthy()
    // ... and once it is done, Refresh (or the page's own check) shows it without a reload.
    updated = true
    const calls = vi.spyOn(api, 'listConnections')
    await user.click(screen.getByRole('button', { name: 'Refresh' }))
    expect(await screen.findByText(/Cloudoptics access is up to date/)).toBeTruthy()
    expect(calls).toHaveBeenCalled()
    expect(screen.getByText(/^Updated /)).toBeTruthy()
  })

  it('an optional split data update says what it adds and links to the split', async () => {
    const { api } = renderApp('/sign-in')
    await api.signIn('efua@example.com')
    const tenant = await api.createTenant({ name: 'Tema Tech', countryCode: 'GH' })
    const link = await api.createIntent(tenant.id)
    await api.getIntent(tenant.id, link.intent.id)
    const note =
      'This update is optional. It lets you add AWS split cost data (containers and NAT gateway traffic) to your bill export.'
    const real = api.getSetup.bind(api)
    vi.spyOn(api, 'getSetup').mockImplementation(async (t, c) => ({
      ...(await real(t, c)),
      latestStackVersion: '2.2.0',
      updateAvailable: true,
      updateOptional: true,
      updateNote: note,
      updateAddsSplit: true,
    }))
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Work email'), 'efua@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('link', { name: 'Connections' }))
    expect(await screen.findByText('Optional update to version 2.2.0')).toBeTruthy()
    expect(screen.getByText(note)).toBeTruthy()
    expect(screen.getByText(/If you don't update, you lose nothing\./)).toBeTruthy()
    expect(screen.queryByText(/A newer version of the/)).toBeNull()
    expect(screen.getByRole('link', { name: 'Container and NAT gateway costs from AWS' })).toBeTruthy()
  })

  it('an optional update for scaling reads only does not point to the split data', async () => {
    const { api } = renderApp('/sign-in')
    await api.signIn('efua@example.com')
    const tenant = await api.createTenant({ name: 'Tema Tech', countryCode: 'GH' })
    const link = await api.createIntent(tenant.id)
    await api.getIntent(tenant.id, link.intent.id)
    const note =
      'This update is optional. It lets the application map read how your servers, containers and functions scale, so Cloudoptics can suggest how to run them for less. It changes only the application map role.'
    const real = api.getSetup.bind(api)
    vi.spyOn(api, 'getSetup').mockImplementation(async (t, c) => ({
      ...(await real(t, c)),
      latestStackVersion: '2.3.0',
      updateAvailable: true,
      updateOptional: true,
      updateNote: note,
      updateAddsSplit: false,
    }))
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Work email'), 'efua@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('link', { name: 'Connections' }))
    expect(await screen.findByText('Optional update to version 2.3.0')).toBeTruthy()
    expect(screen.getByText(note)).toBeTruthy()
    expect(screen.getByText(/If you don't update, you lose nothing\./)).toBeTruthy()
    expect(screen.queryByRole('link', { name: 'Container and NAT gateway costs from AWS' })).toBeNull()
  })

  it('an optional update without a note draws no empty paragraph', async () => {
    const { api } = renderApp('/sign-in')
    await api.signIn('efua@example.com')
    const tenant = await api.createTenant({ name: 'Tema Tech', countryCode: 'GH' })
    const link = await api.createIntent(tenant.id)
    await api.getIntent(tenant.id, link.intent.id)
    const real = api.getSetup.bind(api)
    vi.spyOn(api, 'getSetup').mockImplementation(async (t, c) => ({
      ...(await real(t, c)),
      latestStackVersion: '2.2.0',
      updateAvailable: true,
      updateOptional: true,
      updateNote: null,
    }))
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Work email'), 'efua@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    await user.click(await screen.findByRole('link', { name: 'Connections' }))
    const title = await screen.findByText('Optional update to version 2.2.0')
    const paragraphs = [...title.parentElement!.querySelectorAll('p')]
    expect(paragraphs.filter((p) => !p.textContent?.trim())).toEqual([])
  })

})
