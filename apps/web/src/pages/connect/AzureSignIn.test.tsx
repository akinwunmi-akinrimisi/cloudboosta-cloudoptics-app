import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ReactNode } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { DemoApi } from '../../api/demo'
import { demoAzurePlan } from '../../api/demoAzure'
import type { Api, AzureSignInApplied, AzureSignInScopes } from '../../api/types'
import { ApiError } from '../../api/types'
import { ApiProvider } from '../../app/context'
import { createAppRouter } from '../../app/router'
import AzureConnect from './AzureConnect'
import { AZURE_SIGN_IN_KEY, AzureSignInFlow, azureBrowser } from './AzureSignIn'

// These tests drive the other clouds' wizards through the picker, so they open it up as it will be
// once those clouds go live. providers.incoming.test.tsx covers the "Incoming feature" state.
vi.mock('../../lib/providers', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/providers')>()),
  isIncoming: () => false,
}))


const SUB = '3f1c2d3e-4b5a-4c6d-8e7f-901a2b3c4d5e'
const DEPLOY = 'https://portal.azure.com/#create/Microsoft.Template/uri/https%3A%2F%2Fexample'

function wrap(api: Partial<Api>, children: ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <ApiProvider api={api as Api}>
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    </ApiProvider>,
  )
}

const ON = { azureSignIn: vi.fn(async () => ({ enabled: true, deployUrl: DEPLOY, templateUrl: 'https://example' })) }
const SCOPES: AzureSignInScopes = {
  session: 'session-handle-0123456789',
  directoryId: '8f1c2d3e-4b5a-4c6d-8e7f-901a2b3c4d5e',
  subscriptions: [{ id: SUB, name: 'Production', state: 'Enabled' }],
  billingAccounts: [],
}

