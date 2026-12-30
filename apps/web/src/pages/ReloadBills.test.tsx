import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it } from 'vitest'

import { ApiError, type Api, type Connection, type ReloadStatus } from '../api/types'
import { ApiProvider } from '../app/context'
import { ReloadBills } from './ReloadBills'

// MAP-RELOAD: after a change in how Cloudoptics reads bills, the poll reloads the months read
// before it on its own (reason mapping_change). The admin sees why, and that nothing is asked of them.

const CONNECTION = { id: 'c1', provider: 'aws', curBucket: 'acme-cur' } as Connection

function status(overrides: Partial<ReloadStatus>): ReloadStatus {
  return {
    connectionId: 'c1',
    status: 'succeeded',
    period: null,
    requestedAt: '2026-12-26T06:17:00Z',
    finishedAt: '2026-12-26T06:19:00Z',
    periods: [],
    error: null,
    nextAllowedAt: null,
    reason: 'requested',
    triesLeft: null,
    held: [],
    ...overrides,
  }
}

function show(s: ReloadStatus, more: Partial<Api> = {}) {
  const api = { reloadStatus: async () => s, ...more } as unknown as Api
  render(
    <ApiProvider api={api}>
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <ReloadBills connection={CONNECTION} tenantId="t1" />
      </QueryClientProvider>
    </ApiProvider>,
  )
}

describe('ReloadBills result', () => {
  afterEach(cleanup)

  it('says an automatic reload after a mapping change was Cloudoptics’ own', async () => {
    show(
      status({
        reason: 'mapping_change',
        periods: [
          { period: '2026-11', outcome: 'reloaded', version: 'v1', detail: null },
          { period: '2026-07', outcome: 'not_in_bucket', version: null, detail: null },
        ],
      }),
    )
    expect(await screen.findByText(/Bills reloaded: the months Cloudoptics read before it changed how it reads bills/)).toBeTruthy()
    expect(screen.getByText('Cloudoptics did this on its own. There is nothing for you to do.')).toBeTruthy()
    expect(screen.getByText(/November 2026: Reloaded/)).toBeTruthy()
    expect(screen.queryByText(/all months in the export/)).toBeNull()
  })

  it('says when an automatic reload found nothing left', async () => {
    show(status({ reason: 'mapping_change' }))
    expect(await screen.findByText(/Nothing was left to reload/)).toBeTruthy()
  })

  it('shows an asked-for reload as before', async () => {
    show(status({ periods: [{ period: '2026-11', outcome: 'unchanged', version: 'v1', detail: null }] }))
    expect(await screen.findByText(/Bills reloaded: all months in the export/)).toBeTruthy()
    expect(screen.queryByText(/on its own/)).toBeNull()
  })

  it('names an automatic reload while it runs', async () => {
    show(status({ status: 'running', finishedAt: null, reason: 'mapping_change' }))
    expect(await screen.findByText(/Reloading the months Cloudoptics read before it changed how it reads bills/)).toBeTruthy()
  })
})

