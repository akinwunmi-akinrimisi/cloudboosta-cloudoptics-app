// Shared set-up for the staff screens' tests: a signed-in Cloudoptics staff member (the demo has
// no staff) and the real router.
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { vi } from 'vitest'

import { DemoApi } from '../../api/demo'
import { ApiProvider } from '../../app/context'
import { createAppRouter } from '../../app/router'

export async function staffAt(path: string, staff = true) {
  const api = new DemoApi(0)
  await api.signIn('support@cloudoptics.example')
  const me = await api.me()
  vi.spyOn(api, 'me').mockResolvedValue({ ...me, staff })
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = createAppRouter({ api, queryClient }, createMemoryHistory({ initialEntries: [path] }))
  render(
    <ApiProvider api={api}>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </ApiProvider>,
  )
  return { api, router, user: userEvent.setup() }
}