describe('Connect Azure: the connect page', () => {
  const go = vi.spyOn(azureBrowser, 'go').mockImplementation(() => {})
  afterEach(() => {
    go.mockClear()
    sessionStorage.clear()
  })

  it('makes signing in the main way and keeps the manual path and template folded away', async () => {
    const startAzureSignIn = vi.fn(async () => ({ authorizeUrl: 'https://login.microsoftonline.com/organizations/x' }))
    wrap({ ...ON, startAzureSignIn }, <AzureConnect tenantId="t1" />)
    const button = await screen.findByRole('button', { name: 'Connect Azure' })
    expect(screen.getByRole('heading', { level: 1, name: 'Connect Azure' })).toBeTruthy()
    const manual = screen.getByText('Set it up yourself').closest('details')
    expect(manual?.open).toBe(false)
    expect(manual?.contains(screen.getByLabelText('Directory (tenant) ID'))).toBe(true)
    expect(within(manual as HTMLElement).getByRole('link', { name: /Deploy to Azure/ }).getAttribute('href')).toBe(DEPLOY)
    await userEvent.setup().click(button)
    await waitFor(() => expect(go).toHaveBeenCalledWith('https://login.microsoftonline.com/organizations/x'))
    expect(sessionStorage.getItem(AZURE_SIGN_IN_KEY)).toBe('t1')
    expect(screen.getByRole('button', { name: 'Opening Microsoft…' })).toBeTruthy()
  })

  it('without the app configured, shows only the manual form', async () => {
    wrap(
      { azureSignIn: async () => ({ enabled: false, deployUrl: DEPLOY, templateUrl: '' }) },
      <AzureConnect tenantId="t1" />,
    )
    expect(await screen.findByRole('heading', { name: 'Connect your Azure subscription' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Connect Azure' })).toBeNull()
  })
})

describe('Connect Azure: back from Microsoft', () => {
  beforeEach(() => sessionStorage.clear())

  it('says when the user did not approve', () => {
    wrap(ON, <AzureSignInFlow tenantId="t1" back={{ error: 'access_denied' }} onConnected={() => {}} />)
    expect(screen.getByRole('alert').textContent).toContain('Not approved in Microsoft. Nothing was changed in Azure.')
    expect(screen.getByRole('button', { name: 'Connect Azure' })).toBeTruthy()
  })

  it('a refused step shows the plain reason, what was done and the way to send it to an admin', async () => {
    const plan = demoAzurePlan({ scopeType: 'subscription', subscriptionId: SUB }, DEPLOY)
    const failed: AzureSignInApplied = {
      status: 'failed',
      code: 'missing_role_rights',
      message: "Your account can't assign roles on this subscription. Ask an Owner, or send this to your admin.",
      steps: plan.steps.map((s, i) => ({
        ...s,
        status: i === 0 ? 'failed' : 'pending',
        result: i === 0 ? 'refused' : null,
        at: null,
      })),
      connection: null,
    }
    const api = {
      ...ON,
      finishAzureSignIn: vi.fn(async () => SCOPES),
      planAzureSignIn: vi.fn(async () => plan),
      applyAzureSignIn: vi.fn(async () => failed),
      azureSignInProgress: vi.fn(async () => ({ steps: [] })),
    }
    wrap(api, <AzureSignInFlow tenantId="t1" back={{ code: 'c', state: 's'.repeat(30) }} onConnected={() => {}} />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Continue' }))
    expect(api.planAzureSignIn).toHaveBeenCalledWith('t1', SCOPES.session, {
      scopeType: 'subscription',
      subscriptionId: SUB,
      billingAccountId: null,
    })
    expect(await screen.findByRole('heading', { name: "We'll create" })).toBeTruthy()
    const list = screen.getByRole('list', { name: 'What Create makes' })
    expect(within(list).getByText('Reader role for Cloudoptics')).toBeTruthy()
    expect(within(list).getByText('Daily FOCUS cost export cloudoptics-focus')).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Create' }))
    expect(await screen.findByRole('heading', { name: 'Not finished' })).toBeTruthy()
    expect(screen.getByRole('alert').textContent).toContain("Your account can't assign roles on this subscription")
    expect(screen.getByText('Send this to your admin')).toBeTruthy()
    expect(screen.getByText(plan.principalId)).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Sign in and try again' })).toBeTruthy()
    // The state was sent once only.
    expect(api.finishAzureSignIn).toHaveBeenCalledTimes(1)
  })

  it('an expired sign-in says so', async () => {
    const api = {
      ...ON,
      finishAzureSignIn: vi.fn(async () => {
        throw new ApiError(400, 'This sign-in has expired or was already used. Click Connect Azure again.')
      }),
    }
    wrap(api, <AzureSignInFlow tenantId="t1" back={{ code: 'c', state: 's'.repeat(30) }} onConnected={() => {}} />)
    expect((await screen.findByRole('alert')).textContent).toContain('expired or was already used')
  })

  it('in the demo: sign in, pick, plan, Create with live steps, then Check access', async () => {
    const api = new DemoApi(0)
    const user = userEvent.setup()
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const router = createAppRouter({ api, queryClient }, createMemoryHistory({ initialEntries: ['/'] }))
    render(
      <ApiProvider api={api}>
        <QueryClientProvider client={queryClient}>
          <RouterProvider router={router} />
        </QueryClientProvider>
      </ApiProvider>,
    )
    await user.type(await screen.findByLabelText('Work email'), 'ada@example.com')
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    await user.type(await screen.findByLabelText('Company or team name'), 'Nairobi Nimbus')
    await user.click(screen.getByRole('button', { name: 'Create workspace' }))
    await screen.findByRole('heading', { name: 'Connect your AWS account' })
    await user.click(screen.getByRole('radio', { name: /^Azure/ }))
    const go = vi.spyOn(azureBrowser, 'go').mockImplementation((url) => {
      const search = Object.fromEntries(new URLSearchParams(url.split('?')[1]))
      void router.navigate({ to: '/connect/azure/callback', search })
    })
    await user.click(await screen.findByRole('button', { name: 'Connect Azure' }))
    expect(await screen.findByRole('heading', { name: 'What to connect' })).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Continue' }))
    expect(await screen.findByRole('heading', { name: "We'll create" })).toBeTruthy()
    await user.click(screen.getByRole('button', { name: 'Create' }))
    expect(await screen.findByRole('heading', { name: 'Created' })).toBeTruthy()
    const log = screen.getByRole('list', { name: 'What Cloudoptics did' })
    expect(within(log).getAllByText('Done').length).toBe(10)
    await user.click(screen.getByRole('button', { name: 'Check access' }))
    expect(await screen.findByRole('heading', { name: 'Connected' })).toBeTruthy()
    go.mockRestore()
  })

  it('the demo keeps states single-use and per workspace', async () => {
    const demo = new DemoApi(0)
    await demo.signIn('ngozi@example.com')
    const tenant = await demo.createTenant({ name: 'Abuja Analytics', countryCode: 'NG' })
    const { authorizeUrl } = await demo.startAzureSignIn(tenant.id)
    expect(authorizeUrl).toMatch(/^#\/connect\/azure\/callback\?code=demo&state=demo/)
    const state = new URLSearchParams(authorizeUrl.split('?')[1]).get('state') ?? ''
    const other = await demo.createTenant({ name: 'Other', countryCode: 'NG' })
    await expect(demo.finishAzureSignIn(other.id, 'demo', state)).rejects.toThrow(/expired or was already used/)
    const scopes = await demo.finishAzureSignIn(tenant.id, 'demo', state)
    await expect(demo.finishAzureSignIn(tenant.id, 'demo', state)).rejects.toThrow(/expired/)
    await expect(demo.applyAzureSignIn(tenant.id, scopes.session)).rejects.toThrow(/sign in again/)
    await demo.planAzureSignIn(tenant.id, scopes.session, { scopeType: 'subscription', subscriptionId: SUB })
    const done = await demo.applyAzureSignIn(tenant.id, scopes.session)
    expect(done.status).toBe('done')
    await expect(demo.applyAzureSignIn(tenant.id, scopes.session)).rejects.toThrow(/already used/)
  })
})
