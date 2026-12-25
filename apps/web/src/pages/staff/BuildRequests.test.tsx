import { cleanup, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import staffBuilds from '../../api/__fixtures__/deploy.buildrequests.staff.json'
import staffClosed from '../../api/__fixtures__/deploy.buildrequest.staff.closed.json'
import type { DemoApi } from '../../api/demo'
import type { StaffBuildRequest } from '../../api/deploy'
import { ApiError } from '../../api/types'
import { BUILD_STATUS, STAFF } from './words'
import { staffAt } from './testing'

// Plan Task 35 (Task 28): build requests, with the "changed" badge and the status control. The
// email to Cloudboosta carries only the link to /staff/build-requests/{id} (S48).

beforeEach(() => localStorage.clear())
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

const list = () => screen.findByRole('table', { name: STAFF.buildsTitle })

describe('Staff: build requests', () => {
  it('changed badge on build requests', async () => {
    await staffAt('/staff/build-requests')
    const rows = within(await list()).getAllByRole('row').slice(1)
    // The working list, as #199 sends it: a closed request (ECS Express Mode) is not in it.
    expect(rows).toHaveLength(2)
    expect(rows.some((r) => r.textContent!.includes('ECS Express Mode'))).toBe(false)
    const changed = rows.filter((r) => within(r).queryByText(STAFF.changed))
    expect(changed).toHaveLength(1)
    expect(changed[0]!.textContent).toContain('Lagos Grocers')
    // The badge says what it means in words (not colour only).
    expect(within(changed[0]!).getByText(STAFF.changedNote)).toBeTruthy()
    expect(screen.getByText(STAFF.audit)).toBeTruthy()
  })

  it('the status control sets contacted or closed', async () => {
    const { user, api } = await staffAt('/staff/build-requests')
    const set = vi.spyOn(api, 'setBuildRequestStatus')
    const rows = within(await list()).getAllByRole('row').slice(1)
    const open = rows.find((r) => r.textContent!.includes(BUILD_STATUS.open))!
    const select = within(open).getByRole('combobox') as HTMLSelectElement
    expect([...select.options].map((o) => o.value)).toEqual(['contacted', 'closed'])
    await user.selectOptions(select, 'contacted')
    await user.click(within(open).getByRole('button', { name: STAFF.save }))
    expect(set).toHaveBeenCalledWith('br-0001', 'contacted')
    // Still in the list: focus goes to the line that says it was saved (WCAG 2.4.3).
    await waitFor(() => expect(document.activeElement?.textContent).toBe(STAFF.statusSaved(BUILD_STATUS.contacted)))
    expect(within(open).getAllByText(BUILD_STATUS.contacted, { exact: false }).length).toBeGreaterThan(0)
  })

  it('a closed request leaves the list: focus goes to the list heading and the closing is announced', async () => {
    const { user } = await staffAt('/staff/build-requests')
    const rows = within(await list()).getAllByRole('row').slice(1)
    const open = rows.find((r) => r.textContent!.includes(BUILD_STATUS.open))!
    await user.selectOptions(within(open).getByRole('combobox'), 'closed')
    await user.click(within(open).getByRole('button', { name: STAFF.save }))
    // #199 hides closed requests from the working list, so the row and its control go.
    await waitFor(() => expect(within(screen.getByRole('table', { name: STAFF.buildsTitle })).queryByText('ECS on Fargate')).toBeNull())
    const heading = screen.getByRole('heading', { level: 1, name: STAFF.buildsTitle })
    await waitFor(() => expect(document.activeElement).toBe(heading))
    // Said in a live region, since the row that said "Saved" is gone.
    expect(screen.getByText(STAFF.closedGone('ECS on Fargate', 'Kola Pay')).closest('[role="status"]')).not.toBeNull()
  })

  it('the link in the email marks its request', async () => {
    let read = vi.fn()
    await staffAt('/staff/build-requests/br-0002', true, (api) => {
      read = vi.spyOn(api, 'getStaffBuildRequest')
    })
    const rows = within(await list()).getAllByRole('row').slice(1)
    const marked = rows.filter((r) => r.getAttribute('aria-current') === 'true')
    expect(marked).toHaveLength(1)
    expect(marked[0]!.textContent).toContain('Lagos Grocers')
    expect(within(marked[0]!).getByText(STAFF.fromEmail)).toBeTruthy()
    // In the working list: nothing more to read.
    expect(read).not.toHaveBeenCalled()
    expect(screen.queryByRole('region', { name: STAFF.fromEmail })).toBeNull()
  })
})

// 3d-10c: the email links to a request staff may have closed since. Closed requests are not in the
// working list, so the page reads that one by id (`GET /v1/admin/costmap/build-requests/{id}`).
describe('Staff: the link in the email, to a request not in the list', () => {
  const heading = () => screen.getByRole('heading', { level: 1, name: STAFF.buildsTitle })
  // The page's status line (the audit banner is a status too).
  const said = () => screen.getAllByRole('status').find((s) => s.textContent !== STAFF.audit)!

  it('a closed request is shown closed: focus goes to the page heading and a status line says so', async () => {
    let read = vi.fn()
    await staffAt('/staff/build-requests/br-0003', true, (api) => {
      read = vi.spyOn(api, 'getStaffBuildRequest')
    })
    const shown = await screen.findByRole('region', { name: STAFF.fromEmail })
    expect(read).toHaveBeenCalledWith('br-0003')
    expect(shown.textContent).toContain('ECS Express Mode')
    expect(shown.textContent).toContain('br-0003')
    expect(shown.textContent).toContain('Kola Pay')
    expect(within(shown).getByText(BUILD_STATUS.closed)).toBeTruthy()
    // Closed stays closed (#199): no control to change it.
    expect(within(shown).queryByRole('combobox')).toBeNull()
    // Not in the working list: no row of it there, and the list itself is still shown.
    const rows = within(await list()).getAllByRole('row').slice(1)
    expect(rows.some((r) => r.textContent!.includes('ECS Express Mode'))).toBe(false)
    expect(said().textContent).toBe(STAFF.emailNotListed('ECS Express Mode', 'Kola Pay', BUILD_STATUS.closed))
    await waitFor(() => expect(document.activeElement).toBe(heading()))
  })

  it('a request closed on this page stays in view as closed', async () => {
    const { user } = await staffAt('/staff/build-requests/br-0001')
    const rows = within(await list()).getAllByRole('row').slice(1)
    const mine = rows.find((r) => r.getAttribute('aria-current') === 'true')!
    await user.selectOptions(within(mine).getByRole('combobox'), 'closed')
    await user.click(within(mine).getByRole('button', { name: STAFF.save }))
    const shown = await screen.findByRole('region', { name: STAFF.fromEmail })
    expect(within(shown).getByText(BUILD_STATUS.closed)).toBeTruthy()
    // The line says what this page did.
    expect(said().textContent).toBe(STAFF.closedGone('ECS on Fargate', 'Kola Pay'))
  })

  it('a request that no longer exists: a plain line, and focus on the heading', async () => {
    await staffAt('/staff/build-requests/br-9999')
    await list()
    await waitFor(() => expect(said().textContent).toBe(STAFF.emailGone))
    await waitFor(() => expect(document.activeElement).toBe(heading()))
    expect(screen.queryByRole('region', { name: STAFF.fromEmail })).toBeNull()
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('a cut link (the API answers 422 for an id that is not one): a plain line', async () => {
    await staffAt('/staff/build-requests/br-00', true, (api) => {
      vi.spyOn(api, 'getStaffBuildRequest').mockRejectedValue(new ApiError(422, 'Request validation failed', [{ field: 'request_id', message: 'Input should be a valid UUID' }]))
    })
    await waitFor(() => expect(said().textContent).toBe(STAFF.emailBadLink))
    await waitFor(() => expect(document.activeElement).toBe(heading()))
  })

  it("any other refusal is shown in the API's own words", async () => {
    await staffAt('/staff/build-requests/br-0003', true, (api) => {
      vi.spyOn(api, 'getStaffBuildRequest').mockRejectedValue(new ApiError(403, 'Cloudoptics staff only'))
    })
    expect((await screen.findByRole('alert')).textContent).toContain('Cloudoptics staff only')
    expect(said().textContent).toBe('')
  })
})

// 3d-10d: when staff contacted a request and closed it, and who closed it (#216, migration 0096).
// The captures (deploy.buildrequests.staff.json, deploy.buildrequest.staff.closed.json) carry all
// three null on the open row and all three set on the closed one. Their times are equal only
// because every capture is taken at one instant, so which time goes where is checked on the demo's
// br-0003 (contacted 3 Dec, closed 5 Dec). Times are read in one fixed zone so every expectation
// is a literal: Africa/Lagos (UTC+1, no summer time), as in the demo E2E.
describe('Staff: when a build request was asked for, contacted and closed, and who closed it', () => {
  beforeEach(() => vi.stubEnv('TZ', 'Africa/Lagos'))
  afterEach(() => vi.unstubAllEnvs())

  const rowOf = async (text: string) => within(await list()).getAllByRole('row').find((r) => r.textContent!.includes(text))!
  const fromEmail = () => screen.findByRole('region', { name: STAFF.fromEmail })
  /** The term → definition pairs of the lists inside `el`, as a screen reader reads them. */
  const facts = (el: HTMLElement) => new Map(within(el).queryAllByRole('term').map((dt) => [dt.textContent!.trim(), dt.nextElementSibling as HTMLElement]))
  /** A time element's machine time and what the reader sees. */
  const timeOf = (el: Element | null | undefined) => {
    const t = el?.querySelector('time')
    return t ? [t.getAttribute('datetime'), t.textContent] : null
  }
  const TIME_TERMS = [STAFF.contactedOn, STAFF.closedOn, STAFF.closedBy]
  const timeTerms = (el: HTMLElement) => [...facts(el).keys()].filter((t) => TIME_TERMS.includes(t))
  const listing = (rows: StaffBuildRequest[]) => (api: DemoApi) => {
    vi.spyOn(api, 'listStaffBuildRequests').mockResolvedValue(rows)
  }
  const byId = (row: StaffBuildRequest) => (api: DemoApi) => {
    vi.spyOn(api, 'getStaffBuildRequest').mockResolvedValue(row)
  }
  const capturedOpen = () => structuredClone(staffBuilds)[0] as StaffBuildRequest
  const capturedClosed = () => structuredClone(staffClosed.closed) as StaffBuildRequest

  it('the zone is pinned for these tests', () => {
    expect(Intl.DateTimeFormat().resolvedOptions().timeZone).toBe('Africa/Lagos')
  })

  it("the capture's open row (all three null) shows no times, and no \"not recorded\"", async () => {
    await staffAt('/staff/build-requests', true, listing([capturedOpen()]))
    const row = await rowOf('Amazon ECS on AWS Fargate')
    expect(within(row).getByText(BUILD_STATUS.open)).toBeTruthy()
    expect(timeTerms(row)).toEqual([])
    expect(row.textContent).not.toMatch(/not yet|not recorded/i)
  })

  it('a contacted row says when it was contacted, after its status; nothing about closing', async () => {
    await staffAt('/staff/build-requests')
    const row = await rowOf('Lagos Grocers')
    const f = facts(row)
    expect(timeOf(f.get(STAFF.contactedOn))).toEqual(['2026-12-15T11:00:00.000Z', '15 Dec 2026, 12:00 GMT+1'])
    expect(timeTerms(row)).toEqual([STAFF.contactedOn])
    // The status is the cell's first thing, then the list of times.
    const cell = f.get(STAFF.contactedOn)!.closest('td')!
    expect(cell.firstChild!.textContent).toBe(BUILD_STATUS.contacted)
    expect(cell.lastElementChild!.tagName).toBe('DL')
  })

  it('when it was asked for reads in the same zone and to the minute, so a 15-minute gap never reads as a day', async () => {
    // Asked 23:50 UTC on 15 Dec, contacted 15 minutes later: both 16 Dec in Lagos.
    const row = { ...capturedOpen(), status: 'contacted' as const, requestedAt: '2026-12-15T23:50:00Z', contactedAt: '2026-12-16T00:05:00Z' }
    await staffAt('/staff/build-requests', true, listing([row]))
    const cells = within(await rowOf('Amazon ECS on AWS Fargate')).getAllByRole('cell')
    const asked = cells.find((c) => c.querySelector('time') && !c.querySelector('dl'))!
    expect(timeOf(asked)).toEqual(['2026-12-15T23:50:00.000Z', '16 Dec 2026, 00:50 GMT+1'])
    expect(timeOf(facts(asked.parentElement!).get(STAFF.contactedOn))).toEqual(['2026-12-16T00:05:00.000Z', '16 Dec 2026, 01:05 GMT+1'])
  })

  it("the capture's closed request, from the email: asked, contacted and closed times, and grace@example.com closed it", async () => {
    const closed = capturedClosed()
    await staffAt(`/staff/build-requests/${closed.id}`, true, byId(closed))
    const f = facts(await fromEmail())
    expect(timeOf(f.get(STAFF.colAsked))).toEqual(['2026-12-16T09:00:00.000Z', '16 Dec 2026, 10:00 GMT+1'])
    expect(timeOf(f.get(STAFF.contactedOn))).toEqual(['2026-12-16T09:00:00.000Z', '16 Dec 2026, 10:00 GMT+1'])
    expect(timeOf(f.get(STAFF.closedOn))).toEqual(['2026-12-16T09:00:00.000Z', '16 Dec 2026, 10:00 GMT+1'])
    expect(f.get(STAFF.closedBy)?.textContent).toBe('grace@example.com')
    // Read after the status, in this order.
    expect([...f.keys()].slice(-4)).toEqual([STAFF.colStatus, STAFF.contactedOn, STAFF.closedOn, STAFF.closedBy])
  })

  it('each time in its own place, and the one who closed it (not the one who asked)', async () => {
    await staffAt('/staff/build-requests/br-0003')
    const f = facts(await fromEmail())
    expect(timeOf(f.get(STAFF.contactedOn))).toEqual(['2026-12-03T10:00:00.000Z', '3 Dec 2026, 11:00 GMT+1'])
    expect(timeOf(f.get(STAFF.closedOn))).toEqual(['2026-12-05T16:20:00.000Z', '5 Dec 2026, 17:20 GMT+1'])
    // br-0003 was asked for by tolu@kolapay.example and closed by reviewer@example.com.
    expect(f.get(STAFF.closedBy)?.textContent).toBe('reviewer@example.com')
  })

  it("the API's real time shape (microseconds, 6 digits): a valid datetime, cut to milliseconds", async () => {
    // As the API sends it before the capture's `stable` fixes it (test_deploy_build_requests.py
    // asserts this shape): HTML's datetime takes at most 3 fraction digits (WHATWG §2.3.5).
    const closed = { ...capturedClosed(), contactedAt: '2026-12-16T09:00:33.481207Z', closedAt: '2026-12-16T09:05:01.000042Z' }
    await staffAt(`/staff/build-requests/${closed.id}`, true, byId(closed))
    const f = facts(await fromEmail())
    expect(timeOf(f.get(STAFF.contactedOn))).toEqual(['2026-12-16T09:00:33.481Z', '16 Dec 2026, 10:00 GMT+1'])
    expect(timeOf(f.get(STAFF.closedOn))).toEqual(['2026-12-16T09:05:01.000Z', '16 Dec 2026, 10:05 GMT+1'])
  })

  // Null is told apart by the status (0096 docstring; review_routes SET_BUILD_*): a contacted
  // request with no contact time was contacted before 0096, and a closed one with no close time
  // was closed before it (so who closed it is unknown too). The workspace's audit log has both
  // (each status change, its time and the staff member, since 0041). A closed request with a close
  // time and no contact time may have been closed straight from open, or contacted before 0096,
  // so nothing is said about contact.
  it('contacted before 0096: "Contacted on" says it was not recorded, and where to look', async () => {
    await staffAt('/staff/build-requests', true, listing([{ ...capturedOpen(), status: 'contacted' }]))
    const f = facts(await rowOf('Amazon ECS on AWS Fargate'))
    expect([...f.keys()]).toEqual([STAFF.contactedOn])
    // Term and value read as one line: "Contacted on: Not recorded (see the workspace's audit log)".
    expect(f.get(STAFF.contactedOn)!.textContent).toBe("Not recorded (see the workspace's audit log)")
    expect(STAFF.notRecorded).toBe("Not recorded (see the workspace's audit log)")
  })

  it.each([
    ['closed straight from open, or contacted before 0096: nothing about contact', { contactedAt: null }, [STAFF.closedOn, STAFF.closedBy], null],
    ['closed before 0096: "Closed on" says it was not recorded', { contactedAt: null, closedAt: null, closedByEmail: null }, [STAFF.closedOn], "Not recorded (see the workspace's audit log)"],
  ] as const)('the email card, %s', async (_name, nulls, terms, closedOn) => {
    const closed = { ...capturedClosed(), ...nulls }
    await staffAt(`/staff/build-requests/${closed.id}`, true, byId(closed))
    const card = await fromEmail()
    expect(timeTerms(card)).toEqual(terms)
    if (closedOn !== null) expect(facts(card).get(STAFF.closedOn)!.textContent).toBe(closedOn)
    expect(within(card).getByText(BUILD_STATUS.closed)).toBeTruthy()
    expect(card.textContent).not.toMatch(/not yet|null|invalid date/i)
  })

  it('the status control offers only the changes the API allows (BUILD_MOVES): a contacted request can only be closed', async () => {
    await staffAt('/staff/build-requests')
    const select = within(await rowOf('Lagos Grocers')).getByRole('combobox') as HTMLSelectElement
    expect([...select.options].map((o) => o.value)).toEqual(['closed'])
  })

  it('the demo: contacting a request records the time in its row', async () => {
    const { user } = await staffAt('/staff/build-requests')
    const before = Date.now()
    const row = await rowOf('ECS on Fargate')
    expect(facts(row).has(STAFF.contactedOn)).toBe(false)
    await user.selectOptions(within(row).getByRole('combobox'), 'contacted')
    await user.click(within(row).getByRole('button', { name: STAFF.save }))
    await waitFor(() => expect(facts(row).has(STAFF.contactedOn)).toBe(true))
    const [iso] = timeOf(facts(row).get(STAFF.contactedOn))!
    expect(Date.parse(iso!)).toBeGreaterThanOrEqual(before - 1)
  })

  it('the demo: a request closed straight from open is closed by you, with no contact time', async () => {
    const { user } = await staffAt('/staff/build-requests/br-0001')
    const before = Date.now()
    const row = await rowOf('ECS on Fargate')
    await user.selectOptions(within(row).getByRole('combobox'), 'closed')
    await user.click(within(row).getByRole('button', { name: STAFF.save }))
    const f = facts(await fromEmail())
    expect(f.has(STAFF.contactedOn)).toBe(false)
    expect(Date.parse(timeOf(f.get(STAFF.closedOn))![0]!)).toBeGreaterThanOrEqual(before - 1)
    expect(f.get(STAFF.closedBy)?.textContent).toBe('you@example.com')
  })

  it("someone else contacted it first: the API's 409 in an alert, the list read again, and their time kept", async () => {
    const { user, api } = await staffAt('/staff/build-requests')
    const row = await rowOf('ECS on Fargate')
    // Another member of staff, on another screen, marks it contacted first.
    await api.setBuildRequestStatus('br-0001', 'contacted')
    const theirs = (await api.getStaffBuildRequest('br-0001')).contactedAt!
    await user.selectOptions(within(row).getByRole('combobox'), 'contacted')
    await user.click(within(row).getByRole('button', { name: STAFF.save }))
    // The API's own words (the capture's 409 body).
    expect((await within(row).findByRole('alert')).textContent).toBe(staffClosed.alreadyContacted.body.title)
    // Read again: contacted, at their time, and now only closing is offered.
    await waitFor(() => expect(timeOf(facts(row).get(STAFF.contactedOn))?.[0]).toBe(new Date(theirs).toISOString()))
    expect([...(within(row).getByRole('combobox') as HTMLSelectElement).options].map((o) => o.value)).toEqual(['closed'])
  })

  it("closed in the meantime: the row leaves the list, focus goes to the heading and the status line says why, in the API's words first", async () => {
    const { user, api } = await staffAt('/staff/build-requests')
    const row = await rowOf('Lagos Grocers')
    await api.setBuildRequestStatus('br-0002', 'closed')
    // A contacted request can only be closed: the control already says so.
    await user.click(within(row).getByRole('button', { name: STAFF.save }))
    const line = () => screen.getAllByRole('status').find((s) => s.textContent !== STAFF.audit)!
    await waitFor(() =>
      expect(line().textContent).toBe(STAFF.closedMeanwhile(staffClosed.alreadyClosed.body.title, 'Lambda behind the load balancer', 'Lagos Grocers')),
    )
    expect(within(await list()).queryByText('Lagos Grocers')).toBeNull()
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('heading', { level: 1, name: STAFF.buildsTitle })))
  })
})

// #215's carried nit: an empty status line must stay in the accessibility tree, or some screen
// readers miss the first thing it says (a live region has to exist before its text changes).
// `empty:hidden` was display:none while empty; `empty:sr-only` only hides it from sight. jsdom
// has no Tailwind, so this reads the class; the demo E2E checks it in a browser.
it('the status line is visually hidden while empty, never removed', async () => {
  await staffAt('/staff/build-requests')
  await list()
  const line = screen.getAllByRole('status').find((s) => s.textContent !== STAFF.audit)!
  expect(line.textContent).toBe('')
  expect(line.className.split(' ')).toContain('empty:sr-only')
  expect(line.className).not.toMatch(/\bempty:hidden\b/)
})
