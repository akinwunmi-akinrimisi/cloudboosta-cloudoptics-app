import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import { DemoApi } from '../api/demo'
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
