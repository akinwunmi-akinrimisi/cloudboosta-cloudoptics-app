// Shared set-up for the application screens' tests: a demo workspace with one AWS connection
// whose map is on, the server's captured JSON as the starting data, and the real router.

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { vi } from 'vitest'

import capturedDetail from '../../api/__fixtures__/costmap-application.json'
import capturedList from '../../api/__fixtures__/costmap-applications.json'
import type { ConnectionGroups, GroupDetail, MapCoverage } from '../../api/costmap'
import { DemoApi } from '../../api/demo'
import type { Role } from '../../api/types'
import { ApiProvider } from '../../app/context'
import { createAppRouter } from '../../app/router'

export const CONNECTION = '00000000-0000-4000-8000-000000000001'

/** The captured list, for this test's connection id. */
export function listFor(connectionId: string): ConnectionGroups[] {
  const raw = JSON.stringify(capturedList).replaceAll(CONNECTION, connectionId)
  return JSON.parse(raw) as ConnectionGroups[]
}

/** The captured detail (a confirmed group with answers), changed as a test needs. */
export function detailFor(connectionId: string, over: Partial<GroupDetail> = {}): GroupDetail {
  const raw = JSON.stringify(capturedDetail).replaceAll(CONNECTION, connectionId)
  return { ...(JSON.parse(raw) as GroupDetail), ...over }
}

/** The captured detail as the suggestion it was before it was confirmed. */
export function suggestionFor(connectionId: string, over: Partial<GroupDetail> = {}): GroupDetail {
  return detailFor(connectionId, {
    status: 'suggested',
    confirmedAt: null,
    confirmedWithoutEdit: null,
    answers: null,
    answered: false,
    version: 1,
    ...over,
  })
}

export async function workspace(role: Role) {
  const api = new DemoApi(0)
  await api.signIn('ngozi@example.com')
  const tenant = await api.createTenant({ name: 'Abuja Analytics', countryCode: 'NG' })
  const setup = await api.createConnection(tenant.id, {
    awsAccountId: '210987654321',
    accountType: 'standalone',
    createCurExport: true,
  })
  await api.validateConnection(tenant.id, setup.connection.id)
  const me = await api.me()
  vi.spyOn(api, 'me').mockResolvedValue({ ...me, memberships: me.memberships.map((m) => ({ ...m, role })) })
  const coverage: MapCoverage = {
    connectionId: setup.connection.id,
    mapAccess: 'on',
    mapCheckedAt: '2026-12-16T09:00:00Z',
    lastRun: null,
    latest: {
      snapshotId: '00000000-0000-4000-8000-0000000000aa',
      status: 'succeeded',
      startedAt: '2026-12-16T09:00:00Z',
      finishedAt: '2026-12-16T09:01:00Z',
      regions: ['us-east-1'],
      nodeCount: 75,
      countsByKind: { ec2_instance: 9 },
      couldntSee: [],
    },
  }
  vi.spyOn(api, 'mapCoverage').mockResolvedValue([coverage])
  return { api, tenantId: tenant.id, connectionId: setup.connection.id }
}

export function open(api: DemoApi, path: string) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = createAppRouter({ api, queryClient }, createMemoryHistory({ initialEntries: [path] }))
  render(
    <ApiProvider api={api}>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </ApiProvider>,
  )
  return { user: userEvent.setup(), router, queryClient }
}
