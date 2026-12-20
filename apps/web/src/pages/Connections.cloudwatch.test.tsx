import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { DemoApi } from '../api/demo'
import { ApiError } from '../api/types'
import { ApiProvider } from '../app/context'
import { createAppRouter } from '../app/router'

// The CloudWatch opt-in is on each AWS connection with the map on (plan Task 30): the same
// component as on the application page.

function mount(available: boolean) {
  const api = new DemoApi(0)
  api.openSample()
  if (!available) vi.spyOn(api, 'getCloudWatch').mockRejectedValue(new ApiError(404, 'Not available for this workspace.'))
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = createAppRouter({ api, queryClient }, createMemoryHistory({ initialEntries: ['/settings/connections'] }))
  render(
    <ApiProvider api={api}>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </ApiProvider>,
  )
}

beforeEach(() => localStorage.clear())
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('Connections: CloudWatch opt-in', () => {
  it('each AWS connection with the map on has the opt-in entry', async () => {
    mount(true)
    expect(await screen.findByRole('button', { name: 'Turn on traffic reading' })).toBeTruthy()
  })

  it('nothing when the workspace has no deployment advice', async () => {
    mount(false)
    await screen.findByRole('heading', { name: 'Connections' })
    await vi.waitFor(() => expect(screen.queryByText('Loading…')).toBeNull())
    expect(screen.queryByRole('button', { name: /traffic reading/ })).toBeNull()
  })
})
