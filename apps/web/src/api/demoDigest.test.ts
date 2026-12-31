import { describe, expect, it, vi } from 'vitest'

import { DemoApi } from './demo'

const daysAgo = (n: number) => new Date(Date.now() - n * 86_400_000).toISOString().slice(0, 10)

/** A sample workspace whose last week cost `spend` and the week before `previous`, in USD. */
async function subject(spend: number, previous: number): Promise<string> {
  const api = new DemoApi(0)
  api.openSample()
  const tenantId = (await api.me()).memberships[0]!.tenantId
  const daily = await api.costDaily(tenantId, 21)
  // One day of each week: the Monday of last week and of the week before.
  const monday = ((new Date(`${daysAgo(0)}T00:00:00Z`).getUTCDay() + 6) % 7) + 7
  vi.spyOn(api, 'costDaily').mockResolvedValue({
    ...daily,
    points: [
      { ...daily.points[0]!, date: daysAgo(monday + 7), amount: previous },
      { ...daily.points[0]!, date: daysAgo(monday), amount: spend },
    ],
  })
  return (await api.digestPreview(tenantId)).subject
}

describe("the demo's weekly digest subject", () => {
  it.each([
    [996.99, 'under 1%'],
    [1003, 'under 1%'],
    [1000, '0%'],
    [1100, '+10%'],
    [900, '-10%'],
  ])('words %s against 1,000 as the API does', async (spend, words) => {
    expect(await subject(spend, 1000)).toMatch(new RegExp(`spent \\(${words.replace('+', '\\+')} on the week before\\)$`))
  })
})
