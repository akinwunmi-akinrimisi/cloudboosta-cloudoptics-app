// Shared set-up for the staff screens' tests: a signed-in Cloudoptics staff member (the demo has
// no staff) and the real router.
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { vi } from 'vitest'

import { DemoApi } from '../../api/demo'
import { ApiProvider } from '../../app/context'
import { STALE_TIME } from '../../app/queryDefaults'
import { createAppRouter } from '../../app/router'

/** The app's own `staleTime` (main.tsx's QueryClient), for tests whose answer depends on it. */
export const APP_STALE_TIME = STALE_TIME

/**
 * `before` runs ahead of the first render, for spies on calls the page makes as it loads.
 * `staleTime` is 0 unless given (`APP_STALE_TIME` to run as the app does).
 */
export async function staffAt(path: string, staff = true, before?: (api: DemoApi) => void, staleTime = 0) {
  const api = new DemoApi(0)
  await api.signIn('support@cloudoptics.example')
  const me = await api.me()
  vi.spyOn(api, 'me').mockResolvedValue({ ...me, staff })
  before?.(api)
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime } } })
  const router = createAppRouter({ api, queryClient }, createMemoryHistory({ initialEntries: [path] }))
  render(
    <ApiProvider api={api}>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </ApiProvider>,
  )
  return { api, router, queryClient, user: userEvent.setup() }
}
