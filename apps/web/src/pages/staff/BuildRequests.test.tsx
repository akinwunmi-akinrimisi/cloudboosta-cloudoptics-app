import { cleanup, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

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
