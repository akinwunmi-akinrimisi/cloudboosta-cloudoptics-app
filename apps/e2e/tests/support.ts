import { randomBytes, randomInt } from 'node:crypto'

import type { APIRequestContext, Locator, Page } from '@playwright/test'
import { expect } from '@playwright/test'

/** Helpers that talk to the API directly: for setting up state a test is not about. */

export const API_URL = process.env.E2E_API_URL ?? 'http://127.0.0.1:8000'
/** Where the app is served, as on staging (VITE_BASE=/app/, docs/14 §7.2). */
export const APP_BASE = process.env.E2E_APP_BASE ?? '/app/'

/** An app route ('/overview') as a URL path under the app's base ('/app/overview'). */
export function appPath(route: string): string {
  return `${APP_BASE.replace(/\/$/, '')}${route}`
}

/** Cloudoptics staff in the E2E stack (CLOUDOPTICS_PLATFORM_ADMIN_EMAILS in server/serve.py). */
export const STAFF_EMAIL = 'fx-staff@example.com'
/** The reference NGN rate global.setup.ts sets. */
export const NGN_RATE = 1550

export function uniqueEmail(prefix: string): string {
  return `${prefix}-${randomBytes(4).toString('hex')}@example.com`
}

export function accountId(): string {
  return Array.from({ length: 12 }, () => randomInt(10)).join('')
}

export class Api {
  constructor(
    private readonly request: APIRequestContext,
    readonly token: string,
  ) {}

  private headers() {
    return { authorization: `Bearer ${this.token}` }
  }

  async get<T = unknown>(path: string): Promise<T> {
    const r = await this.request.get(`${API_URL}${path}`, { headers: this.headers() })
    expect(r.status(), `GET ${path}: ${await r.text()}`).toBeLessThan(300)
    return (await r.json()) as T
  }

  async send<T = unknown>(method: 'POST' | 'PATCH' | 'DELETE', path: string, data?: unknown): Promise<T> {
    const r = await this.request.fetch(`${API_URL}${path}`, { method, headers: this.headers(), data })
    expect(r.status(), `${method} ${path}: ${await r.text()}`).toBeLessThan(300)
    return (r.status() === 204 ? undefined : await r.json()) as T
  }
}

export async function devToken(
  request: APIRequestContext,
  email: string,
  { mfa = false, name = 'E2E User' }: { mfa?: boolean; name?: string } = {},
): Promise<string> {
  const r = await request.post(`${API_URL}/v1/dev/token`, { data: { email, name, mfa } })
  expect(r.ok(), await r.text()).toBeTruthy()
  return ((await r.json()) as { accessToken: string }).accessToken
}

/** Signs in as a user (and joins any workspace they were invited to, as `GET /v1/me` does). */
export async function signInApi(
  request: APIRequestContext,
  email: string,
  options: { mfa?: boolean; name?: string } = {},
): Promise<Api> {
  const api = new Api(request, await devToken(request, email, options))
  await api.get('/v1/me')
  return api
}

export interface IntentSetup {
  intent: { id: string }
  externalId: string
  connectionRef: string
}

/** What the CloudFormation stack's setup step sends when it is created in `account`. */
export function stackCallback(
  tenantId: string,
  setup: { externalId: string; connectionRef: string },
  account: string,
  requestType: 'Create' | 'Update' | 'Delete' = 'Create',
) {
  return {
    requestType,
    ref: setup.connectionRef,
    tenantId,
    externalId: setup.externalId,
    accountId: account,
    management: true,
    curBucket: `cloudoptics-cur-${account}`,
    curPrefix: 'cloudoptics',
    stackName: 'cloudoptics-access',
    templateVersion: '2.0.4',
  }
}

export async function sendStackCallback(request: APIRequestContext, body: ReturnType<typeof stackCallback>) {
  const r = await request.post(`${API_URL}/v1/cfn/callback`, { data: body })
  expect(r.ok(), await r.text()).toBeTruthy()
  return (await r.json()) as { connectionId: string; status: string }
}

export interface Workspace {
  api: Api
  email: string
  name: string
  tenantId: string
  connectionId: string
  account: string
}

/**
 * A workspace with a healthy connection, its bills loaded and its resources scanned and
 * analysed: what an admin has a day after connecting. Everything goes through the API
 * (the stack callback included); only AWS is fake.
 */
export async function seedWorkspace(
  request: APIRequestContext,
  { prefix = 'admin', bills = true, scan = true, mfa = false }: { prefix?: string; bills?: boolean; scan?: boolean; mfa?: boolean } = {},
): Promise<Workspace> {
  const email = uniqueEmail(prefix)
  const api = await signInApi(request, email, { mfa, name: 'Ada Admin' })
  const name = `E2E ${randomBytes(3).toString('hex')}`
  const tenant = await api.send<{ id: string }>('POST', '/v1/tenants', { name, countryCode: 'NG' })
  const setup = await api.send<IntentSetup>('POST', `/v1/tenants/${tenant.id}/connections/intents`)
  const account = accountId()
  const { connectionId } = await sendStackCallback(request, stackCallback(tenant.id, setup, account))
  const base = `/v1/tenants/${tenant.id}/connections/${connectionId}`
  if (bills) {
    // Production's worker polls the bucket; here the admin-only "load now" route stands in for it.
    const r = await api.send<{ status: string }>('POST', `${base}/ingest`)
    expect(r.status).toBe('succeeded')
  }
  if (scan) await api.send('POST', `${base}/scan`)
  return { api, email, name, tenantId: tenant.id, connectionId, account }
}

