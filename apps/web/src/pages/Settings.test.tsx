import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { DemoApi } from '../api/demo'
import type { Tenant } from '../api/types'
import { demoCloudWatch } from '../api/demoDeploy'
import { ApiProvider } from '../app/context'
import { createAppRouter } from '../app/router'
import { WORDING } from './applications/screenWords'

const ACCOUNT = '565656565656'

async function signedIn(name = 'Kampala Kloud') {
  const api = new DemoApi(0)
  await api.signIn('grace@example.com')
  const tenant = await api.createTenant({ name, countryCode: 'UG' })
  const setup = await api.createConnection(tenant.id, {
    awsAccountId: ACCOUNT,
    accountType: 'standalone',
    createCurExport: true,
  })
  await api.validateConnection(tenant.id, setup.connection.id)
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = createAppRouter({ api, queryClient }, createMemoryHistory({ initialEntries: ['/overview'] }))
  render(
    <ApiProvider api={api}>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </ApiProvider>,
  )
  await screen.findByRole('heading', { name: 'Overview' })
  return { api, tenant, connectionId: setup.connection.id, user: userEvent.setup(), router }
}

describe('Settings', () => {
  beforeEach(() => localStorage.clear())

  it('has a sub-nav for every section, and Connections on its own page', async () => {
    const { user, router } = await signedIn()
    await user.click(screen.getByRole('link', { name: 'Settings' }))
    const nav = await screen.findByRole('navigation', { name: 'Settings' })
    expect(within(nav).getAllByRole('link').map((l) => l.textContent)).toEqual([
      'Cloud connections',
      'Users & roles',
      'Notifications',
      'Preferences',
      'Security',
      'Workspace',
    ])
    for (const id of ['users', 'notifications', 'preferences', 'security', 'workspace']) {
      expect(document.getElementById(`settings-${id}`)).toBeTruthy()
    }
    await user.click(within(nav).getByRole('link', { name: 'Workspace' }))
    await waitFor(() => expect(router.state.location.search).toEqual({ section: 'workspace' }))
    await user.click(within(nav).getByRole('link', { name: 'Cloud connections' }))
    expect(await screen.findByText(`AWS account ${ACCOUNT}`)).toBeTruthy()
    expect(screen.getByRole('navigation', { name: 'Settings' })).toBeTruthy()
  })

  it('renames the workspace', async () => {
    const { api, tenant, user } = await signedIn()
    await user.click(screen.getByRole('link', { name: 'Settings' }))
    const name = await screen.findByLabelText('Name')
    await user.clear(name)
    await user.type(name, 'Kampala Cloud')
    await user.click(screen.getByRole('button', { name: 'Save name' }))
    await waitFor(async () => expect((await api.getTenant(tenant.id)).name).toBe('Kampala Cloud'))
    expect(await screen.findByText('Saved.')).toBeTruthy()
  })

  it('deletes a disconnected account’s data after the typed account ID, and keeps the record', async () => {
    const { api, tenant, connectionId, user } = await signedIn()
    await api.disconnectConnection(tenant.id, connectionId)
    await user.click(screen.getByRole('link', { name: 'Connections' }))
    await user.click(await screen.findByRole('button', { name: 'Delete data…' }))
    const confirm = screen.getByLabelText(`Type the account ID ${ACCOUNT} to confirm`)
    const button = screen.getByRole('button', { name: 'Delete data' }) as HTMLButtonElement
    await user.type(confirm, '565656')
    expect(button.disabled).toBe(true)
    await user.type(confirm, '565656')
    expect(button.disabled).toBe(false)
    await user.click(button)

    expect(await screen.findByText(/Deleted the data for AWS account 565656565656: 12,566 records across 17 tables/)).toBeTruthy()
    expect(screen.queryByText(`AWS account ${ACCOUNT}`)).toBeNull()
    expect(await api.listConnections(tenant.id)).toEqual([])

    await user.click(screen.getByRole('link', { name: 'Settings' }))
    expect(await screen.findByText(/Deleted an AWS account’s data/)).toBeTruthy()
    const history = screen.getByRole('heading', { name: 'Data deletions' }).closest('section') as HTMLElement
    expect(within(history).getByText(`AWS account ${ACCOUNT}`)).toBeTruthy()
    expect(within(history).getByText(/12,566 records across 17 tables/)).toBeTruthy()
    expect(within(history).getByText('cost_daily')).toBeTruthy()
  })

  it('only offers deleting data once the account is disconnected', async () => {
    const { user } = await signedIn()
    await user.click(screen.getByRole('link', { name: 'Connections' }))
    await screen.findByText(`AWS account ${ACCOUNT}`)
    expect(screen.queryByRole('button', { name: 'Delete data…' })).toBeNull()
  })

  it('schedules the workspace for deletion after the typed name, shows the AWS steps, and cancels it', async () => {
    const { api, tenant, user } = await signedIn()
    await user.click(screen.getByRole('link', { name: 'Settings' }))
    const zone = (await screen.findByRole('heading', { name: 'Danger zone' })).closest('section') as HTMLElement
    expect(within(zone).getByText(/It happens 7 days after you ask/)).toBeTruthy()
    expect(within(zone).getByText(`AWS account ${ACCOUNT}`)).toBeTruthy()
    expect(within(zone).getByText('cloudoptics-billing-access, cloudoptics-resource-access')).toBeTruthy()

    await user.click(within(zone).getByRole('button', { name: 'Delete workspace…' }))
    const schedule = within(zone).getByRole('button', { name: 'Delete in 7 days' }) as HTMLButtonElement
    await user.type(within(zone).getByLabelText('Type the workspace name (Kampala Kloud) to confirm'), 'kampala kloud')
    expect(schedule.disabled).toBe(true)
    await user.clear(within(zone).getByLabelText(/Type the workspace name/))
    await user.type(within(zone).getByLabelText(/Type the workspace name/), 'Kampala Kloud')
    await user.click(schedule)

    expect(await within(zone).findByText(/This workspace will be deleted on/)).toBeTruthy()
    expect((await api.getTenant(tenant.id)).status).toBe('deleting')
    // Every page says so while it is scheduled.
    expect(await screen.findByText(/This workspace is scheduled for deletion/)).toBeTruthy()
    expect(await screen.findByText(/Scheduled the workspace for deletion/)).toBeTruthy()

    await user.click(within(zone).getByRole('button', { name: 'Cancel deletion' }))
    expect(await within(zone).findByRole('button', { name: 'Delete workspace…' })).toBeTruthy()
    await waitFor(() => expect(screen.queryByText(/This workspace is scheduled for deletion/)).toBeNull())
    expect((await api.getTenant(tenant.id)).status).toBe('active')
    expect((await api.getTenantDeletion(tenant.id)).deletion).toBeNull()
    expect(await screen.findByText(/Cancelled the workspace deletion/)).toBeTruthy()
  })
})

