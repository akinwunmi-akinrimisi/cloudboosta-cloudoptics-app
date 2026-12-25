import { cleanup, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import staffBuilds from '../../api/__fixtures__/deploy.buildrequests.staff.json'
import staffClosed from '../../api/__fixtures__/deploy.buildrequest.staff.closed.json'
import type { StaffBuildRequest } from '../../api/deploy'
import { ApiError } from '../../api/types'
import { dayAndTime } from '../../lib/time'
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
// br-0003 (contacted 3 Dec, closed 5 Dec).
describe('Staff: when a build request was contacted and closed, and who closed it', () => {
  const rowOf = async (text: string) => within(await list()).getAllByRole('row').find((r) => r.textContent!.includes(text))!
  const fromEmail = () => screen.findByRole('region', { name: STAFF.fromEmail })
  /** The term → definition pairs of the lists inside `el`, as a screen reader reads them. */
  const facts = (el: HTMLElement) => new Map(within(el).queryAllByRole('term').map((dt) => [dt.textContent!.trim(), dt.nextElementSibling as HTMLElement]))
  /** The definition's machine time and what the reader sees. */
  const timeIn = (dd: HTMLElement | undefined) => {
    const t = dd?.querySelector('time')
    return t ? [t.getAttribute('datetime'), t.textContent] : null
  }
  const shown = (iso: string) => [iso, dayAndTime(iso)]
  const TIME_TERMS = [STAFF.contactedOn, STAFF.closedOn, STAFF.closedBy]

  it("the capture's open row (all three null) shows no times, and no \"not yet\"", async () => {
    await staffAt('/staff/build-requests', true, (api) => {
      vi.spyOn(api, 'listStaffBuildRequests').mockResolvedValue(structuredClone(staffBuilds) as StaffBuildRequest[])
    })
    const row = await rowOf('Amazon ECS on AWS Fargate')
    expect(within(row).getByText(BUILD_STATUS.open)).toBeTruthy()
    expect([...facts(row).keys()].filter((t) => TIME_TERMS.includes(t))).toEqual([])
    expect(row.querySelector('time')).toBeNull()
    expect(row.textContent).not.toMatch(/not yet/i)
  })

  it('a contacted row says when it was contacted, as a time element; nothing about closing', async () => {
    await staffAt('/staff/build-requests')
    const row = await rowOf('Lagos Grocers')
    const f = facts(row)
    expect(timeIn(f.get(STAFF.contactedOn))).toEqual(shown('2026-12-15T11:00:00Z'))
    expect(f.has(STAFF.closedOn)).toBe(false)
    expect(f.has(STAFF.closedBy)).toBe(false)
    // Read after the status it qualifies.
    const cell = f.get(STAFF.contactedOn)!.closest('td')!
    expect(cell.textContent!.startsWith(BUILD_STATUS.contacted)).toBe(true)
  })

  it("the capture's closed request, from the email: when it was contacted and closed, and grace@example.com closed it", async () => {
    const closed = staffClosed.closed as StaffBuildRequest
    await staffAt(`/staff/build-requests/${closed.id}`, true, (api) => {
      vi.spyOn(api, 'getStaffBuildRequest').mockResolvedValue(structuredClone(closed))
    })
    const f = facts(await fromEmail())
    expect(timeIn(f.get(STAFF.contactedOn))).toEqual(shown(closed.contactedAt!))
    expect(timeIn(f.get(STAFF.closedOn))).toEqual(shown(closed.closedAt!))
    expect(f.get(STAFF.closedBy)?.textContent).toBe('grace@example.com')
    // Read after the status, in this order.
    expect([...f.keys()].slice(-4)).toEqual([STAFF.colStatus, STAFF.contactedOn, STAFF.closedOn, STAFF.closedBy])
  })

  it('each time in its own place, and the one who closed it (not the one who asked)', async () => {
    await staffAt('/staff/build-requests/br-0003')
    const f = facts(await fromEmail())
    expect(timeIn(f.get(STAFF.contactedOn))).toEqual(shown('2026-12-03T10:00:00Z'))
    expect(timeIn(f.get(STAFF.closedOn))).toEqual(shown('2026-12-05T16:20:00Z'))
    // br-0003 was asked for by tolu@kolapay.example and closed by reviewer@example.com.
    expect(f.get(STAFF.closedBy)?.textContent).toBe('reviewer@example.com')
  })

  it.each([
    ['a close with no email: no "Closed by"', { closedByEmail: null }, [STAFF.contactedOn, STAFF.closedOn]],
    ['closed straight from open: no contact time', { contactedAt: null }, [STAFF.closedOn, STAFF.closedBy]],
    ['closed before 0096 (nothing recorded): the status only', { contactedAt: null, closedAt: null, closedByEmail: null }, []],
  ] as const)('%s', async (_name, nulls, terms) => {
    const closed = { ...(staffClosed.closed as StaffBuildRequest), ...nulls }
    await staffAt(`/staff/build-requests/${closed.id}`, true, (api) => {
      vi.spyOn(api, 'getStaffBuildRequest').mockResolvedValue(closed)
    })
    const card = await fromEmail()
    expect([...facts(card).keys()].filter((t) => TIME_TERMS.includes(t))).toEqual(terms)
    expect(within(card).getByText(BUILD_STATUS.closed)).toBeTruthy()
    expect(card.textContent).not.toMatch(/not yet|null|invalid date/i)
  })

  it('the demo: contacting a request records the time in its row', async () => {
    const { user } = await staffAt('/staff/build-requests')
    const before = Date.now()
    const row = await rowOf('ECS on Fargate')
    expect(facts(row).has(STAFF.contactedOn)).toBe(false)
    await user.selectOptions(within(row).getByRole('combobox'), 'contacted')
    await user.click(within(row).getByRole('button', { name: STAFF.save }))
    await waitFor(() => expect(facts(row).has(STAFF.contactedOn)).toBe(true))
    const [iso, text] = timeIn(facts(row).get(STAFF.contactedOn))!
    expect(Date.parse(iso!)).toBeGreaterThanOrEqual(before)
    expect(text).toBe(dayAndTime(iso!))
  })

  it('the demo: a request closed straight from open is closed by you, with no contact time', async () => {
    const { user } = await staffAt('/staff/build-requests/br-0001')
    const before = Date.now()
    const row = await rowOf('ECS on Fargate')
    await user.selectOptions(within(row).getByRole('combobox'), 'closed')
    await user.click(within(row).getByRole('button', { name: STAFF.save }))
    const f = facts(await fromEmail())
    expect(f.has(STAFF.contactedOn)).toBe(false)
    expect(Date.parse(timeIn(f.get(STAFF.closedOn))![0]!)).toBeGreaterThanOrEqual(before)
    expect(f.get(STAFF.closedBy)?.textContent).toBe('you@example.com')
  })

  it('the demo, as the API: saving "Contacted" again does not move the time it was contacted', async () => {
    const { user } = await staffAt('/staff/build-requests')
    const row = await rowOf('Lagos Grocers')
    await user.selectOptions(within(row).getByRole('combobox'), 'contacted')
    await user.click(within(row).getByRole('button', { name: STAFF.save }))
    await waitFor(() => expect(document.activeElement?.textContent).toBe(STAFF.statusSaved(BUILD_STATUS.contacted)))
    await waitFor(() => expect(timeIn(facts(row).get(STAFF.contactedOn))).toEqual(shown('2026-12-15T11:00:00Z')))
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