/** Adds a teammate with a role, through an invite they accept by signing in. */
export async function addTeammate(
  request: APIRequestContext,
  ws: Workspace,
  role: 'admin' | 'member' | 'viewer',
  options: { mfa?: boolean } = {},
): Promise<{ api: Api; email: string; userId: string }> {
  const email = uniqueEmail(role)
  await ws.api.send('POST', `/v1/tenants/${ws.tenantId}/invites`, { email, role })
  const api = await signInApi(request, email, { ...options, name: `Tess ${role}` })
  const members = await ws.api.get<{ userId: string; email: string }[]>(`/v1/tenants/${ws.tenantId}/members`)
  const userId = members.find((m) => m.email === email)?.userId
  expect(userId, `${email} joined`).toBeTruthy()
  return { api, email, userId: userId as string }
}

/** Cloudoptics staff (STAFF_EMAIL) with a multi-factor session: the staff console needs both. */
export async function signInStaff(request: APIRequestContext): Promise<Api> {
  return signInApi(request, STAFF_EMAIL, { mfa: true, name: 'FX Staff' })
}

/**
 * The staff console (/staff) as staff see it on a working day: an active read-only grant to a
 * workspace, so the grant list has a row with its buttons and the header links back to the app.
 * The justification carries a long unbroken URL, as real ones do.
 */
export async function seedSupportGrant(request: APIRequestContext): Promise<{ staff: Api; ws: Workspace }> {
  const ws = await seedWorkspace(request, { prefix: 'supported', bills: false, scan: false })
  const staff = await signInStaff(request)
  await staff.send('POST', '/v1/admin/support-access', {
    tenantId: ws.tenantId,
    justification: `Customer reports missing bills, see https://support.example.com/tickets/${ws.tenantId}/conversation`,
    ticketRef: `ZD-${randomInt(100_000, 999_999)}`,
    durationMinutes: 30,
  })
  return { staff, ws }
}

/** Opens the app signed in with `token`, in workspace `tenantId` (the app's own storage keys). */
export async function openSignedIn(page: Page, token: string, tenantId?: string, path = '/overview') {
  await page.addInitScript(
    ([t, tenant]) => {
      window.sessionStorage.setItem('co.token', t)
      if (tenant) window.localStorage.setItem('co.tenant', tenant)
    },
    [token, tenantId ?? ''] as const,
  )
  await page.goto(appPath(path))
}

/**
 * The key that moves focus to the next link in this browser, or null if no key does.
 *
 * Chrome Tabs to links. Safari, by default, Tabs only between form fields and buttons: links
 * (the skip link among them) need Option+Tab, or Tab once "Press Tab to highlight each item on
 * a webpage" is on (Settings, Advanced). Playwright's WebKit builds differ by platform (on
 * Windows neither Tab nor Alt+Tab reaches a link), so ask the browser: Tab, then Alt+Tab, on a
 * scratch page with a button and a link. Callers check links some other honest way when null.
 */
export async function linkTabKey(page: Page): Promise<string | null> {
  const probe = await page.context().newPage()
  try {
    await probe.setContent('<button id="start">Start</button><a id="link" href="#x">Link</a>')
    for (const key of ['Tab', 'Alt+Tab']) {
      await probe.focus('#start')
      await probe.keyboard.press(key)
      if (await probe.evaluate(() => document.activeElement?.id === 'link')) return key
    }
    return null
  } finally {
    await probe.close()
  }
}

export function usd(amount: number): string {
  return new Intl.NumberFormat('en', { style: 'currency', currency: 'USD', currencyDisplay: 'narrowSymbol' }).format(
    amount,
  )
}

/** An amount as the API shows it (`ShownMoney`): a decimal string, rounded once by the server. */
export interface Shown {
  amount: string
  currency: string
  estimated: boolean
  noRate: boolean
}

/** A shown amount as the page lays it out (apps/web lib/money.ts showMoney): never converted here. */
export function shownText(s: Shown): string {
  const digits = s.amount.includes('.') ? s.amount.length - s.amount.indexOf('.') - 1 : 0
  const text = new Intl.NumberFormat('en', {
    style: 'currency',
    currency: s.currency,
    currencyDisplay: 'narrowSymbol',
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  }).format(s.amount as `${number}`)
  return s.estimated ? `≈${text}` : text
}

/**
 * The month-to-date tile in naira (PRD v2 CUR AC7): the API converts each day's cost at that
 * day's rate (1,550 on every day here) and rounds the sum once, so it is within half a cent's
 * worth of the tile's USD figure (itself rounded to the cent) times 1,550: never that rounded
 * USD figure times the rate, rounded again.
 */
export async function expectNaira(tile: Locator, usdAmount: number): Promise<void> {
  await expect(tile).toHaveText(/^₦[\d,]+\.\d{2}$/, { useInnerText: true })
  const naira = Number((await tile.innerText()).replace(/[₦,]/g, ''))
  expect(Math.abs(naira - usdAmount * NGN_RATE)).toBeLessThanOrEqual(0.005 * NGN_RATE + 0.005)
}