describe('Settings: members and Jira', () => {
  beforeEach(() => localStorage.clear())

  it('removing or demoting a member reads the Jira card again (its access may have ended)', async () => {
    const { api, tenant, user } = await signedIn()
    const me = (await api.listMembers(tenant.id))[0]!
    const other = { ...me, userId: 'u2', email: 'ada@example.com', displayName: null }
    vi.spyOn(api, 'listMembers').mockResolvedValue([me, other])
    vi.spyOn(api, 'changeRole').mockResolvedValue()
    vi.spyOn(api, 'removeMember').mockResolvedValue()
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    const invalidated = vi.spyOn(QueryClient.prototype, 'invalidateQueries')
    const jiraRead = () => invalidated.mock.calls.filter(([f]) => JSON.stringify(f?.queryKey) === JSON.stringify(['jira', tenant.id]))
    await user.click(screen.getByRole('link', { name: 'Settings' }))
    const role = await screen.findByLabelText('Role for ada@example.com')
    expect(jiraRead()).toHaveLength(0)
    await user.selectOptions(role, 'member')
    await waitFor(() => expect(api.changeRole).toHaveBeenCalledWith(tenant.id, 'u2', 'member'))
    await waitFor(() => expect(jiraRead()).toHaveLength(1))
    const row = screen.getByText('ada@example.com').closest('li')!
    await user.click(within(row).getByRole('button', { name: 'Remove' }))
    await waitFor(() => expect(api.removeMember).toHaveBeenCalledWith(tenant.id, 'u2'))
    await waitFor(() => expect(jiraRead()).toHaveLength(2))
    invalidated.mockRestore()
  })
})

