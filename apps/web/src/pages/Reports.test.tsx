import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { DemoApi } from '../api/demo'
import { ApiProvider } from '../app/context'
import { createAppRouter } from '../app/router'
import { ReportDocument } from './Reports'

describe('Monthly report: against the month before', () => {
  afterEach(cleanup)

  it.each([
    // The API keeps one place, so a small fall arrives as -0 and a small rise as 0.
    [-0, -0.2, 'under 1%'],
    [0, 0.2, 'under 1%'],
    [-0.4, -3, 'under 1%'],
    [0, 0, '0%'],
    [11.1, 50, '+11.1%'],
    [-1.4, -7, '-1.4%'],
  ])('words a change of %s percent (USD %s)', async (changePercent, changeUsd, words) => {
    const api = new DemoApi(0)
    api.openSample()
    const tenantId = (await api.me()).memberships[0]!.tenantId
    const { latestMonth } = await api.listReports(tenantId)
    const { report } = await api.getReport(tenantId, latestMonth)
    render(<ReportDocument report={{ ...report, spend: { ...report.spend, changePercent, changeUsd } }} />)
    const label = screen.getByText('Against the month before')
    expect(label.nextElementSibling?.textContent).toBe(words)
  })
})

describe('Monthly report: sending it again', () => {
  afterEach(cleanup)

  it.each([
    // Held back: an earlier send's answer never came, or this send's did not; either way
    // delivery is not confirmed, and it is not sent to them again.
    [0, 1, "Saved. We can't confirm delivery to 1 recipient; they may have it, so it won't be sent to them again."],
    [2, 3, "Sent to 2 recipients. We can't confirm delivery to 3 recipients; they may have it, so it won't be sent to them again."],
    [0, 0, 'Saved; nobody gets it by email.'],
  ])('says who got it when %s went and %s were held back', async (sentTo, heldBack, words) => {
    const api = new DemoApi(0)
    api.openSample()
    const tenantId = (await api.me()).memberships[0]!.tenantId
    const { latestMonth } = await api.listReports(tenantId)
    const { report } = await api.getReport(tenantId, latestMonth)
    vi.spyOn(api, 'sendReport').mockResolvedValue({ sentTo, heldBack, report })
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const router = createAppRouter({ api, queryClient }, createMemoryHistory({ initialEntries: ['/reports'] }))
    render(
      <ApiProvider api={api}>
        <QueryClientProvider client={queryClient}>
          <RouterProvider router={router} />
        </QueryClientProvider>
      </ApiProvider>,
    )
    await userEvent.setup().click(await screen.findByRole('button', { name: /send/i }))
    expect(await screen.findByText(words)).toBeTruthy()
  })
})
