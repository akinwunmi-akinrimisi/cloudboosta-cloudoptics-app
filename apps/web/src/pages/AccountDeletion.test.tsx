import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it } from 'vitest'

import { DemoApi } from '../api/demo'
import type { DeletionExport } from '../api/types'
import { ApiProvider } from '../app/context'
import { createAppRouter } from '../app/router'
import { emailMatches } from '../components/deleteAccount'
import { daysLeft, downloadBy } from './DataDeletion'

// 3a-4: deleting your account, and the export before a workspace is deleted (ADR-027).

async function signedIn(path: string) {
  const api = new DemoApi(0)
  await api.signIn('grace@example.com')
  const tenant = await api.createTenant({ name: 'Leaving Ltd', countryCode: 'UG' })
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = createAppRouter({ api, queryClient }, createMemoryHistory({ initialEntries: [path] }))
  render(
    <ApiProvider api={api}>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </ApiProvider>,
  )
  return { api, tenant, router, user: userEvent.setup() }
}

describe('Deleting your account (3a-4)', () => {
  beforeEach(() => localStorage.clear())

  it('3a-4 needs the typed email, refuses the only admin, then deletes and signs out', async () => {
    const { api, tenant, router, user } = await signedIn('/settings?section=account')
    const card = (await screen.findByRole('heading', { name: 'Delete your account' })).closest('div') as HTMLElement
    // Review S3: the dialog says what goes and what may keep the email address.
    expect(card.textContent).toMatch(/deletes the exports you made and the invitations sent to you/)
    expect(card.textContent).toMatch(/Audit entries written by\s+earlier versions of Cloudoptics, and our record of emails sent, may keep your email address until their\s+retention period ends/)
    // PR #200 review item 4: what the audit entries keep.
    expect(card.textContent).toMatch(/with the IP address and browser recorded at the time/)
    await user.click(within(card).getByRole('button', { name: 'Delete my account…' }))
    const confirm = within(card).getByLabelText(/Type your email address grace@example.com to confirm/)
    const button = within(card).getByRole('button', { name: 'Delete my account' }) as HTMLButtonElement
    await user.type(confirm, 'grace@example.co')
    expect(button.disabled).toBe(true)
    await user.type(confirm, 'm')
    expect(button.disabled).toBe(false)

    await user.click(button)
    expect(await within(card).findByText(/You are the only admin of Leaving Ltd/)).toBeTruthy()
    expect(api.isSignedIn()).toBe(true)

    await api.scheduleTenantDeletion(tenant.id, 'Leaving Ltd')
    await user.click(button)
    await waitFor(() => expect(router.state.location.pathname).toBe('/sign-in'))
    expect(api.isSignedIn()).toBe(false)
  })

  it('3a-4 compares emails as the API does', () => {
    expect(emailMatches('  Grace@Example.com ', 'grace@example.com')).toBe(true)
    expect(emailMatches('grace@example.co', 'grace@example.com')).toBe(false)
    expect(emailMatches('', 'grace@example.com')).toBe(false)
  })
})

describe('Export before deletion (3a-4)', () => {
  beforeEach(() => localStorage.clear())

  it('3a-4 offers every file while the workspace waits to be deleted', async () => {
    const { api, tenant, user } = await signedIn('/settings?section=workspace')
    expect(await screen.findByRole('heading', { name: 'Danger zone' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Export all data' })).toBeNull()

    await user.click(screen.getByRole('button', { name: 'Delete workspace…' }))
    await user.type(screen.getByLabelText(/Type the workspace name/), 'Leaving Ltd')
    await user.click(screen.getByRole('button', { name: /Delete in \d+ days/ }))
    expect(await screen.findByRole('heading', { name: 'Take your data with you' })).toBeTruthy()
    const offer = screen.getByText(/days left\) you can export this workspace’s data as CSV files/)
    // Review S7: say exactly what the files hold and what they leave out.
    expect(offer.textContent).toMatch(/by day, or by month for any 400-day stretch too large for daily rows/)
    expect(offer.textContent).toMatch(/resource inventory, cost map, cloud connections, commitments, members and audit log are not in these files: ask us/)
    expect(offer.textContent).not.toMatch(/every day of costs/)

    await user.click(screen.getByRole('button', { name: 'Export all data' }))
    expect(await screen.findByText(/4 files are being prepared\. Download them by/)).toBeTruthy()
    const files = await api.listExports(tenant.id)
    expect(files.exports.map((e) => e.kind).sort()).toEqual(['anomalies', 'budgets', 'costs', 'recommendations'])
  })

  it('3a-4 counts days left and the download deadline', () => {
    const now = Date.parse('2027-01-01T12:00:00Z')
    expect(daysLeft('2027-01-08T12:00:00Z', now)).toBe(7)
    expect(daysLeft('2027-01-08T12:00:01Z', now)).toBe(8) // a part day counts
    expect(daysLeft('2027-01-01T11:00:00Z', now)).toBe(0)
    const job = (expiresAt: string) => ({ expiresAt }) as DeletionExport['exports'][number]
    const result: DeletionExport = {
      deleteAt: '2027-01-08T12:00:00Z',
      exports: [job('2027-01-09T00:00:00Z'), job('2027-01-10T00:00:00Z')],
    }
    expect(downloadBy(result)).toBe('2027-01-08T12:00:00Z')
    expect(downloadBy({ ...result, exports: [job('2027-01-05T00:00:00Z')] })).toBe('2027-01-05T00:00:00Z')
  })
})