// Plan Task 32: the team day rate. Used only to show payback; there is no default.
describe('Settings: team day rate', () => {
  beforeEach(() => localStorage.clear())

  async function mount(role: 'admin' | 'member', available = true, rate?: [string, 'USD' | 'NGN' | 'GBP']) {
    const api = new DemoApi(0)
    await api.signIn('grace@example.com')
    const tenant = await api.createTenant({ name: 'Kampala Kloud', countryCode: 'UG' })
    const setup = await api.createConnection(tenant.id, { awsAccountId: ACCOUNT, accountType: 'standalone', createCurExport: true })
    await api.validateConnection(tenant.id, setup.connection.id)
    if (rate) await api.updateTenant(tenant.id, { engineerDayCost: rate[0], engineerDayCurrency: rate[1] })
    const conns = await api.listConnections(tenant.id)
    vi.spyOn(api, 'listConnections').mockResolvedValue(conns.map((c) => ({ ...c, mapAccess: 'on' as const })))
    // The CloudWatch route answers either way: only the workspace's own flag decides.
    vi.spyOn(api, 'getCloudWatch').mockImplementation(async () => demoCloudWatch(undefined))
    const tenantNow = api.getTenant.bind(api)
    vi.spyOn(api, 'getTenant').mockImplementation(async (t) => ({ ...(await tenantNow(t)), deployAdvice: available }))
    const me = await api.me()
    vi.spyOn(api, 'me').mockResolvedValue({ ...me, memberships: me.memberships.map((m) => ({ ...m, role })) })
    const update = vi.spyOn(api, 'updateTenant')
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const router = createAppRouter({ api, queryClient }, createMemoryHistory({ initialEntries: ['/settings?section=preferences'] }))
    render(
      <ApiProvider api={api}>
        <QueryClientProvider client={queryClient}>
          <RouterProvider router={router} />
        </QueryClientProvider>
      </ApiProvider>,
    )
    await screen.findByRole('heading', { name: 'Settings' })
    return { api, tenant, update, user: userEvent.setup() }
  }

  it('day rate admin only, clearable, no default', async () => {
    const { user, update, api, tenant } = await mount('admin')
    const card = (await screen.findByRole('heading', { name: 'Team day rate' })).closest('section')!
    // No default: nothing is filled in.
    expect((within(card).getByLabelText('Cost of one engineer-day') as HTMLInputElement).value).toBe('')
    expect(within(card).getByText('Not set')).toBeTruthy()
    expect(within(card).getByText('We use this only to show payback. There is no default.')).toBeTruthy()
    expect((within(card).getByRole('button', { name: 'Clear' }) as HTMLButtonElement).disabled).toBe(true)
    expect(within(card).getAllByRole('option').map((o) => o.textContent)).toEqual(['USD', 'NGN', 'GBP'])
    // An amount is needed, and it must be above zero.
    expect((within(card).getByRole('button', { name: 'Save day rate' }) as HTMLButtonElement).disabled).toBe(true)
    await user.type(within(card).getByLabelText('Cost of one engineer-day'), '600000')
    await user.selectOptions(within(card).getByLabelText('Currency'), 'NGN')
    await user.click(within(card).getByRole('button', { name: 'Save day rate' }))
    expect(update).toHaveBeenCalledWith(tenant.id, { engineerDayCost: '600000', engineerDayCurrency: 'NGN' })
    expect(await within(card).findByText('Saved.')).toBeTruthy()
    expect((await api.getTenant(tenant.id)).engineerDayCurrency).toBe('NGN')
    await user.click(within(card).getByRole('button', { name: 'Clear' }))
    expect(update).toHaveBeenLastCalledWith(tenant.id, { engineerDayCost: null, engineerDayCurrency: null })
    await waitFor(async () => expect((await api.getTenant(tenant.id)).engineerDayCost).toBeNull())
    expect((within(card).getByLabelText('Cost of one engineer-day') as HTMLInputElement).value).toBe('')
  })

  it('members see the day rate read-only, with why', async () => {
    await mount('member', true, ['400', 'USD'])
    const card = (await screen.findByRole('heading', { name: 'Team day rate' })).closest('section')!
    expect(within(card).getByText('$400.00')).toBeTruthy()
    expect(within(card).queryByRole('textbox')).toBeNull()
    expect(within(card).queryByRole('spinbutton')).toBeNull()
    expect(within(card).queryByRole('button')).toBeNull()
    expect(within(card).getByText('Only an admin can change the team day rate.')).toBeTruthy()
    expect(within(card).getByText('We use this only to show payback. There is no default.')).toBeTruthy()
  })

  it('shows nothing when the workspace has no deployment advice', async () => {
    await mount('admin', false)
    await waitFor(() => expect(screen.queryByText('Loading…')).toBeNull())
    expect(screen.queryByRole('heading', { name: 'Team day rate' })).toBeNull()
  })
})

