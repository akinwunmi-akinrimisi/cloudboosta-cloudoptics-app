import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { DemoApi } from '../api/demo'
import { ApiProvider } from '../app/context'
import { WhatChanged } from './Forecast'

describe('What changed: the total', () => {
  afterEach(cleanup)

  it.each([
    [1003, 3, '(under 1%)'],
    [996.99, -3.01, '(under 1%)'],
    [1000, 0, '(0%)'],
    [1100, 100, '(+10%)'],
  ])('words a total of %s against 1,000', async (usd, changeUsd, words) => {
    const api = new DemoApi(0)
    api.openSample()
    const tenantId = (await api.me()).memberships[0]!.tenantId
    const changes = await api.costChanges(tenantId)
    vi.spyOn(api, 'costChanges').mockResolvedValue({ ...changes, usd, previousUsd: 1000, changeUsd })
    render(
      <ApiProvider api={api}>
        <QueryClientProvider client={new QueryClient()}>
          <WhatChanged tenantId={tenantId} />
        </QueryClientProvider>
      </ApiProvider>,
    )
    const line = (await screen.findByRole('heading', { name: 'What changed' })).nextElementSibling
    expect(line?.textContent?.endsWith(` ${words}`)).toBe(true)
  })
})
