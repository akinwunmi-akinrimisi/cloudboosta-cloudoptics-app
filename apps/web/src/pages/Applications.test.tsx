import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { DemoApi } from '../api/demo'
import type { MapCoverage } from '../api/costmap'
import { isAwsConsoleUrl } from '../lib/providers'
import { ApiError, type Role } from '../api/types'
import { ApiProvider } from '../app/context'
import { createAppRouter } from '../app/router'
import { MESSAGE_MS } from './Applications'
import { ConnectNew } from './Onboarding'

// The Applications screen: opt-in to the application map, what discovery found and what it
// could not see (ADR-023 sections 9 and 11), and the "Application map (optional)" tick on
// Connect AWS. Roles hide buttons here; the server stays the authority.

const UPDATE_URL = 'https://us-east-1.console.aws.amazon.com/cloudformation/home?region=us-east-1#/stacks/update/template'
const ISO = '2026-12-15T09:30:00Z'

async function workspace(role: Role, coverage: (connectionId: string) => MapCoverage[], account = '210987654321') {
  const api = new DemoApi(0)
  await api.signIn('ngozi@example.com')
  const tenant = await api.createTenant({ name: 'Abuja Analytics', countryCode: 'NG' })
  const setup = await api.createConnection(tenant.id, {
    awsAccountId: account,
    accountType: 'standalone',
    createCurExport: true,
  })
  await api.validateConnection(tenant.id, setup.connection.id)
  const me = await api.me()
  vi.spyOn(api, 'me').mockResolvedValue({ ...me, memberships: me.memberships.map((m) => ({ ...m, role })) })
  vi.spyOn(api, 'mapCoverage').mockResolvedValue(coverage(setup.connection.id))
  return { api, tenantId: tenant.id, connectionId: setup.connection.id }
}

function entry(connectionId: string, over: Partial<MapCoverage> = {}): MapCoverage {
  return { connectionId, mapAccess: 'off', mapCheckedAt: null, lastRun: null, latest: null, ...over }
}

const LATEST: NonNullable<MapCoverage['latest']> = {
  snapshotId: '0b5e0f1c-0000-4000-8000-000000000001',
  status: 'partial',
  startedAt: ISO,
  finishedAt: '2026-12-15T09:31:00Z',
  regions: ['us-east-1', 'eu-west-1'],
  nodeCount: 17,
  countsByKind: { ec2_instance: 12, rds_instance: 5 },
  couldntSee: [
    { item: 'Lambda VPC placement', detail: 'Not read, because these settings can hold secrets.' },
    { item: 'SNS subscribers', detail: 'Not offered, because subscribers can be personal data.' },
  ],
}

function open(api: DemoApi, path = '/applications') {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = createAppRouter({ api, queryClient }, createMemoryHistory({ initialEntries: [path] }))
  render(
    <ApiProvider api={api}>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </ApiProvider>,
  )
  return { user: userEvent.setup() }
}