// Plan Task 34: the report's wording settings (Task 26's tenant fields; both off by default).
describe('Settings: report wording by Claude', () => {
  beforeEach(() => localStorage.clear())

  async function mount(role: 'admin' | 'member', extra: Partial<Tenant> = {}) {
    const api = new DemoApi(0)
    await api.signIn('grace@example.com')
    const tenant = await api.createTenant({ name: 'Kampala Kloud', countryCode: 'UG' })
    const tenantNow = api.getTenant.bind(api)
    vi.spyOn(api, 'getTenant').mockImplementation(async (t) => ({ ...(await tenantNow(t)), deployAdvice: true, ...extra }))
    const me = await api.me()
    vi.spyOn(api, 'me').mockResolvedValue({ ...me, memberships: me.memberships.map((m) => ({ ...m, role })) })
    const update = vi.spyOn(api, 'updateTenant')
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const router = createAppRouter({ api, queryClient }, createMemoryHistory({ initialEntries: ['/settings?section=preferences'] }))
    render(
      <ApiProvider api={api}>
        <QueryClientProvider client={queryClient}>
          <RouterProvider router={router} />
        </QueryClientProvider>
      </ApiProvider>,
    )
    const card = (await screen.findByRole('heading', { name: WORDING.title })).closest('section')!
    return { api, tenant, update, card, user: userEvent.setup() }
  }

  it('wording settings admin only, real names off by default', async () => {
    const { card, update, user, tenant, api } = await mount('admin')
    const wording = within(card).getByRole('checkbox', { name: WORDING.on }) as HTMLInputElement
    const names = within(card).getByRole('checkbox', { name: WORDING.realNames }) as HTMLInputElement
    expect(wording.checked).toBe(false)
    expect(names.checked).toBe(false)
    // Real names need the wording on first.
    expect(names.disabled).toBe(true)
    expect(within(card).getByText(WORDING.realNamesNote)).toBeTruthy()
    expect(names.getAttribute('aria-describedby')).toBeTruthy()
    await user.click(wording)
    expect(update).toHaveBeenCalledWith(tenant.id, { narrativeEnabled: true })
    await waitFor(() => expect(names.disabled).toBe(false))
    expect(names.checked).toBe(false)
    await user.click(names)
    expect(update).toHaveBeenLastCalledWith(tenant.id, { narrativeRealNames: true })
    await waitFor(async () => expect((await api.getTenant(tenant.id)).narrativeRealNames).toBe(true))
  })

  it('real names read off when the API does not say (fails closed)', async () => {
    const { card } = await mount('admin', { narrativeEnabled: true, narrativeRealNames: undefined })
    const names = within(card).getByRole('checkbox', { name: WORDING.realNames }) as HTMLInputElement
    expect(names.disabled).toBe(false)
    expect(names.checked).toBe(false)
  })

  it('members see the wording settings, read-only', async () => {
    const { card } = await mount('member')
    expect(within(card).queryByRole('checkbox')).toBeNull()
    expect(within(card).getByText(WORDING.adminOnly)).toBeTruthy()
    expect(within(card).getAllByText(WORDING.stateOff)).toHaveLength(2)
    expect(within(card).getByText(WORDING.realNamesNote)).toBeTruthy()
  })
})
