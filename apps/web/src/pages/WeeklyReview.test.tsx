import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { bannedIn } from '../../scripts/check-bundle-size.mjs'
import { DemoApi } from '../api/demo'
import type { ReviewAction, WeeklyReview } from '../api/types'
import { ApiProvider } from '../app/context'
import { createAppRouter } from '../app/router'

// PRD v2 REV (ADR-038): the weekly review page and the email link's page. Off unless the
// deployment turns it on; every sentence is the API's.

const action = (n: number, more: Partial<ReviewAction> = {}): ReviewAction => ({
  id: `00000000-0000-4000-8000-00000000000${n}`,
  title: `Delete unattached gp2 volume data-${n} (100 GiB)`,
  saving: `Saves about USD ${n}0.00 a month.`,
  risk: 'Risk: low. A backup copy is kept, so it can be restored from that.',
  owner: 'Owner: no one yet.',
  assigneeId: null,
  steps: ['Open the volume in the AWS console.', 'Choose Actions, then Delete volume, and confirm.'],
  consoleUrl: 'https://console.aws.amazon.com/ec2/home#Volumes:',
  state: 'open',
  stateText: null,
  ...more,
})

const REVIEW: WeeklyReview = {
  weekStart: '2026-10-19',
  weekEnd: '2026-10-25',
  heading: 'Weekly review for Acme: 19 Oct to 25 Oct 2026',
  intro: 'Your 15-minute weekly review.',
  sections: [
    { title: 'Spend last week', lines: ['Spent USD 120.00 last week, against USD 60.00 the week before.'], path: '/costs', link: 'Open the Costs page' },
    { title: 'Budget alerts', lines: ['Not checked: Cloudoptics is not checking budget alerts for this workspace yet.'], path: '/overview', link: 'Open the Overview' },
  ],
  actionsTitle: '5 things to do this week',
  actionsEmpty: 'Nothing to do this week.',
  actions: [action(1), action(2, { state: 'done', stateText: 'Marked done.' }), action(3), action(4), action(5)],
  wordsTitle: 'Words used in this review',
  words: [{ term: 'Volume', meaning: 'a disk for a server.' }],
  footer: 'Amounts in USD, as billed.',
  canAct: true,
}

function mount(path: string, change: (api: DemoApi) => void = () => {}) {
  const api = new DemoApi(0)
  api.openSample()
  change(api)
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = createAppRouter({ api, queryClient }, createMemoryHistory({ initialEntries: [path] }))
  render(
    <ApiProvider api={api}>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </ApiProvider>,
  )
  return { api, router }
}

function switchedOn(api: DemoApi, review: WeeklyReview = REVIEW) {
  const real = api.getTenant.bind(api)
  vi.spyOn(api, 'getTenant').mockImplementation(async (id) => ({ ...(await real(id)), weeklyReview: true }))
  vi.spyOn(api, 'weeklyReview').mockResolvedValue(review)
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  window.history.replaceState(null, '', '/')
})

