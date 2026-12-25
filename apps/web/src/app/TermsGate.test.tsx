import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { DemoApi } from '../api/demo'
import { HttpApi } from '../api/http'
import type { Me } from '../api/types'
import { ApiError, TERMS_REQUIRED_EVENT } from '../api/types'
import { ApiProvider } from './context'
import { createAppRouter } from './router'

// 3a-4: terms acceptance at sign-up (ADR-027).

/** The demo, with the API asking for the terms until they are accepted. */
class TermsApi extends DemoApi {
  pending: string | null = '2027-01-01'
  accepted: string[] = []
  override async me(): Promise<Me> {
    return { ...(await super.me()), termsToAccept: this.pending }
  }
  override async acceptTerms(version: string): Promise<Me> {
    if (version !== this.pending) throw new ApiError(409, 'The terms changed.', [], 'terms_version_changed')
    this.accepted.push(version)
    this.pending = null
    return this.me()
  }
}

async function open(api: DemoApi) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = createAppRouter({ api, queryClient }, createMemoryHistory({ initialEntries: ['/'] }))
  render(
    <ApiProvider api={api}>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </ApiProvider>,
  )
  return { router, queryClient }
}

describe('Terms acceptance (3a-4)', () => {
  beforeEach(() => localStorage.clear())

  it('3a-4 shows the terms step before the app, and the app once accepted', async () => {
    const api = new TermsApi(0)
    await api.signIn('ada@example.com')
    await api.createTenant({ name: 'Terms Ltd', countryCode: 'NG' })
    await open(api)
    const user = userEvent.setup()

    expect(await screen.findByRole('heading', { name: 'Before you start' })).toBeTruthy()
    expect(screen.queryByRole('heading', { name: 'Overview' })).toBeNull()
    expect(screen.getByRole('link', { name: 'Terms of Service' }).getAttribute('href')).toBe('/terms')
    expect(screen.getByRole('link', { name: 'Privacy Notice' }).getAttribute('href')).toBe('/privacy')
    const accept = screen.getByRole('button', { name: 'Accept and continue' }) as HTMLButtonElement
    expect(accept.disabled).toBe(true)

    await user.click(screen.getByRole('checkbox', { name: /I have read and accept the Terms of Service \(version 2027-01-01\)/ }))
    await user.click(accept)

    expect(await screen.findByRole('heading', { name: 'Overview' })).toBeTruthy()
    expect(api.accepted).toEqual(['2027-01-01'])
  })

  it('3a-4 asks again when the API refuses a request for the terms', async () => {
    const api = new TermsApi(0)
    api.pending = null
    await api.signIn('ada@example.com')
    await api.createTenant({ name: 'Terms Ltd', countryCode: 'NG' })
    await open(api)
    expect(await screen.findByRole('heading', { name: 'Overview' })).toBeTruthy()

    api.pending = '2027-06-01' // new terms published while the app was open
    window.dispatchEvent(new Event(TERMS_REQUIRED_EVENT))

    expect(await screen.findByRole('heading', { name: 'Before you start' })).toBeTruthy()
    expect(screen.getByText(/version 2027-06-01/)).toBeTruthy()
  })

  it('3a-4 says when the terms changed during acceptance', async () => {
    const api = new TermsApi(0)
    await api.signIn('ada@example.com')
    await open(api)
    const user = userEvent.setup()
    await screen.findByRole('heading', { name: 'Before you start' })
    api.pending = '2027-02-02' // changed after the page loaded: the old version is refused
    await user.click(screen.getByRole('checkbox'))
    await user.click(screen.getByRole('button', { name: 'Accept and continue' }))
    expect(await screen.findByText('The terms changed.')).toBeTruthy()
    await waitFor(() => expect(screen.getByText(/version 2027-02-02/)).toBeTruthy())
  })
})

describe('HttpApi and the terms (3a-4)', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('3a-4 sends the terms event on 403 terms_not_accepted only', async () => {
    const problem = (code: string) =>
      new Response(JSON.stringify({ title: 'Accept the terms of service to continue.', code }), { status: 403 })
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(problem('terms_not_accepted'))
      .mockResolvedValueOnce(problem('forbidden'))
    vi.stubGlobal('fetch', fetch)
    const heard = vi.fn()
    window.addEventListener(TERMS_REQUIRED_EVENT, heard)
    const api = new HttpApi('/api')
    api.attachProvider({ signedIn: true, getToken: async () => 't', signIn: async () => {}, signOut: () => {} })

    await expect(api.getTenant('t1')).rejects.toMatchObject({ status: 403, code: 'terms_not_accepted' })
    await expect(api.getTenant('t1')).rejects.toMatchObject({ status: 403, code: 'forbidden' })
    expect(heard).toHaveBeenCalledTimes(1)
    window.removeEventListener(TERMS_REQUIRED_EVENT, heard)
  })

  it('3a-4 posts the accepted version and deletes the account with the typed email', async () => {
    const fetch = vi.fn(async () => new Response(null, { status: 204 }))
    vi.stubGlobal('fetch', fetch)
    const api = new HttpApi('/api')
    api.attachProvider({ signedIn: true, getToken: async () => 't', signIn: async () => {}, signOut: () => {} })
    await api.deleteMe('ada@example.com')
    await api.exportBeforeDeletion('t1').catch(() => undefined)
    await api.acceptTerms('2027-01-01').catch(() => undefined)
    const calls = fetch.mock.calls as unknown as [string, RequestInit][]
    expect(calls.map(([url, init]) => [url, init.method, init.body])).toEqual([
      ['/api/v1/me', 'DELETE', JSON.stringify({ confirmEmail: 'ada@example.com' })],
      ['/api/v1/tenants/t1/deletion/export', 'POST', undefined],
      ['/api/v1/me/terms', 'POST', JSON.stringify({ version: '2027-01-01' })],
    ])
  })
})
