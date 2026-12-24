// Shared set-up for the application screens' tests: a demo workspace with one AWS connection
// whose map is on, the server's captured JSON as the starting data, and the real router.

import { readFileSync } from 'node:fs'
import { join } from 'node:path'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { render } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { expect, vi } from 'vitest'

import capturedAppCosts from '../../api/__fixtures__/costmap-application-costs.json'
import capturedDetail from '../../api/__fixtures__/costmap-application.json'
import capturedList from '../../api/__fixtures__/costmap-applications.json'
import capturedCosts from '../../api/__fixtures__/costmap-costs.json'
import type { ApplicationCosts, ConnectionGroups, GroupDetail, MapCosts, MapCoverage } from '../../api/costmap'
import type { ViewCurrency } from '../../lib/currency'
import type { Shown } from '../../lib/money'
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

/** Group ids in the captured list, by name. */
export const GROUP = {
  reports: '00000000-0000-4000-8000-000000000002',
  analytics: '00000000-0000-4000-8000-000000000003',
  shared: '00000000-0000-4000-8000-000000000004',
  adminAlb: '00000000-0000-4000-8000-000000000005',
  batch: '00000000-0000-4000-8000-000000000006',
  shopDev: '00000000-0000-4000-8000-000000000007',
  web: '00000000-0000-4000-8000-000000000008',
} as const

/** A USD reader's amount as the cost routes send it (fx.shown.ShownMoney). */
export function usdShown(amount: string): Shown {
  return { amount, currency: 'USD', kind: 'days', estimated: false, rate: null, rateDate: null, basis: null, noRate: false }
}

const app = (groupId: string, cost: string, sharedIn: string) => ({
  groupId,
  costUsd: `${cost}0000`,
  sharedInUsd: `${sharedIn}0000`,
  costShown: usdShown(cost),
  sharedInShown: usdShown(sharedIn),
})

/**
 * The captured costs entry, re-pointed at the captured list's groups: every part below adds up
 * to the total (288.50), as the server's do.
 */
export function costsFor(connectionId: string, over: Partial<MapCosts> = {}): MapCosts[] {
  const [base] = capturedCosts as unknown as MapCosts[]
  return [
    {
      ...base!,
      connectionId,
      totalUsd: '288.500000',
      totalShown: usdShown('288.50'),
      // As the server shares them out (costmap/local.py): they add up to the total.
      summary: [
        { key: 'applications', shown: usdShown('205.50') },
        { key: 'shared', shown: usdShown('15.00') },
        { key: 'not-in-application', shown: usdShown('8.00') },
        { key: 'data-transfer', shown: usdShown('4.00') },
        { key: 'not-tied-Credit', shown: usdShown('-5.00') },
        { key: 'not-tied-Tax', shown: usdShown('3.00') },
        { key: 'not-found', shown: usdShown('58.00') },
      ],
      applications: [
        app(GROUP.shopDev, '30.00', '0.00'),
        app(GROUP.web, '120.00', '20.00'),
        app(GROUP.adminAlb, '45.50', '0.00'),
        app(GROUP.reports, '10.00', '0.00'),
        app(GROUP.analytics, '0.00', '0.00'),
      ],
      shared: [{ groupId: GROUP.shared, costUsd: '15.000000', costShown: usdShown('15.00') }],
      notInApplicationUsd: '8.000000',
      dataTransferNotTied: [{ accountId: '111122223333', region: 'us-east-1', costUsd: '4.000000', costShown: usdShown('4.00') }],
      notTied: [
        { category: 'Credit', costUsd: '-5.000000', costShown: usdShown('-5.00') },
        { category: 'Tax', costUsd: '3.000000', costShown: usdShown('3.00') },
      ],
      ...over,
    },
  ]
}

/** The captured application costs, changed as a test needs. */
export function appCostsFor(connectionId: string, over: Partial<ApplicationCosts> = {}): ApplicationCosts {
  return { ...(capturedAppCosts as unknown as ApplicationCosts), connectionId, ...over }
}

/** A demo workspace for `role`; `currency` is the viewer's own choice (CUR AC3), USD by default. */
export async function workspace(role: Role, currency: ViewCurrency = 'USD') {
  const api = new DemoApi(0)
  await api.signIn('ngozi@example.com')
  const tenant = await api.createTenant({ name: 'Abuja Analytics', countryCode: 'NG' })
  const setup = await api.createConnection(tenant.id, {
    awsAccountId: '210987654321',
    accountType: 'standalone',
    createCurExport: true,
  })
  await api.validateConnection(tenant.id, setup.connection.id)
  await api.updateMe(currency)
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

const TOKENS = readFileSync(join(import.meta.dirname, '../../../../../packages/design-tokens/tokens.css'), 'utf8')
const NOT_COLOUR = /^text-(xs|sm|base|lg|xl|\d?xl|left|right|center|wrap|nowrap|balance|ellipsis|clip)$/

/** Every bg-* and text-* colour class on the element is a colour the theme defines (jsdom has no
 *  Tailwind, so an unknown class would silently paint nothing: axe found `bg-code-bg` that way). */
export function expectThemeColours(el: Element) {
  const classes = [...el.classList].filter((c) => /^(bg|text)-/.test(c) && !NOT_COLOUR.test(c))
  expect(classes.length).toBeGreaterThan(0)
  for (const c of classes) expect(TOKENS, c).toContain(`--color-${c.replace(/^(bg|text)-/, '')}:`)
}

/**
 * The API's sentences for an option's reason after the daily drift check (PR #193, head 8c3ebae:
 * `report/copy.py` REASON_TEXT, keyed as in `deploy/rank.py`). The options route sends the
 * sentence, not the key, in `OptionRow.reason`; the web shows it as text.
 */
export const DRIFT_REASON = {
  // A held recommendation today's rank would have demoted: still recommended, with this note.
  trafficRechecking: "Traffic has changed; we're re-checking this recommendation.",
  // Listed: another option is already recommended and stays until the check withdraws it.
  keepsCurrent:
    'We already recommend another way of running this app, and we keep that until our daily check shows it has stopped saving money. We check this one every day too.',
  // Listed: waiting for its saving to hold for 7 days in a row.
  savingNotSteady: 'This could save money. We recommend it once the saving has held for 7 days in a row; we check it every day.',
  // Listed: withdrawn after 14 days in a row at or below zero.
  trafficChanged: "This app's traffic has changed and this no longer saves money, so we no longer recommend it. We keep checking it every day.",
} as const
