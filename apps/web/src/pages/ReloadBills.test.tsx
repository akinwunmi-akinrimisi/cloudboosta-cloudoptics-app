import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import type { Api, Connection, ReloadStatus } from '../api/types'
import { ApiProvider } from '../app/context'
import { ReloadBills } from './ReloadBills'

// MAP-RELOAD: after a change in how Cloudoptics reads bills, the poll reloads the months read
// before it on its own (reason mapping_change). The admin sees why, and that nothing is asked of them.

const CONNECTION = { id: 'c1', provider: 'aws', curBucket: 'acme-cur' } as Connection

function status(overrides: Partial<ReloadStatus>): ReloadStatus {
  return {
    connectionId: 'c1',
    status: 'succeeded',
    period: null,
    requestedAt: '2026-12-26T06:17:00Z',
    finishedAt: '2026-12-26T06:19:00Z',
    periods: [],
    error: null,
    nextAllowedAt: null,
    reason: 'requested',
    ...overrides,
  }
}

function show(s: ReloadStatus) {
  const api = { reloadStatus: async () => s } as unknown as Api
  render(
    <ApiProvider api={api}>
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <ReloadBills connection={CONNECTION} tenantId="t1" />
      </QueryClientProvider>
    </ApiProvider>,
  )
}

describe('ReloadBills result', () => {
  afterEach(cleanup)

  it('says an automatic reload after a mapping change was Cloudoptics’ own', async () => {
    show(
      status({
        reason: 'mapping_change',
        periods: [
          { period: '2026-11', outcome: 'reloaded', version: 'v1', detail: null },
          { period: '2026-07', outcome: 'not_in_bucket', version: null, detail: null },
        ],
      }),
    )
    expect(await screen.findByText(/Bills reloaded: the months Cloudoptics read before it changed how it reads bills/)).toBeTruthy()
    expect(screen.getByText('Cloudoptics did this on its own. There is nothing for you to do.')).toBeTruthy()
    expect(screen.getByText(/November 2026: Reloaded/)).toBeTruthy()
    expect(screen.queryByText(/all months in the export/)).toBeNull()
  })

  it('says when an automatic reload found nothing left', async () => {
    show(status({ reason: 'mapping_change' }))
    expect(await screen.findByText(/Nothing was left to reload/)).toBeTruthy()
  })

  it('shows an asked-for reload as before', async () => {
    show(status({ periods: [{ period: '2026-11', outcome: 'unchanged', version: 'v1', detail: null }] }))
    expect(await screen.findByText(/Bills reloaded: all months in the export/)).toBeTruthy()
    expect(screen.queryByText(/on its own/)).toBeNull()
  })

  it('names an automatic reload while it runs', async () => {
    show(status({ status: 'running', finishedAt: null, reason: 'mapping_change' }))
    expect(await screen.findByText(/Reloading the months Cloudoptics read before it changed how it reads bills/)).toBeTruthy()
  })
})