beforeEach(() => {
  localStorage.clear()
  sessionStorage.clear()
})
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('Applications: opt-in', () => {
  it('renders opt-in with Update AWS setup for admins', async () => {
    const { api } = await workspace('admin', (id) => [entry(id)])
    open(api)
    expect(await screen.findByRole('heading', { level: 1, name: 'Applications' })).toBeTruthy()
    expect(await screen.findByRole('button', { name: 'Update AWS setup' })).toBeTruthy()
    expect(screen.getByText(/never reads/i)).toBeTruthy()
    expect(screen.getByText(/AWS account 210987654321/)).toBeTruthy()
  })

  it('enables, opens the update link in a new tab without opener, and lists the three steps', async () => {
    const { api, tenantId, connectionId } = await workspace('admin', (id) => [entry(id)])
    const enable = vi.spyOn(api, 'enableMap').mockResolvedValue({
      updateUrl: UPDATE_URL,
      link: 'stack_update',
      parameter: 'EnableApplicationMap',
      value: 'true',
    })
    const win = vi.spyOn(window, 'open').mockReturnValue(null)
    const { user } = open(api)
    await user.click(await screen.findByRole('button', { name: 'Update AWS setup' }))
    await waitFor(() => expect(win).toHaveBeenCalledWith(UPDATE_URL, '_blank', 'noopener,noreferrer'))
    expect(enable).toHaveBeenCalledWith(tenantId, connectionId)
    const steps = await screen.findByRole('list', { name: 'Steps in AWS' })
    expect(steps.tagName).toBe('OL')
    const items = within(steps).getAllByRole('listitem')
    expect(items).toHaveLength(3)
    expect(items[1]!.textContent).toMatch(/EnableApplicationMap/)
    expect(items[1]!.textContent).toMatch(/true/)
    expect(items[2]!.textContent).toMatch(/IAM/)
  })

  it('an older stack gets the move link, and the steps say to create the new stack, not update', async () => {
    const { api } = await workspace('admin', (id) => [entry(id)])
    vi.spyOn(api, 'enableMap').mockResolvedValue({
      updateUrl: UPDATE_URL,
      link: 'move',
      parameter: 'EnableApplicationMap',
      value: 'true',
    })
    vi.spyOn(window, 'open').mockReturnValue(null)
    const { user } = open(api)
    await user.click(await screen.findByRole('button', { name: 'Update AWS setup' }))
    const steps = await screen.findByRole('list', { name: 'Steps in AWS' })
    const items = within(steps).getAllByRole('listitem')
    expect(items).toHaveLength(3)
    expect(items[0]!.textContent).toMatch(/single CloudOptics stack/)
    expect(items[2]!.textContent).toMatch(/Create stack/)
    expect(steps.textContent).not.toMatch(/update the stack/i)
  })

  it('does not open a link that is not an AWS console address', async () => {
    const { api } = await workspace('admin', (id) => [entry(id)])
    vi.spyOn(api, 'enableMap').mockResolvedValue({
      updateUrl: 'https://console.aws.amazon.com.evil.example/cloudformation',
      link: 'stack_update',
      parameter: 'EnableApplicationMap',
      value: 'true',
    })
    const win = vi.spyOn(window, 'open').mockReturnValue(null)
    const { user } = open(api)
    await user.click(await screen.findByRole('button', { name: 'Update AWS setup' }))
    expect(await screen.findByRole('alert')).toBeTruthy()
    expect(win).not.toHaveBeenCalled()
  })

  it('accepts only https on console.aws.amazon.com or a Region subdomain', () => {
    expect(isAwsConsoleUrl('https://console.aws.amazon.com/cloudformation/home')).toBe(true)
    expect(isAwsConsoleUrl(UPDATE_URL)).toBe(true)
    expect(isAwsConsoleUrl('http://console.aws.amazon.com/x')).toBe(false)
    expect(isAwsConsoleUrl('https://console.aws.amazon.com.evil.example/x')).toBe(false)
    expect(isAwsConsoleUrl('https://evilconsole.aws.amazon.com.example/x')).toBe(false)
    expect(isAwsConsoleUrl('https://user@evil.example/console.aws.amazon.com')).toBe(false)
    expect(isAwsConsoleUrl('https://notconsole.aws.amazon.com/x')).toBe(false)
    // Any user:pass@ part or port is refused, even on the real console host. The address is
    // built here so no sign-in-looking address sits in the source for secret scanners.
    const signedIn = (login: string) => `https://${login}@console.aws.amazon.com/x`
    expect(isAwsConsoleUrl(signedIn('user'))).toBe(false)
    expect(isAwsConsoleUrl(signedIn('user:pw'))).toBe(false)
    expect(isAwsConsoleUrl(signedIn(':pw'))).toBe(false)
    expect(isAwsConsoleUrl('https://console.aws.amazon.com:8443/x')).toBe(false)
    expect(isAwsConsoleUrl('https://console.aws.amazon.com:443/x')).toBe(true)
    expect(isAwsConsoleUrl('https://eu-west-1.console.aws.amazon.com:8443/x')).toBe(false)
    expect(isAwsConsoleUrl('javascript:alert(1)')).toBe(false)
    expect(isAwsConsoleUrl('not a url')).toBe(false)
  })

  it('hides actions for viewers but still shows the status', async () => {
    const { api } = await workspace('viewer', (id) => [entry(id)])
    open(api)
    expect(await screen.findByText(/never reads/i)).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Update AWS setup' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Refresh' })).toBeNull()
  })

  it('shows members the status and Refresh when on, but never Update AWS setup', async () => {
    const { api } = await workspace('member', (id) => [entry(id, { mapAccess: 'on', latest: LATEST })])
    open(api)
    expect(await screen.findByRole('button', { name: 'Refresh' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Update AWS setup' })).toBeNull()
    cleanup()
    const off = await workspace('member', (id) => [entry(id)], '123123123123')
    open(off.api)
    await screen.findByText(/never reads/i)
    expect(screen.queryByRole('button', { name: 'Update AWS setup' })).toBeNull()
  })

  it('says it is waiting for AWS when requested, with the last check time', async () => {
    const { api } = await workspace('admin', (id) => [entry(id, { mapAccess: 'requested', mapCheckedAt: ISO })])
    open(api)
    expect(await screen.findByText(/Waiting for AWS: finish the steps there, then we check the role/)).toBeTruthy()
    expect(screen.getByText(/Last checked/)).toBeTruthy()
  })

  it('lets an admin show the steps again while waiting, and hides that from members', async () => {
    const { api, tenantId, connectionId } = await workspace('admin', (id) => [entry(id, { mapAccess: 'requested' })])
    const enable = vi.spyOn(api, 'enableMap').mockResolvedValue({
      updateUrl: UPDATE_URL,
      link: 'stack_update',
      parameter: 'EnableApplicationMap',
      value: 'true',
    })
    const win = vi.spyOn(window, 'open').mockReturnValue(null)
    const { user } = open(api)
    await user.click(await screen.findByRole('button', { name: 'Show the steps again' }))
    await waitFor(() => expect(win).toHaveBeenCalledWith(UPDATE_URL, '_blank', 'noopener,noreferrer'))
    expect(enable).toHaveBeenCalledWith(tenantId, connectionId)
    expect(within(await screen.findByRole('list', { name: 'Steps in AWS' })).getAllByRole('listitem')).toHaveLength(3)
    expect(screen.getByRole('link', { name: 'open the stack in AWS' }).getAttribute('href')).toBe(UPDATE_URL)
    cleanup()
    const member = await workspace('member', (id) => [entry(id, { mapAccess: 'requested' })], '123123123123')
    open(member.api)
    await screen.findByText(/Waiting for AWS: finish the steps there/)
    expect(screen.queryByRole('button', { name: 'Show the steps again' })).toBeNull()
  })

  it('warns in words when access was lost, and offers the same button to admins', async () => {
    const { api } = await workspace('admin', (id) => [entry(id, { mapAccess: 'lost', mapCheckedAt: ISO })])
    open(api)
    const warning = await screen.findByText(/map role is no longer reachable/i)
    expect(warning.textContent).toMatch(/lost|no longer/i)
    expect(screen.getByRole('button', { name: 'Update AWS setup' })).toBeTruthy()
  })

  it('says a refused action plainly instead of crashing (403)', async () => {
    const { api } = await workspace('admin', (id) => [entry(id)])
    vi.spyOn(api, 'enableMap').mockRejectedValue(new ApiError(403, 'Forbidden'))
    const { user } = open(api)
    await user.click(await screen.findByRole('button', { name: 'Update AWS setup' }))
    expect((await screen.findByRole('alert')).textContent).toMatch(/not allowed|admin/i)
  })

  it('shows the server\'s words and opens nothing when an older stack must move first (409)', async () => {
    const { api } = await workspace('admin', (id) => [entry(id)])
    // The API's refusal when quick-create links are off and the account is on an older stack.
    const words =
      'This AWS account still uses an older CloudOptics stack, which cannot turn on the map. ' +
      'In Connections, choose Move to the single stack first, then turn on the map.'
    vi.spyOn(api, 'enableMap').mockRejectedValue(new ApiError(409, words))
    const win = vi.spyOn(window, 'open').mockReturnValue(null)
    const { user } = open(api)
    await user.click(await screen.findByRole('button', { name: 'Update AWS setup' }))
    expect((await screen.findByRole('alert')).textContent).toContain(words)
    expect(win).not.toHaveBeenCalled()
    expect(screen.queryByRole('list', { name: 'Steps in AWS' })).toBeNull()
  })
})

describe('Applications: discovery status', () => {
  it('shows the discovery summary and the couldn\'t-see list when on', async () => {
    const { api } = await workspace('admin', (id) => [entry(id, { mapAccess: 'on', mapCheckedAt: ISO, latest: LATEST })])
    open(api)
    expect(await screen.findByText(/us-east-1, eu-west-1/)).toBeTruthy()
    expect(screen.getByText(/17 resources/)).toBeTruthy()
    const kinds = screen.getByRole('list', { name: 'Resources found, by kind' })
    expect(within(kinds).getByText('ec2 instance').closest('li')!.textContent).toMatch(/12/)
    expect(within(kinds).getByText('rds instance').closest('li')!.textContent).toMatch(/5/)
    const unseen = screen.getByRole('list', { name: 'What we couldn\'t see' })
    // The server's words, as they come.
    expect(within(unseen).getByText('Lambda VPC placement')).toBeTruthy()
    expect(within(unseen).getByText('Not offered, because subscribers can be personal data.')).toBeTruthy()
    expect(screen.queryByText(/drawing applications arrives in the next stage/i)).toBeNull()
    expect(screen.queryByRole('button', { name: 'Update AWS setup' })).toBeNull()
  })

  it('shows a warning when the last run failed and is newer than the map shown', async () => {
    const failed = { status: 'failed' as const, startedAt: '2026-12-16T09:00:00Z', finishedAt: '2026-12-16T09:01:00Z' }
    const line = { item: 'Last check', detail: 'The last check failed, so this shows the previous result.' }
    const { api } = await workspace('admin', (id) => [
      entry(id, { mapAccess: 'on', latest: { ...LATEST, couldntSee: [line, ...LATEST.couldntSee] }, lastRun: failed }),
    ])
    open(api)
    const warning = await screen.findByText(/The last check failed, so this shows the previous result\./)
    // A visible warning of its own (with words, not only colour), not a row in the list.
    expect(warning.closest('li')).toBeNull()
    expect(screen.getAllByText(/The last check failed/)).toHaveLength(1)
    const unseen = screen.getByRole('list', { name: 'What we couldn\'t see' })
    expect(within(unseen).queryByText('Last check')).toBeNull()
    expect(within(unseen).getByText('Lambda VPC placement')).toBeTruthy()
  })

  it('says the last check failed, with no counts, when there is no earlier map', async () => {
    // The server's real shape: `latest` is the failed snapshot itself and `lastRun` the same run.
    const failed = { ...LATEST, status: 'failed' as const, nodeCount: 0, countsByKind: {}, couldntSee: [] }
    const run = { status: 'failed' as const, startedAt: failed.startedAt, finishedAt: failed.finishedAt }
    const { api } = await workspace('admin', (id) => [entry(id, { mapAccess: 'on', latest: failed, lastRun: run })])
    open(api)
    expect(await screen.findByText(/The last check failed/)).toBeTruthy()
    expect(screen.queryByText('Last discovery')).toBeNull()
    expect(screen.queryByText('Found')).toBeNull()
    expect(screen.queryByRole('list', { name: 'Resources found, by kind' })).toBeNull()
  })

  it('says Lambda functions are only counted, never read', async () => {
    const { api } = await workspace('admin', (id) => [entry(id)])
    open(api)
    expect(await screen.findByText(/Lambda functions are only counted/)).toBeTruthy()
    expect(screen.queryByText(/queues, functions and buckets/)).toBeNull()
  })

  it('says no discovery has finished when none ever ran', async () => {
    const { api } = await workspace('admin', (id) => [entry(id, { mapAccess: 'on' })])
    open(api)
    expect(await screen.findByText(/No discovery has finished yet/)).toBeTruthy()
    expect(screen.queryByText(/The last check failed/)).toBeNull()
  })

  it('refresh calls the API and announces it as queued, not started', async () => {
    const { api, tenantId } = await workspace('member', (id) => [entry(id, { mapAccess: 'on', latest: LATEST })])
    const refresh = vi.spyOn(api, 'refreshMap').mockResolvedValue({ queued: 1 })
    const { user } = open(api)
    await user.click(await screen.findByRole('button', { name: 'Refresh' }))
    await waitFor(() => expect(refresh).toHaveBeenCalledWith(tenantId))
    const live = await screen.findByText('Queued for discovery')
    expect(live.closest('[aria-live="polite"]')).not.toBeNull()
    expect(screen.queryByText(/started/i)).toBeNull()
  })

  it('clears the status line after a while', async () => {
    const { api } = await workspace('member', (id) => [entry(id, { mapAccess: 'on', latest: LATEST })])
    vi.spyOn(api, 'refreshMap').mockResolvedValue({ queued: 1 })
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime })
      open(api)
      await user.click(await screen.findByRole('button', { name: 'Refresh' }))
      expect(await screen.findByText('Queued for discovery')).toBeTruthy()
      await act(async () => {
        vi.advanceTimersByTime(MESSAGE_MS + 100)
      })
      expect(screen.queryByText('Queued for discovery')).toBeNull()
    } finally {
      vi.useRealTimers()
    }
  })

  it('says a refused refresh plainly (404)', async () => {
    const { api } = await workspace('member', (id) => [entry(id, { mapAccess: 'on', latest: LATEST })])
    vi.spyOn(api, 'refreshMap').mockRejectedValue(new ApiError(404, 'Not found'))
    const { user } = open(api)
    await user.click(await screen.findByRole('button', { name: 'Refresh' }))
    expect((await screen.findByRole('alert')).textContent).toMatch(/could not find|no longer/i)
  })

  it('never calls the real API in demo mode: the sample workspace shows the on state', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch')
    const api = new DemoApi(0)
    api.openSample()
    open(api)
    expect(await screen.findByRole('button', { name: 'Refresh' })).toBeTruthy()
    expect(screen.getByRole('list', { name: 'What we couldn\'t see' })).toBeTruthy()
    expect(fetchSpy).not.toHaveBeenCalled()
  })
})

