import { cleanup, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { DEMO_QUESTIONS } from '../../api/demoPartners'
import { PARTNERS, duration, percent, verdict } from './partnerWords'
import { STAFF } from './words'
import { staffAt } from './testing'

// PRD v2 stage 3c (ADR-034): the staff design-partner pages over the demo's sample partners.

beforeEach(() => localStorage.clear())
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

const KOLA = '0193f0a2-6c1e-7b42-9a1d-2f5c8e4b7a01'
const IKEJA = '0193f0a2-6c1e-7b42-9a1d-2f5c8e4b7a03'

describe('Staff: design partners', () => {
  it('3c-gate: shows the share of partners connected within 15 minutes, and who is left out', async () => {
    await staffAt('/staff/partners')
    await screen.findByRole('heading', { level: 1, name: PARTNERS.title })
    const gate = await screen.findByRole('region', { name: PARTNERS.gateTitle })
    expect(within(gate).getByText(PARTNERS.gateShare('0.3333', 1, 3))).toBeTruthy()
    expect(within(gate).getByText('33.33%: 1 of 3 partners')).toBeTruthy()
    expect(within(gate).getByText('Target 60%: not met')).toBeTruthy()
    expect(gate.textContent).toContain(PARTNERS.couldntCheck)
    expect(gate.textContent).toContain(PARTNERS.active)
    const rows = within(screen.getByRole('table', { name: PARTNERS.title })).getAllByRole('row').slice(1)
    expect(rows.map((r) => within(r).getAllByRole('cell')[0]!.textContent)).toEqual([
      'Within 15 minutes (9 min)',
      'Later (40 min)',
      'Not connected',
      "Couldn't check: no record of when the workspace was made",
    ])
    expect(screen.getByText(STAFF.audit)).toBeTruthy()
  })

  it('adds a workspace by its ID, and says so when there is no such workspace', async () => {
    const { user } = await staffAt('/staff/partners')
    await screen.findByRole('table', { name: PARTNERS.title })
    await user.type(screen.getByLabelText(PARTNERS.workspaceId), 'no-such-workspace')
    await user.click(screen.getByRole('button', { name: PARTNERS.add }))
    expect(await screen.findByText('Workspace not found')).toBeTruthy()
  })

  it('3c-2: staff record, edit and clear an answer, with who and when', async () => {
    const { user } = await staffAt(`/staff/partners/${IKEJA}`)
    await screen.findByRole('heading', { level: 1, name: 'Ikeja Freight' })
    const box = await screen.findByLabelText(`3. ${DEMO_QUESTIONS[3]}`)
    expect(screen.getAllByRole('textbox').filter((t) => t.tagName === 'TEXTAREA')).toHaveLength(6)
    await user.type(box, 'Once, in October.')
    const form = box.parentElement!
    await user.click(within(form).getByRole('button', { name: PARTNERS.save }))
    expect(await within(form).findByText(/^Recorded by you@example\.com, /)).toBeTruthy()
    await user.clear(box)
    await user.type(box, 'Twice.')
    await user.click(within(form).getByRole('button', { name: PARTNERS.save }))
    await waitFor(() => expect(within(form).getByText(PARTNERS.saved)).toBeTruthy())
    await user.click(within(form).getByRole('button', { name: PARTNERS.clear }))
    await waitFor(() => expect(within(form).queryByText(/^Recorded by/)).toBeNull())
    expect((box as HTMLTextAreaElement).value).toBe('')
  })

  it("3c-3: one partner's activation and actions name their rows", async () => {
    await staffAt(`/staff/partners/${KOLA}`)
    await screen.findByRole('heading', { level: 1, name: 'Kola Pay' })
    expect(await screen.findByText('1 Dec 2026, 09:00 UTC · funnel row 101')).toBeTruthy()
    expect(screen.getByText(/^Start: 1 Dec 2026, 09:00 UTC, funnel row 101$/)).toBeTruthy()
    expect(screen.getByText('audit rows 2201, 2207')).toBeTruthy()
    expect(screen.getByText(/End: .*access check 0193f0a2-7000-7c11-8d2e-000000000001/)).toBeTruthy()
    expect(screen.getByText(/Last recorded action: .*audit row 2210\. Not a visit/)).toBeTruthy()
  })

  it('removing a partner asks first, deletes its answers and goes back to the list', async () => {
    const { user, router } = await staffAt(`/staff/partners/${KOLA}`)
    await screen.findByRole('heading', { level: 1, name: 'Kola Pay' })
    await user.click(await screen.findByRole('button', { name: PARTNERS.remove }))
    expect(screen.getByText(PARTNERS.removeNote)).toBeTruthy()
    await user.click(screen.getByRole('button', { name: PARTNERS.removeConfirm }))
    await waitFor(() => expect(router.state.location.pathname).toBe('/staff/partners'))
    const table = await screen.findByRole('table', { name: PARTNERS.title })
    expect(within(table).queryByText('Kola Pay')).toBeNull()
  })
})

describe('partner words', () => {
  it('reads shares and times exactly', () => {
    expect(percent('0.5000')).toBe('50%')
    expect(percent('0.6667')).toBe('66.67%')
    expect(percent('1.0000')).toBe('100%')
    expect(percent('0.60')).toBe('60%')
    expect(duration(900)).toBe('15 min')
    expect(duration(905)).toBe('15 min 5 s')
    expect(duration(59)).toBe('59 s')
    const none = { reason: null, seconds: null, startedAt: null, startEventId: null, connectedAt: null, endRunId: null }
    // Couldn't check never reads as a time, fast or slow.
    expect(verdict({ ...none, status: 'couldnt_check', reason: 'end_before_start' })).toBe("Couldn't check: the records are out of order")
    expect(verdict({ ...none, status: 'too_soon' })).toBe('Too soon to tell')
  })
})
