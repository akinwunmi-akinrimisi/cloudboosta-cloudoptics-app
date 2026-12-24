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
    expect(rows).toHaveLength(3)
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
    await user.selectOptions(select, 'closed')
    await user.click(within(open).getByRole('button', { name: STAFF.save }))
    expect(set).toHaveBeenCalledWith('br-0001', 'closed')
    await waitFor(() => expect(within(open).getAllByText(BUILD_STATUS.closed, { exact: false }).length).toBeGreaterThan(0))
    // A closed request has no control left: focus goes to the result line (WCAG 2.4.3).
    await waitFor(() => expect(document.activeElement?.textContent).toBe(STAFF.statusSaved(BUILD_STATUS.closed)))
    expect(within(open).queryByRole('button', { name: STAFF.save })).toBeNull()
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