describe('Weekly review (REV)', () => {
  it('REV-AC1: while off there is no link, /review goes to the Overview and nothing is asked', async () => {
    let asked = 0
    const { router } = mount('/review', (api) => {
      vi.spyOn(api, 'weeklyReview').mockImplementation(async () => {
        asked += 1
        throw new Error('not asked while off')
      })
    })
    await waitFor(() => expect(router.state.location.pathname).toBe('/overview'))
    const nav = screen.getAllByRole('navigation', { name: 'Main' })[0]!
    expect(within(nav).queryByRole('link', { name: 'Weekly review' })).toBeNull()
    expect(asked).toBe(0)
  })

  it('REV-AC2 AC3: one page, as the API words it, with five actions: owner, saving, risk and steps', async () => {
    mount('/review', switchedOn)
    const h1 = await screen.findByRole('heading', { level: 1, name: REVIEW.heading })
    expect(h1).toBeTruthy()
    const nav = screen.getAllByRole('navigation', { name: 'Main' })[0]!
    expect(within(nav).getByRole('link', { name: 'Weekly review' })).toBeTruthy()
    const h2 = screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent)
    expect(h2).toEqual(['Spend last week', 'Budget alerts', '5 things to do this week', 'Words used in this review'])
    expect(screen.getAllByRole('heading', { level: 3 })).toHaveLength(5)
    const first = screen.getByRole('heading', { level: 3, name: REVIEW.actions[0]!.title }).closest('li')!
    expect(within(first).getByText('Saves about USD 10.00 a month.')).toBeTruthy()
    expect(within(first).getByText(/^Risk: low\./)).toBeTruthy()
    // The owner is chosen on the recommendation's own page, as from the email.
    expect(within(first).getByText('Owner: no one yet.')).toBeTruthy()
    const choose = within(first).getByRole('link', { name: 'Choose an owner' })
    expect(choose.getAttribute('href')).toBe(`/recommendations/${REVIEW.actions[0]!.id}`)
    expect(choose.getAttribute('aria-describedby')).toBe(`review-${REVIEW.actions[0]!.id}`)
    expect(within(first).getByText('Choose Actions, then Delete volume, and confirm.')).toBeTruthy()
    expect(within(first).getByRole('link', { name: 'Open it in the console' }).getAttribute('href')).toBe(
      REVIEW.actions[0]!.consoleUrl,
    )
    // Done since the email: it says so, and offers nothing more to do.
    const done = screen.getByRole('heading', { level: 3, name: REVIEW.actions[1]!.title }).closest('li')!
    expect(within(done).getByText('Marked done.')).toBeTruthy()
    expect(within(done).queryByRole('button')).toBeNull()
    expect(screen.getByText('Volume:')).toBeTruthy()
    expect(screen.getByText('Amounts in USD, as billed.')).toBeTruthy()
  })

  it('REV-AC4: Done and Not relevant from the app, for the action named by its title', async () => {
    let marked: unknown[] = []
    mount('/review', (api) => {
      switchedOn(api)
      vi.spyOn(api, 'markReviewAction').mockImplementation(async (...args) => {
        marked = args
      })
    })
    const first = (await screen.findByRole('heading', { level: 3, name: REVIEW.actions[0]!.title })).closest('li')!
    const button = within(first).getByRole('button', { name: 'Not relevant' })
    // The button's name is the email link's words; its description is the action (WCAG 2.4.4).
    expect(button.getAttribute('aria-describedby')).toBe(`review-${REVIEW.actions[0]!.id}`)
    fireEvent.click(button)
    await waitFor(() => expect(marked.slice(1)).toEqual([REVIEW.actions[0]!.id, 'not_relevant']))
  })

  it('REV-AC4: after a mark, focus moves to the action\'s title and the page says what it now is', async () => {
    const marked = { ...REVIEW, actions: [action(1, { state: 'done', stateText: 'Marked done.' }), ...REVIEW.actions.slice(1)] }
    mount('/review', (api) => {
      switchedOn(api)
      vi.spyOn(api, 'weeklyReview').mockResolvedValueOnce(REVIEW).mockResolvedValue(marked)
      vi.spyOn(api, 'markReviewAction').mockResolvedValue(undefined)
    })
    const title = await screen.findByRole('heading', { level: 3, name: REVIEW.actions[0]!.title })
    const status = screen.getByRole('status')
    expect(status.textContent).toBe('')
    fireEvent.click(within(title.closest('li')!).getByRole('button', { name: 'Mark as done' }))
    // WCAG 2.2 4.1.3: a polite status message, in the API's words; 2.4.3: focus is not lost.
    await waitFor(() => expect(status.textContent).toBe(`${REVIEW.actions[0]!.title}: Marked done.`))
    expect(document.activeElement).toBe(title)
    expect(within(title.closest('li')!).queryByRole('button')).toBeNull()
  })

  it('REV-AC4: viewers read the review with no buttons', async () => {
    mount('/review', (api) => switchedOn(api, { ...REVIEW, canAct: false }))
    await screen.findByRole('heading', { level: 1, name: REVIEW.heading })
    expect(screen.queryByRole('button', { name: 'Mark as done' })).toBeNull()
    expect(screen.queryByRole('link', { name: 'Choose an owner' })).toBeNull()
    expect(screen.getAllByText('Owner: no one yet.').length).toBe(4)
  })

  it('REV-AC4: the email link page asks first, takes the secret out of the address, and acts only on its button', async () => {
    window.history.replaceState(null, '', '/review/act#s3cret-token')
    const check = vi.fn(async () => ({
      state: 'ready' as const,
      heading: 'Mark it as done?',
      message: '“Delete volume” in Acme. This link works once, for you only.',
      button: 'Mark as done',
    }))
    const apply = vi.fn(async () => ({
      state: 'done' as const,
      heading: 'Marked as done',
      message: '“Delete volume” is marked done.',
      button: null,
    }))
    mount('/review/act', (api) => {
      vi.spyOn(api, 'checkReviewLink').mockImplementation(check)
      vi.spyOn(api, 'applyReviewLink').mockImplementation(apply)
    })
    await screen.findByRole('heading', { level: 1, name: 'Mark it as done?' })
    expect(check).toHaveBeenCalledWith('s3cret-token')
    expect(window.location.hash).toBe('')
    expect(apply).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Mark as done' }))
    const marked = await screen.findByRole('heading', { level: 1, name: 'Marked as done' })
    // The button is gone: focus is on the new heading, not lost to the page (WCAG 2.2 2.4.3).
    expect(document.activeElement).toBe(marked)
    expect(apply).toHaveBeenCalledTimes(1)
    expect(apply).toHaveBeenCalledWith('s3cret-token')
    expect(screen.queryByRole('button', { name: 'Mark as done' })).toBeNull()
    expect(screen.getByRole('status').textContent).toBe('“Delete volume” is marked done.')
  })

  it("REV-AC5: the page's own words hold no banned customer word", () => {
    const source = readFileSync(join(import.meta.dirname, 'WeeklyReview.tsx'), 'utf8')
    expect(bannedIn(source)).toEqual([])
  })
})
