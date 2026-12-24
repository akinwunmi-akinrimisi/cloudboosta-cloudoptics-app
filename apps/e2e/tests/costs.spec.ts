import { expect, test } from '@playwright/test'

import { expectNaira, openSignedIn, seedWorkspace, shownText, usd, type Shown } from './support'

// J2 and the currency switch (docs/11f §1.4, PRD v2 CUR): the totals the API computed from the
// fixture bills, in USD (everyone's first choice) and in naira at the staff rate once the person
// picks NGN. A converted amount is a button whose rate tip stays hidden until hover or focus, so
// the tile is read as rendered (innerText).

test('Overview and Cost Explorer show the bills in USD and in naira', async ({ page, request }) => {
  const ws = await seedWorkspace(request, { scan: false })
  const summary = await ws.api.get<{ monthToDate: { effective: number }; previousMonth: number }>(
    `/v1/tenants/${ws.tenantId}/costs/summary`,
  )
  const mtd = summary.monthToDate.effective
  expect(mtd).toBeGreaterThan(0)

  await openSignedIn(page, ws.api.token, ws.tenantId)
  await expect(page.getByRole('heading', { name: 'Overview' })).toBeVisible()
  await expect(page.getByText(`${ws.name} · bills paid in NGN · Africa/Lagos`)).toBeVisible()
  const tile = page.getByText('Month-to-date spend', { exact: true }).locator('xpath=following-sibling::p[1]')
  await expect(tile).toHaveText(usd(mtd), { useInnerText: true })
  await expect(page.getByText('Amounts are shown in US dollars')).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Daily spend' })).toBeVisible()

  const currency = page.getByRole('group', { name: 'Show amounts in' })
  await currency.getByRole('button', { name: 'NGN' }).click()
  await expect(currency.getByRole('button', { name: 'NGN' })).toHaveAttribute('aria-pressed', 'true')
  // The figure is the server's: each day at its own rate, added, rounded once (CUR AC7).
  const naira = await ws.api.get<{ monthToDate: { effectiveShown: Shown } }>(`/v1/tenants/${ws.tenantId}/costs/summary`)
  expect(naira.monthToDate.effectiveShown).toMatchObject({ currency: 'NGN', estimated: false, noRate: false })
  const mtdNaira = shownText(naira.monthToDate.effectiveShown)
  await expect(tile).toHaveText(mtdNaira, { useInnerText: true })
  await expectNaira(tile, mtd)
  await expect(page.getByText(/Official rate set by Cloudoptics staff/)).toBeVisible()
  await expect(page.getByText('1 USD = NGN 1,550.00', { exact: true })).toBeVisible()
  // The rate is on the amount itself, on hover or focus (CUR AC6).
  await tile.getByRole('button').focus()
  // Month to date is a sum over days, each at its own rate: here one rate for every day.
  await expect(page.getByRole('tooltip').filter({ hasText: /^1 USD = NGN 1,550\.00 on each day: the official rate\.$/ })).toBeVisible()
  await page.keyboard.press('Escape')
  // The choice is saved: a fresh load keeps naira.
  await page.reload()
  await expect(tile).toHaveText(mtdNaira, { useInnerText: true })

  await page.getByRole('navigation', { name: 'Main' }).getByRole('link', { name: 'Cost Explorer' }).click()
  await expect(page.getByRole('heading', { name: 'Cost Explorer' })).toBeVisible()
  await expect(page.getByRole('heading', { name: /^Spend by service/ })).toBeVisible()
  const ec2 = page.getByRole('row', { name: /^AmazonEC2 / })
  await expect(ec2).toHaveText(/₦[\d,]+\.\d{2}/, { useInnerText: true })
  await expect(ec2).not.toHaveText(/\$/, { useInnerText: true })
  await expect(page.getByRole('img', { name: /^Daily spend, 30 days, ₦[\d,]+\.\d{2} in total$/ })).toBeVisible()
  // Back to USD for everything.
  await page.getByRole('group', { name: 'Show amounts in' }).getByRole('button', { name: 'USD' }).click()
  await expect(page.getByRole('img', { name: /^Daily spend, 30 days, \$[\d,]+\.\d{2} in total$/ })).toBeVisible()
  const daily = await ws.api.get<{ points: { amount?: number; effective?: number }[] }>(
    `/v1/tenants/${ws.tenantId}/costs/daily`,
  )
  expect(daily.points.length).toBeGreaterThan(0)
})