describe('Connect AWS: Application map (optional)', () => {
  it('sends enableMap only when ticked', async () => {
    const api = new DemoApi(0)
    await api.signIn('ngozi@example.com')
    const tenant = await api.createTenant({ name: 'Abuja Analytics', countryCode: 'NG' })
    const create = vi.spyOn(api, 'createIntent')
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(
      <ApiProvider api={api}>
        <QueryClientProvider client={queryClient}>
          <ConnectNew tenantId={tenant.id} onConnected={() => {}} />
        </QueryClientProvider>
      </ApiProvider>,
    )
    const user = userEvent.setup()
    const box = await screen.findByRole('checkbox', { name: /Application map \(optional\)/ })
    expect((box as HTMLInputElement).checked).toBe(false)
    await waitFor(() => expect(create).toHaveBeenCalledTimes(1))
    // Off by default: no flag at all.
    expect(create.mock.calls[0]![1]).toBeUndefined()
    await user.click(box)
    await waitFor(() => expect(create).toHaveBeenCalledTimes(2))
    expect(create.mock.calls[1]![1]).toEqual({ enableMap: true })
    // Unticked again: the first link (no map) is reused, and nothing asks for the map.
    await user.click(box)
    await waitFor(() => expect((box as HTMLInputElement).checked).toBe(false))
    expect(create.mock.calls).toHaveLength(2)
    // The link in use is the first one: it has no map parameter, and none shown carries one.
    expect((await create.mock.results[0]!.value).quickCreateUrl).not.toContain('EnableApplicationMap')
    expect(document.querySelector('a[href*="EnableApplicationMap"]')).toBeNull()
  })
})
