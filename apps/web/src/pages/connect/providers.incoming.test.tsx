import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterAll, beforeEach, describe, expect, it, vi } from 'vitest'

import { DemoApi } from '../../api/demo'
import { ApiProvider } from '../../app/context'
import { createAppRouter } from '../../app/router'
import { incomingFrom, isIncoming } from '../../lib/providers'
import { CONNECT_PROVIDERS } from './providers'

// lib/providers reads VITE_OPEN_PROVIDERS once, when it loads, and the E2E build sets it. Pin it
// to unset before any import runs, so these checks of the deployed gating never depend on the
// shell that starts vitest.
vi.hoisted(() => vi.stubEnv('VITE_OPEN_PROVIDERS', ''))
afterAll(() => {
  vi.unstubAllEnvs()
})

async function reachConnectStep() {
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
  return user
}

describe('Which cloud?: incoming clouds', () => {
  beforeEach(() => {
    localStorage.clear()
    sessionStorage.clear()
  })

  it('marks only Google Cloud, Azure and DigitalOcean as incoming', () => {
    expect(CONNECT_PROVIDERS.filter((p) => isIncoming(p.id)).map((p) => p.id)).toEqual(['gcp', 'digitalocean', 'azure'])
  })

  it('shows three "Incoming feature" cards with disabled radios, and AWS stays selected', async () => {
    const user = await reachConnectStep()
    const group = screen.getByRole('group', { name: 'Which cloud?' })
    expect(within(group).getAllByText('Incoming feature')).toHaveLength(3)
    for (const name of [/^Google Cloud/, /^Azure/, /^DigitalOcean/]) {
      const radio = within(group).getByRole('radio', { name }) as HTMLInputElement
      expect(radio.disabled).toBe(true)
      expect(radio.closest('label')?.getAttribute('aria-disabled')).toBe('true')
      await user.click(radio)
    }
    expect((within(group).getByRole('radio', { name: /^AWS/ }) as HTMLInputElement).checked).toBe(true)
    expect(screen.getByRole('link', { name: /Open AWS and connect/ })).toBeTruthy()
    const aws = within(group).getByRole('radio', { name: /^AWS/ }).closest('label')!
    expect(within(aws as HTMLElement).queryByText('Incoming feature')).toBeNull()
  })
})

describe('VITE_OPEN_PROVIDERS', () => {
  it('opens only the listed clouds and ignores unknown ids', () => {
    expect(incomingFrom(undefined)).toEqual(['gcp', 'azure', 'digitalocean'])
    expect(incomingFrom('')).toEqual(['gcp', 'azure', 'digitalocean'])
    expect(incomingFrom('gcp')).toEqual(['azure', 'digitalocean'])
    expect(incomingFrom('bogus, azure ')).toEqual(['gcp', 'digitalocean'])
    expect(incomingFrom('gcp,azure,digitalocean')).toEqual([])
  })
})
