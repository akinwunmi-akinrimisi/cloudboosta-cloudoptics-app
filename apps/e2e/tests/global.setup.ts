import { expect, test as setup } from '@playwright/test'

import { API_URL, NGN_RATE, signInStaff } from './support'

setup('the stack is the E2E stack, with an NGN reference rate', async ({ request }) => {
  // Never run this suite against anything but the local test-only API.
  const ready = await request.get(`${API_URL}/readyz`)
  expect(await ready.json()).toEqual({ status: 'ready', environment: 'test' })

  // Cloudoptics staff set the rate the workspace's local currency uses. Each day's cost converts
  // at that day's rate and a day with spend but no rate stays in USD (PRD v2 CUR AC7, fail
  // closed). The fixture bills cover every day of last month and of this month, to its last day,
  // so every one of those days gets a rate. Tomorrow gets one too, so a run that crosses midnight
  // UTC on a month's last day still finds a rate for its new "today" and shows no "≈".
  // Staff routes need a multi-factor session (every /v1/admin route).
  const staff = await signInStaff(request)
  const now = new Date()
  const today = Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate())
  const monthEnd = Date.UTC(now.getUTCFullYear(), now.getUTCMonth() + 1, 0)
  const last = Math.max(monthEnd, today + 86_400_000)
  for (let day = Date.UTC(now.getUTCFullYear(), now.getUTCMonth() - 1, 1); day <= last; day += 86_400_000) {
    await staff.send('POST', '/v1/admin/fx/rates', {
      currency: 'NGN',
      rate: String(NGN_RATE),
      rateDate: new Date(day).toISOString().slice(0, 10),
      basis: 'official',
      reason: 'E2E reference rate',
      confirm: true,
    })
  }
})
