import { cleanup, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError, MFA_REQUIRED_MESSAGE } from '../../api/types'
import { DemoApi } from '../../api/demo'
import { REVIEW_STATUS, STAFF } from './words'
import { staffAt } from './testing'

// Plan Task 35: the review queue of re-platform options (S47). Data: the demo's staff sample
// (two pending reviews and an approved one).

beforeEach(() => localStorage.clear())
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

const queue = () => screen.findByRole('table', { name: STAFF.reviewsTitle })

describe('Staff: review queue', () => {
  it('audit banner shown', async () => {
    await staffAt('/staff/reviews')
    await queue()
    expect(screen.getByText(STAFF.audit)).toBeTruthy()
    // On the detail too.
    cleanup()
    localStorage.clear()
    await staffAt('/staff/reviews/rv-orders-m26')
    expect(await screen.findByRole('heading', { level: 1, name: STAFF.reviewTitle('ECS on Fargate', 'Orders') })).toBeTruthy()
    expect(screen.getByText(STAFF.audit)).toBeTruthy()
    // Only the decision goes to the workspace's audit log, not the note (PR #192): nothing says it does.
    await screen.findByRole('textbox', { name: STAFF.note })
    expect(document.body.textContent).not.toMatch(/note[^.]*audit|audit[^.]*note/i)
    for (const w of Object.values(STAFF)) if (typeof w === 'string') expect(w).not.toMatch(/note[^.]*audit|audit[^.]*note/i)
  })

  it('pending first; the detail has the profile, gate, numbers, before you move and the wording', async () => {
    const { user } = await staffAt('/staff/reviews')
    const t = await queue()
    const rows = within(t).getAllByRole('row').slice(1)
    expect(rows).toHaveLength(2)
    expect((screen.getByRole('combobox', { name: STAFF.statusFilter }) as HTMLSelectElement).value).toBe('pending')
    await user.click(within(rows[0]!).getByRole('link', { name: STAFF.openReview('ECS on Fargate', 'Orders') }))
    expect(await screen.findByRole('heading', { level: 1, name: STAFF.reviewTitle('ECS on Fargate', 'Orders') })).toBeTruthy()
    expect(screen.getByRole('heading', { name: STAFF.profileTitle })).toBeTruthy()
    expect(screen.getByText(/within 2\.1% of its bill/)).toBeTruthy()
    expect(screen.getByText(/^likely \$48\.00, between \$25\.00 and \$70\.00 a month$/)).toBeTruthy()
    // The measured profile, as the API sends it.
    expect(within(screen.getByRole('table', { name: STAFF.profileTitle })).getByText('busyShare')).toBeTruthy()
    expect(screen.getByRole('heading', { name: STAFF.beforeTitle })).toBeTruthy()
    // The stored wording by section, and the facts it may cite (a curve fact as its values).
    const wording = screen.getByRole('region', { name: STAFF.narrativeTitle })
    expect(within(wording).getByText('why:P-function-1-ecs_fargate')).toBeTruthy()
    expect(within(wording).getByText(/We recommend moving function 1 to ECS on Fargate/)).toBeTruthy()
    const facts = screen.getByRole('table', { name: STAFF.factsTitle })
    expect(within(facts).getByText('F-cost-function-1').closest('tr')!.textContent).toContain('$120.00')
    expect(within(facts).getByText('F-breakeven-function-1-ecs_fargate').closest('tr')!.textContent).toContain('3.1 times today’s traffic')
    // Each region landmark has its own name (axe landmark-unique).
    const names = screen
      .getAllByRole('region')
      .map((r) => r.getAttribute('aria-label') ?? document.getElementById(r.getAttribute('aria-labelledby') ?? '')?.textContent ?? '')
    expect(names.length).toBeGreaterThan(1)
    expect(new Set(names).size).toBe(names.length)
  })

  it('approve and reject with note', async () => {
    const { user, api } = await staffAt('/staff/reviews/rv-orders-m26')
    const decide = vi.spyOn(api, 'decideDeployReview')
    await user.click(await screen.findByRole('button', { name: STAFF.approve }))
    expect(decide).toHaveBeenCalledWith('rv-orders-m26', { decision: 'approved', note: null })
    expect(await screen.findByText(STAFF.approved)).toBeTruthy()
    expect(screen.queryByRole('button', { name: STAFF.approve })).toBeNull()
    // The buttons are gone: focus goes to the result line, not to the page (WCAG 2.4.3).
    await waitFor(() => expect(document.activeElement?.textContent).toBe(STAFF.approved))
    cleanup()
    localStorage.clear()
    const second = await staffAt('/staff/reviews/rv-storefront-m25')
    const rejected = vi.spyOn(second.api, 'decideDeployReview')
    await second.user.type(await screen.findByLabelText(STAFF.note), 'The traffic read is too short.')
    await second.user.click(screen.getByRole('button', { name: STAFF.reject }))
    expect(rejected).toHaveBeenCalledWith('rv-storefront-m25', { decision: 'rejected', note: 'The traffic read is too short.' })
    expect(await screen.findByText(STAFF.rejected)).toBeTruthy()
  })

  it('reject needs a note', async () => {
    const { user, api } = await staffAt('/staff/reviews/rv-orders-m26')
    const decide = vi.spyOn(api, 'decideDeployReview')
    await user.click(await screen.findByRole('button', { name: STAFF.reject }))
    expect(decide).not.toHaveBeenCalled()
    const note = screen.getByLabelText(STAFF.note)
    expect(note.getAttribute('aria-invalid')).toBe('true')
    // Announced (WCAG 4.1.3) and the note field takes focus.
    expect(screen.getByRole('alert').textContent).toBe(STAFF.noteRequired)
    expect(document.activeElement).toBe(note)
    // Spaces are not a note.
    await user.type(note, '   ')
    await user.click(screen.getByRole('button', { name: STAFF.reject }))
    expect(decide).not.toHaveBeenCalled()
  })

  it('a decision the API refuses (409) says why and reads the review again', async () => {
    const { user, api } = await staffAt('/staff/reviews/rv-orders-m26')
    const get = vi.spyOn(api, 'getDeployReview')
    vi.spyOn(api, 'decideDeployReview').mockRejectedValue(new ApiError(409, 'This review has already been decided or replaced.'))
    await user.click(await screen.findByRole('button', { name: STAFF.approve }))
    expect(await screen.findByText(STAFF.conflict)).toBeTruthy()
    // The API's own words, and the review is read again so the page shows what changed.
    expect(screen.getByText('This review has already been decided or replaced.')).toBeTruthy()
    await waitFor(() => expect(get.mock.calls.length).toBeGreaterThanOrEqual(1))
    expect(screen.queryByRole('button', { name: STAFF.approve })).toBeNull()
  })

  it("moving between staff pages puts focus on the new page's heading; the first page leaves focus alone", async () => {
    // Each staff page mounts its own layout, so the focus move can't hang on the layout's first run.
    const { user } = await staffAt('/staff/reviews')
    const t = await queue()
    await new Promise((resolve) => setTimeout(resolve, 100))
    expect(document.activeElement).toBe(document.body)
    await user.click(within(t).getByRole('link', { name: STAFF.openReview('ECS on Fargate', 'Orders') }))
    const h1 = await screen.findByRole('heading', { level: 1, name: STAFF.reviewTitle('ECS on Fargate', 'Orders') }, { timeout: 10_000 })
    await waitFor(() => expect(document.activeElement).toBe(h1))
    // And back to the queue by the staff links.
    await user.click(within(screen.getByRole('navigation', { name: STAFF.nav })).getByRole('link', { name: STAFF.reviews }))
    const queueH1 = await screen.findByRole('heading', { level: 1, name: STAFF.reviewsTitle })
    await waitFor(() => expect(document.activeElement).toBe(queueH1))
  })

  it('staff pages name the browser tab after their heading', async () => {
    await staffAt('/staff/reviews')
    await queue()
    await waitFor(() => expect(document.title).toBe(`${STAFF.reviewsTitle} · Cloudoptics`))
    cleanup()
    localStorage.clear()
    // The heading changes once the review loads, after the route has settled on "Reviews":
    // the tab title follows it.
    const real = DemoApi.prototype.getDeployReview
    let release = () => {}
    const held = new Promise<void>((resolve) => (release = resolve))
    vi.spyOn(DemoApi.prototype, 'getDeployReview').mockImplementation(async function (this: DemoApi, id: string) {
      await held
      return real.call(this, id)
    })
    await staffAt('/staff/reviews/rv-orders-m26')
    await waitFor(() => expect(document.title).toBe(`${STAFF.reviewsTitle} · Cloudoptics`))
    await new Promise((resolve) => setTimeout(resolve, 50))
    release()
    await screen.findByRole('heading', { level: 1, name: STAFF.reviewTitle('ECS on Fargate', 'Orders') }, { timeout: 10_000 })
    await waitFor(() => expect(document.title).toBe(`${STAFF.reviewTitle('ECS on Fargate', 'Orders')} · Cloudoptics`))
  })

  it('a review the latest report no longer matches cannot be decided', async () => {
    const real = DemoApi.prototype.getDeployReview
    vi.spyOn(DemoApi.prototype, 'getDeployReview').mockImplementation(async function (this: DemoApi, id: string) {
      return { ...(await real.call(this, id)), current: false }
    })
    await staffAt('/staff/reviews/rv-orders-m26')
    expect(await screen.findByText(STAFF.stale)).toBeTruthy()
    expect(screen.queryByRole('button', { name: STAFF.approve })).toBeNull()
  })

  it('a decided review shows who decided and when, with no buttons', async () => {
    await staffAt('/staff/reviews/rv-shop-m24')
    expect(await screen.findByText(STAFF.decided(REVIEW_STATUS.approved, 'reviewer@example.com', '17 Dec 2026'))).toBeTruthy()
    expect(screen.queryByRole('button', { name: STAFF.approve })).toBeNull()
    expect(screen.queryByRole('button', { name: STAFF.reject })).toBeNull()
  })

  it('a decided review with no one recorded as deciding leaves out "by"', async () => {
    const real = DemoApi.prototype.getDeployReview
    vi.spyOn(DemoApi.prototype, 'getDeployReview').mockImplementation(async function (this: DemoApi, id: string) {
      return { ...(await real.call(this, id)), decidedByEmail: null }
    })
    await staffAt('/staff/reviews/rv-shop-m24')
    expect(await screen.findByText(`${REVIEW_STATUS.approved} on 17 Dec 2026.`)).toBeTruthy()
    expect(document.body.textContent).not.toMatch(/by\s+on /)
  })

  it('a decided review shows the decision and no buttons', async () => {
    const { user } = await staffAt('/staff/reviews')
    await queue()
    await user.selectOptions(screen.getByRole('combobox', { name: STAFF.statusFilter }), 'approved')
    const t = await queue()
    await waitFor(() => expect(within(t).getAllByRole('row').slice(1)).toHaveLength(1))
    expect(within(t).getByText('shop-prod')).toBeTruthy()
    expect(screen.getByRole('option', { name: REVIEW_STATUS.superseded })).toBeTruthy()
    expect(within(t).queryByRole('button')).toBeNull()
  })

  it('staff MFA errors show the staff MFA message', async () => {
    vi.spyOn(DemoApi.prototype, 'listDeployReviews').mockRejectedValue(new ApiError(401, MFA_REQUIRED_MESSAGE, [], 'mfa_required'))
    await staffAt('/staff/reviews')
    expect(await screen.findByText(MFA_REQUIRED_MESSAGE)).toBeTruthy()
  })

  it('people who are not staff are sent away', async () => {
    const { router } = await staffAt('/staff/reviews', false)
    await waitFor(() => expect(router.state.location.pathname).not.toBe('/staff/reviews'))
  })
})
