import { focusManager, onlineManager } from '@tanstack/react-query'
import { act, cleanup, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { DEMO_QUESTIONS } from '../../api/demoPartners'
import type { DemoApi } from '../../api/demo'
import type { PartnerDetail } from '../../api/partners'
import { PARTNERS, duration, percent, source, verdict } from './partnerWords'
import { STAFF } from './words'
import { APP_STALE_TIME, staffAt } from './testing'

// PRD v2 stage 3c (ADR-034): the staff design-partner pages over the demo's sample partners.

beforeEach(() => localStorage.clear())
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  focusManager.setFocused(undefined)
  onlineManager.setOnline(true)
})

/** The window loses focus and gets it back, then the connection drops and comes back. */
async function focusAndReconnect() {
  await act(async () => {
    focusManager.setFocused(false)
    focusManager.setFocused(true)
    onlineManager.setOnline(false)
    onlineManager.setOnline(true)
    await new Promise((r) => setTimeout(r, 50))
  })
}

const KOLA = '0193f0a2-6c1e-7b42-9a1d-2f5c8e4b7a01'
const IKEJA = '0193f0a2-6c1e-7b42-9a1d-2f5c8e4b7a03'

describe('Staff: design partners', () => {
  it("3c-gate: shows the share of partners connected within 15 minutes, with the ones we couldn't check in the headline", async () => {
    await staffAt('/staff/partners')
    await screen.findByRole('heading', { level: 1, name: PARTNERS.title })
    const gate = await screen.findByRole('region', { name: PARTNERS.gateTitle })
    expect(within(gate).getByText(PARTNERS.gateShare('0.2500', 1, 4, 1, 0))).toBeTruthy()
    expect(
      within(gate).getByText("25%: 1 of 4 partners we could check connected AWS within 15 minutes; not known yet: 1 couldn't be checked, 0 too soon to tell"),
    ).toBeTruthy()
    expect(within(gate).getByText('Target 60%: not met')).toBeTruthy()
    // The gate's other number stands beside the share, never folded into its verdict.
    expect(within(gate).getByText(PARTNERS.gatePartners(5, 8))).toBeTruthy()
    expect(gate.textContent).toContain(PARTNERS.couldntCheck)
    expect(gate.textContent).toContain(PARTNERS.otherCloud)
    expect(gate.textContent).toContain(PARTNERS.active)
    // The scrolling region and the table it holds have names of their own.
    const region = screen.getByRole('region', { name: PARTNERS.tableRegion })
    const rows = within(within(region).getByRole('table', { name: PARTNERS.title })).getAllByRole('row').slice(1)
    expect(rows.map((r) => within(r).getAllByRole('cell')[0]!.textContent)).toEqual([
      'Within 15 minutes (9 min)',
      'Later (40 min)',
      'Not connected',
      "Couldn't check: nobody outside Cloudoptics staff has signed up to it yet",
      'Connected another cloud, not AWS',
    ])
    expect(screen.getByText(STAFF.audit)).toBeTruthy()
  })

  it('3c-gate: says it cannot tell when the partners not known yet could decide it, too soon to tell included', () => {
    expect(PARTNERS.gateVerdict('0.60', 'cant_tell')).toBe(
      "Target 60%: can't tell yet: the partners we couldn't check, or that are too soon to tell, could decide it",
    )
    expect(PARTNERS.gateShare('0.6000', 3, 5, 0, 5)).toBe(
      "60%: 3 of 5 partners we could check connected AWS within 15 minutes; not known yet: 0 couldn't be checked, 5 too soon to tell",
    )
    expect(PARTNERS.gateNone(3, 1)).toBe("No partner can be counted yet: 3 couldn't be checked, 1 too soon to tell.")
    expect(PARTNERS.tooSoon).toBe('Too soon to tell (not in the share; could decide the verdict)')
  })

  it('3c-gate: the headline counts the partners too soon to tell among the ones not known yet', async () => {
    await staffAt('/staff/partners', true, (a) => {
      const list = a.listPartners.bind(a)
      vi.spyOn(a, 'listPartners').mockImplementation(async () => {
        const l = await list()
        return { ...l, gate: { ...l.gate, tooSoon: 2, verdict: 'cant_tell' } }
      })
    })
    const gate = await screen.findByRole('region', { name: PARTNERS.gateTitle })
    expect(within(gate).getByText(PARTNERS.gateShare('0.2500', 1, 4, 1, 2))).toBeTruthy()
    expect(within(gate).getByText(PARTNERS.gateVerdict('0.60', 'cant_tell'))).toBeTruthy()
  })

  it('adds a workspace by its ID, and says so when there is no such workspace', async () => {
    const { user } = await staffAt('/staff/partners', true, (api) => void api.removePartner(KOLA))
    await screen.findByRole('table', { name: PARTNERS.title })
    // The live region is in the page while empty (hidden from sight, not from screen readers).
    const form = screen.getByRole('button', { name: PARTNERS.add }).closest('form')!
    const news = within(form).getByRole('status')
    expect(news.textContent).toBe('')
    await user.type(screen.getByLabelText(PARTNERS.workspaceId), 'no-such-workspace')
    await user.click(screen.getByRole('button', { name: PARTNERS.add }))
    expect(await screen.findByText('Workspace not found')).toBeTruthy()
    await user.clear(screen.getByLabelText(PARTNERS.workspaceId))
    await user.type(screen.getByLabelText(PARTNERS.workspaceId), KOLA)
    await user.click(screen.getByRole('button', { name: PARTNERS.add }))
    await waitFor(() => expect(news.textContent).toBe(PARTNERS.added('Kola Pay')))
    expect(within(form).getByRole('status')).toBe(news)
  })

  it('3c-2: staff record, edit and clear an answer, with who and when', async () => {
    let reads = 0
    const { user } = await staffAt(`/staff/partners/${IKEJA}`, true, (api) => {
      const get = api.getPartner.bind(api)
      vi.spyOn(api, 'getPartner').mockImplementation((id) => {
        reads += 1
        return get(id)
      })
    })
    await screen.findByRole('heading', { level: 1, name: 'Ikeja Freight' })
    const box = (await screen.findByLabelText(`3. ${DEMO_QUESTIONS[3]}`)) as HTMLTextAreaElement
    expect(screen.getAllByRole('textbox').filter((t) => t.tagName === 'TEXTAREA')).toHaveLength(6)
    await user.type(box, 'Once, in October.')
    const form = box.parentElement!
    // "Saved." is announced from a live region that is in the page, empty, before the first save.
    const news = within(form).getByRole('status')
    expect(news.textContent).toBe('')
    await user.click(within(form).getByRole('button', { name: PARTNERS.save }))
    expect(await within(form).findByText(/^Recorded by you@example\.com, /)).toBeTruthy()
    await waitFor(() => expect(news.textContent).toBe(PARTNERS.saved))
    expect(within(form).getByRole('status')).toBe(news)
    await user.clear(box)
    await user.type(box, '  Twice.  ')
    await user.click(within(form).getByRole('button', { name: PARTNERS.save }))
    await waitFor(() => expect(within(form).getByText(PARTNERS.saved)).toBeTruthy())
    // The box shows what was stored (trimmed by the server).
    expect(box.value).toBe('Twice.')
    // Clearing asks first. Focus goes to the question (its safe answer, Cancel), and back to
    // Clear on Cancel (WCAG 2.4.3).
    await user.click(within(form).getByRole('button', { name: PARTNERS.clear }))
    const ask = within(form).getByRole('group', { name: PARTNERS.clearNote })
    expect(document.activeElement).toBe(within(ask).getByRole('button', { name: PARTNERS.cancel }))
    await user.keyboard('{Enter}')
    expect(within(form).queryByRole('group')).toBeNull()
    expect(document.activeElement).toBe(within(form).getByRole('button', { name: PARTNERS.clear }))
    expect(box.value).toBe('Twice.')
    await user.keyboard('{Enter}')
    await user.click(within(form).getByRole('button', { name: PARTNERS.clearConfirm }))
    await waitFor(() => expect(within(form).queryByText(/^Recorded by/)).toBeNull())
    expect(box.value).toBe('')
    // Cleared: the confirmation and the Clear button are gone; focus is on the answer's box.
    expect(document.activeElement).toBe(box)
    // One read for the opening: saves and clears update the page from their own replies, so the
    // workspace's audit log gets one "viewed" row, not one per save.
    expect(reads).toBe(1)
  })

  it('3c-2: a long answer is counted, never cut off, and cannot be saved until it fits', async () => {
    const { user } = await staffAt(`/staff/partners/${IKEJA}`)
    const box = (await screen.findByLabelText(`4. ${DEMO_QUESTIONS[4]}`)) as HTMLTextAreaElement
    const form = box.parentElement!
    expect(within(form).getByText(PARTNERS.chars(0, 2000))).toBeTruthy()
    await user.click(box)
    await user.paste('x'.repeat(2001))
    expect(box.value).toHaveLength(2001)
    expect(within(form).getByText('2,001 of 2,000 characters: 1 too many')).toBeTruthy()
    expect(box.getAttribute('aria-invalid')).toBe('true')
    expect(box.getAttribute('aria-describedby')).toBeTruthy()
    expect((within(form).getByRole('button', { name: PARTNERS.save }) as HTMLButtonElement).disabled).toBe(true)
    await user.type(box, '{Backspace}')
    expect(within(form).getByText(PARTNERS.chars(2000, 2000))).toBeTruthy()
    expect((within(form).getByRole('button', { name: PARTNERS.save }) as HTMLButtonElement).disabled).toBe(false)
  })

  it('3c-2: characters outside the basic plane (emoji) count once each, as the API counts them', async () => {
    const { user } = await staffAt(`/staff/partners/${IKEJA}`)
    const box = (await screen.findByLabelText(`5. ${DEMO_QUESTIONS[5]}`)) as HTMLTextAreaElement
    const form = box.parentElement!
    await user.click(box)
    // 2,000 characters, 4,000 UTF-16 code units: it fits.
    await user.paste('\u{1F600}'.repeat(1999) + '\u{10348}')
    expect(box.value).toHaveLength(4000)
    expect(within(form).getByText(PARTNERS.chars(2000, 2000))).toBeTruthy()
    expect(box.getAttribute('aria-invalid')).toBeNull()
    expect((within(form).getByRole('button', { name: PARTNERS.save }) as HTMLButtonElement).disabled).toBe(false)
  })

  it("3c-2: the box follows another staff member's edit unless there is unsaved writing", async () => {
    const { user, queryClient } = await staffAt(`/staff/partners/${KOLA}`)
    const two = (await screen.findByLabelText(`2. ${DEMO_QUESTIONS[2]}`)) as HTMLTextAreaElement
    const six = screen.getByLabelText(`6. ${DEMO_QUESTIONS[6]}`) as HTMLTextAreaElement
    await user.type(six, ' Or card.')
    const edit = (q: number, answer: string) =>
      act(() =>
        queryClient.setQueryData<PartnerDetail>(['staff-partners', KOLA], (d) =>
          d ? { ...d, answers: d.answers.map((a) => (a.question === q ? { ...a, answer, recordedByEmail: null } : a)) } : d,
        ),
      )
    edit(2, 'Credits end in April.')
    edit(6, 'Quarterly.')
    await waitFor(() => expect(two.value).toBe('Credits end in April.'))
    expect(six.value).toBe('Monthly by bank transfer. Or card.')
    // An answer whose recorder's account is gone reads "former staff".
    expect(within(two.parentElement!).getByText(/^Recorded by former staff, /)).toBeTruthy()
  })

  it("3c-2: each opening reads the partner once: again on the next opening, with another staff member's edit", async () => {
    let reads = 0
    // As the app runs (its 30-second staleTime): a copy kept after closing would be shown again
    // on a reopen within it, unread, with no partner.viewed row and without the other edit.
    const { api, router } = await staffAt(
      `/staff/partners/${KOLA}`,
      true,
      (a) => {
        const get = a.getPartner.bind(a)
        vi.spyOn(a, 'getPartner').mockImplementation((id) => {
          reads += 1
          return get(id)
        })
      },
      APP_STALE_TIME,
    )
    await screen.findByRole('heading', { level: 1, name: 'Kola Pay' })
    expect(reads).toBe(1)
    await act(() => router.navigate({ to: '/staff/partners' }))
    await screen.findByRole('table', { name: PARTNERS.title })
    // Another staff member edits answer 2 meanwhile.
    await api.saveAnswer(KOLA, 2, 'Edited by someone else.')
    await act(() => router.navigate({ to: '/staff/partners/$workspaceId', params: { workspaceId: KOLA } }))
    await screen.findByRole('heading', { level: 1, name: 'Kola Pay' })
    await waitFor(() => expect(reads).toBe(2))
    const two = (await screen.findByLabelText(`2. ${DEMO_QUESTIONS[2]}`)) as HTMLTextAreaElement
    await waitFor(() => expect(two.value).toBe('Edited by someone else.'))
  })

  it("3c-2: a partner's page is not read again while open, on focus or reconnect, even once its copy is stale", async () => {
    let reads = 0
    await staffAt(`/staff/partners/${KOLA}`, true, (a) => {
      const get = a.getPartner.bind(a)
      vi.spyOn(a, 'getPartner').mockImplementation((id) => {
        reads += 1
        return get(id)
      })
    })
    await screen.findByRole('heading', { level: 1, name: 'Kola Pay' })
    expect(reads).toBe(1)
    // Each read is a partner.viewed audit row.
    await focusAndReconnect()
    expect(reads).toBe(1)
  })

  it('3c-gate: the list is read once per opening, every opening, and not again on focus or reconnect', async () => {
    let lists = 0
    const spy = (a: DemoApi) => {
      const list = a.listPartners.bind(a)
      vi.spyOn(a, 'listPartners').mockImplementation(() => {
        lists += 1
        return list()
      })
    }
    // As the app runs (its 30-second staleTime): each opening reads, a quick return included.
    const { router } = await staffAt('/staff/partners', true, spy, APP_STALE_TIME)
    await screen.findByRole('table', { name: PARTNERS.title })
    expect(lists).toBe(1)
    await act(() => router.navigate({ to: '/staff/partners/$workspaceId', params: { workspaceId: KOLA } }))
    await screen.findByRole('heading', { level: 1, name: 'Kola Pay' })
    await act(() => router.navigate({ to: '/staff/partners' }))
    await screen.findByRole('table', { name: PARTNERS.title })
    await waitFor(() => expect(lists).toBe(2))
    cleanup()
    // Each list read writes partner.listed for every partner: never again while open.
    lists = 0
    await staffAt('/staff/partners', true, spy)
    await screen.findByRole('table', { name: PARTNERS.title })
    expect(lists).toBe(1)
    await focusAndReconnect()
    expect(lists).toBe(1)
  })

  it("3c-3: one partner's activation and actions name their rows", async () => {
    await staffAt(`/staff/partners/${KOLA}`)
    await screen.findByRole('heading', { level: 1, name: 'Kola Pay' })
    expect(await screen.findByText('1 Dec 2026, 09:00 UTC · funnel row 101')).toBeTruthy()
    expect(screen.getByText(/^Start: 1 Dec 2026, 09:00 UTC, sign-up of user 0193f0a2-6c1e-7b42-9a1d-2f5c8e4b7b01$/)).toBeTruthy()
    expect(screen.getByText('audit rows 2201, 2207')).toBeTruthy()
    expect(screen.getByText(/End: .*access check 0193f0a2-7000-7c11-8d2e-000000000001/)).toBeTruthy()
    expect(screen.getByText(/Last recorded action: .*audit row 2210\. Not a visit/)).toBeTruthy()
  })

  it('removing a partner asks first, deletes its answers and goes back to the list', async () => {
    const { user, router } = await staffAt(`/staff/partners/${KOLA}`)
    await screen.findByRole('heading', { level: 1, name: 'Kola Pay' })
    await user.click(await screen.findByRole('button', { name: PARTNERS.remove }))
    // Focus goes to the question (Cancel) and back to Remove on Cancel (WCAG 2.4.3).
    const ask = screen.getByRole('group', { name: PARTNERS.removeNote })
    expect(document.activeElement).toBe(within(ask).getByRole('button', { name: PARTNERS.cancel }))
    await user.keyboard('{Enter}')
    expect(screen.queryByRole('group', { name: PARTNERS.removeNote })).toBeNull()
    expect(document.activeElement).toBe(screen.getByRole('button', { name: PARTNERS.remove }))
    await user.keyboard('{Enter}')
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
    expect(percent('0.1235')).toBe('12.35%')
    expect(percent('1.0000')).toBe('100%')
    expect(percent('0.60')).toBe('60%')
    expect(duration(900)).toBe('15 min')
    expect(duration(905)).toBe('15 min 5 s')
    expect(duration(59)).toBe('59 s')
    const none = { reason: null, seconds: null, startedAt: null, startUserId: null, connectedAt: null, endRunId: null }
    // Couldn't check never reads as a time, fast or slow.
    expect(verdict({ ...none, status: 'couldnt_check', reason: 'end_before_start' })).toBe("Couldn't check: AWS was connected before the customer signed up")
    expect(verdict({ ...none, status: 'couldnt_check', reason: 'connected_earlier' })).toBe(
      "Couldn't check: a cloud connected earlier, and the record of which one is gone",
    )
    expect(verdict({ ...none, status: 'other_cloud' })).toBe('Connected another cloud, not AWS')
    expect(verdict({ ...none, status: 'too_soon' })).toBe('Too soon to tell')
    // The rows behind a figure, written one way.
    expect(source('audit', [2201, 2207])).toBe('audit rows 2201, 2207')
    expect(source('funnel', [101])).toBe('funnel row 101')
    expect(source('audit', [])).toBe('')
  })
})