// Review #240 S3 and B1: what an admin reads after automatic reloads fail, and when a reload already waits.
describe('ReloadBills after an automatic reload fails', () => {
  afterEach(cleanup)

  it('a bucket that could not be listed: says it tries again, never that nothing was left', async () => {
    show(status({ reason: 'mapping_change', status: 'failed', periods: [], error: 'AccessDenied', triesLeft: 2 }))
    expect(await screen.findByText(/The reload did not finish/)).toBeTruthy()
    expect(screen.queryByText(/Nothing was left to reload/)).toBeNull()
    expect(screen.queryByText(/There is nothing for you to do\.$/)).toBeNull()
    expect(
      screen.getByText(
        'Cloudoptics tries the months that failed again a day later, up to 2 more times. There is nothing for you to do yet.',
      ),
    ).toBeTruthy()
    expect(screen.getByText('AccessDenied')).toBeTruthy()
  })

  it('after the last try: says it stopped, and that Reload bills is the way', async () => {
    show(
      status({
        reason: 'mapping_change',
        status: 'failed',
        periods: [{ period: '2026-09', outcome: 'failed', version: '2026-09-v1', detail: 'Failed the checks: completeness' }],
        triesLeft: 0,
      }),
    )
    expect(await screen.findByText(/The reload did not finish/)).toBeTruthy()
    expect(screen.queryByText(/There is nothing for you to do/)).toBeNull()
    expect(
      screen.getByText(
        'Cloudoptics has stopped trying on its own. Check that Cloudoptics can read the export bucket, then use Reload bills for these months.',
      ),
    ).toBeTruthy()
  })

  it('a manifest S3 did not give: a failed month to try again, not a support case', async () => {
    show(
      status({
        reason: 'mapping_change',
        status: 'partial',
        periods: [
          { period: '2026-08', outcome: 'reloaded', version: '2026-08-v1', detail: null },
          { period: '2026-09', outcome: 'failed', version: null, detail: "Could not read the export's manifest (SlowDown)" },
        ],
        triesLeft: 2,
      }),
    )
    expect(await screen.findByText(/Bills partly reloaded/)).toBeTruthy()
    expect(screen.getByText(/September 2026: Failed \(Could not read the export's manifest \(SlowDown\)\)/)).toBeTruthy()
    expect(screen.queryByText(/support case/)).toBeNull()
    expect(screen.getByText(/again a day later, up to 2 more times/)).toBeTruthy()
  })

  it('one try left reads in the singular', async () => {
    show(status({ reason: 'mapping_change', status: 'failed', periods: [], triesLeft: 1 }))
    expect(await screen.findByText(/up to 1 more time\. /)).toBeTruthy()
  })

  it('switched off: shows the reason only', async () => {
    show(
      status({
        reason: 'mapping_change',
        status: 'failed',
        periods: [],
        error: 'Automatic reloads are switched off: nothing was reloaded.',
      }),
    )
    expect(await screen.findByText('Automatic reloads are switched off: nothing was reloaded.')).toBeTruthy()
    expect(screen.queryByText(/Nothing was left to reload|tries the months|stopped trying/)).toBeNull()
  })

  it('a reload already queued: says so as information, not as an error', async () => {
    const user = userEvent.setup()
    const queued = new ApiError(
      409,
      'A reload of this connection is already queued. Try again when it finishes.',
      [],
      'reload_queued',
    )
    show(status({ status: 'running', finishedAt: null, reason: 'mapping_change' }), {
      reloadStatus: async () => status({ status: 'succeeded', reason: 'mapping_change' }),
      reloadBills: async () => {
        throw queued
      },
    })
    await user.click(await screen.findByRole('button', { name: 'Reload bills…' }))
    await user.click(screen.getByRole('button', { name: 'Reload' }))
    const note = await screen.findByText(queued.message)
    expect(note.closest('[role]')?.getAttribute('role')).toBe('status')
    expect(screen.queryByRole('alert')).toBeNull()
  })
})

// Review #240 round 2's N9: an automatic reload that read no month, and one cut off hours ago.
describe('ReloadBills when an automatic reload read no month or was cut off', () => {
  afterEach(cleanup)

  it('the month left waits for its next try: says so, never that nothing was left', async () => {
    show(status({ reason: 'mapping_change', held: ['2026-08'], triesLeft: 2 }))
    const title = await screen.findByText(/No bills reloaded yet: the months Cloudoptics read before it changed how it reads bills/)
    expect(
      screen.getByText(
        'August 2026 waits for its next try. Cloudoptics tries it again a day after the last try, up to 2 more times. There is nothing for you to do yet.',
      ),
    ).toBeTruthy()
    expect(screen.queryByText(/Nothing was left to reload/)).toBeNull()
    expect(screen.queryByText(/Bills reloaded/)).toBeNull()
    // Nothing to do: a status message, not an alert.
    expect(title.closest('[role]')?.getAttribute('role')).toBe('status')
  })

  it('months left after their last try: names them and says Reload bills is the way', async () => {
    show(status({ reason: 'mapping_change', held: ['2026-08', '2026-09'], triesLeft: 0 }))
    expect(
      await screen.findByText(
        'Cloudoptics has stopped trying August 2026 and September 2026 on its own. Check that Cloudoptics can read the export bucket, then use Reload bills for those months.',
      ),
    ).toBeTruthy()
    expect(screen.getByText(/^No bills reloaded: the months Cloudoptics read before/)).toBeTruthy()
    expect(screen.queryByText(/nothing for you to do|Nothing was left/)).toBeNull()
  })

  it('cut off hours ago: says what follows, never "Try again" beside "nothing for you to do"', async () => {
    show(
      status({
        reason: 'mapping_change',
        status: 'failed',
        finishedAt: null,
        periods: [],
        error: 'The automatic reload stopped before it finished.',
        triesLeft: 2,
      }),
    )
    expect(await screen.findByText('The automatic reload stopped before it finished.')).toBeTruthy()
    expect(screen.getByText(/again a day later, up to 2 more times\. There is nothing for you to do yet\./)).toBeTruthy()
    expect(screen.queryByText(/Try again/)).toBeNull()
  })
})
