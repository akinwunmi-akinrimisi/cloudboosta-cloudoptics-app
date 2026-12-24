import { cleanup, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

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
    await staffAt('/staff/build-requests/br-0002')
    const rows = within(await list()).getAllByRole('row').slice(1)
    const marked = rows.filter((r) => r.getAttribute('aria-current') === 'true')
    expect(marked).toHaveLength(1)
    expect(marked[0]!.textContent).toContain('Lagos Grocers')
    expect(within(marked[0]!).getByText(STAFF.fromEmail)).toBeTruthy()
  })
})
