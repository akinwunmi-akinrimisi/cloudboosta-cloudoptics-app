import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'

import fixture from '../../api/__fixtures__/deploy.cloudwatch.json'
import { DemoApi } from '../../api/demo'
import type { CloudWatchOptIn as OptIn } from '../../api/deploy'
import { ApiError } from '../../api/types'
import { ApiProvider } from '../../app/context'
import { CloudWatchOptIn } from './CloudWatchOptIn'

const CAPTURE = fixture as OptIn

function mount(over: Partial<OptIn> = {}, isAdmin = true, unavailable = false, advice = true) {
  const api = new DemoApi(0)
  vi.spyOn(api, 'getTenant').mockResolvedValue({ id: 't1', name: 'x', countryCode: 'NG', displayCurrency: 'NGN', timeZone: 'UTC', mfaRequired: false, status: 'active', createdAt: '', role: 'admin', deployAdvice: advice })
  const get = vi.spyOn(api, 'getCloudWatch')
  if (unavailable) get.mockRejectedValue(new ApiError(404, 'Not available for this workspace.'))
  else get.mockResolvedValue({ ...CAPTURE, ...over })
  const accept = vi.spyOn(api, 'acceptCloudWatch').mockResolvedValue({ ...CAPTURE, ...over, accepted: true, acceptedAt: '2026-12-20T09:00:00Z' })
  const raise = vi.spyOn(api, 'raiseCloudWatchLimit').mockResolvedValue({ ...CAPTURE, ...over, accepted: true, capMetrics: 5000 })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <ApiProvider api={api}>
      <QueryClientProvider client={client}>
        <button type="button">Before</button>
        <CloudWatchOptIn tenantId="t1" connectionId="c1" isAdmin={isAdmin} />
      </QueryClientProvider>
    </ApiProvider>,
  )
  return { api, get, accept, raise, user: userEvent.setup() }
}

afterEach(cleanup)

describe('CloudWatch opt-in', () => {
  it('opt-in shows the exact figures and the price date', async () => {
    const { user } = mount()
    await user.click(await screen.findByRole('button', { name: 'Turn on traffic reading' }))
    const dialog = screen.getByRole('dialog', { name: 'Let Cloudoptics read your traffic' })
    expect(dialog.getAttribute('aria-modal')).toBe('true')
    expect(within(dialog).getByText('$0.00028')).toBeTruthy()
    expect(within(dialog).getByText('$0.00817')).toBeTruthy()
    expect(within(dialog).getByText('17 Dec 2026')).toBeTruthy()
    expect(within(dialog).getByText('2,000 reads')).toBeTruthy()
    expect(within(dialog).getByText(/raise the limit here at any time/)).toBeTruthy()
    // WCAG 2.5.3: the checkbox's name is its visible label.
    // Review M2: the estimate is an upper bound (agent and Container Insights counted wherever
    // they could exist), so the words say "at most", never "about".
    expect(within(dialog).getByRole('checkbox', { name: 'I understand this adds at most $0.00817 a month to our AWS bill' })).toBeTruthy()
    expect(within(dialog).getByText('Each month after that, at most')).toBeTruthy()
    expect(within(dialog).getByText('First build (once), at most')).toBeTruthy()
    expect(dialog.textContent).not.toMatch(/about \$/)
  })

  it('accept needs the box ticked, then records and returns focus', async () => {
    const { user, accept } = mount()
    const entry = await screen.findByRole('button', { name: 'Turn on traffic reading' })
    await user.click(entry)
    const button = screen.getByRole('button', { name: 'Accept and turn on' }) as HTMLButtonElement
    expect(button.disabled).toBe(true)
    expect(screen.getByText('Tick the box to turn this on')).toBeTruthy()
    await user.click(screen.getByRole('checkbox'))
    expect(button.disabled).toBe(false)
    await user.click(button)
    expect(accept).toHaveBeenCalledWith('t1', 'c1')
    await screen.findByText(/Traffic reading is on/)
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('accept disabled for non-admins with the reason', async () => {
    const { user, accept } = mount({}, false)
    await user.click(await screen.findByRole('button', { name: 'Turn on traffic reading' }))
    expect((screen.getByRole('button', { name: 'Accept and turn on' }) as HTMLButtonElement).disabled).toBe(true)
    expect(screen.getByText('Only an admin can turn this on')).toBeTruthy()
    // The figures are still there to read.
    expect(screen.getByText('$0.00817')).toBeTruthy()
    expect(accept).not.toHaveBeenCalled()
  })

  it("accept disabled when the price couldn't be read", async () => {
    const { user } = mount({ couldntPrice: 'The AWS price list could not be read for this Region.', monthUsd: null, firstBuildUsd: null })
    await user.click(await screen.findByRole('button', { name: 'Turn on traffic reading' }))
    expect((screen.getByRole('button', { name: 'Accept and turn on' }) as HTMLButtonElement).disabled).toBe(true)
    expect(screen.getByText('The AWS price list could not be read for this Region.')).toBeTruthy()
    expect(screen.queryByRole('checkbox')).toBeNull()
  })

  it("with no price and no reason from the API, says we couldn't read the price (M1)", async () => {
    const { user } = mount({ couldntPrice: null, monthUsd: null, firstBuildUsd: null })
    await user.click(await screen.findByRole('button', { name: 'Turn on traffic reading' }))
    expect(screen.getByText("We couldn't read the price, so this can't be turned on yet.")).toBeTruthy()
    expect(screen.queryByText('Only an admin can turn this on')).toBeNull()
  })

  it('a disabled "Raise the limit" says why, tied to the field (M2, WCAG 3.3.1)', async () => {
    const { user } = mount({ accepted: true, acceptedAt: '2026-12-12T09:00:00Z' })
    await user.click(await screen.findByRole('button', { name: 'Traffic reading is on' }))
    const box = screen.getByLabelText('New monthly limit') as HTMLInputElement
    const go = screen.getByRole('button', { name: 'Raise the limit' }) as HTMLButtonElement
    // Untouched: nothing to complain about yet, the limit is simply unchanged.
    await user.clear(box)
    await user.type(box, '1500')
    const reason = screen.getByText('Enter a whole number above 2,000 and at most 10,000.')
    expect(box.getAttribute('aria-invalid')).toBe('true')
    expect(box.getAttribute('aria-describedby')?.split(' ')).toContain(reason.id)
    expect(go.getAttribute('aria-describedby')?.split(' ')).toContain(reason.id)
    await user.clear(box)
    await user.type(box, '5000')
    expect(screen.queryByText('Enter a whole number above 2,000 and at most 10,000.')).toBeNull()
    expect(box.getAttribute('aria-invalid')).not.toBe('true')
  })

  it('a non-admin sees why "Raise the limit" is off', async () => {
    const { user } = mount({ accepted: true, acceptedAt: '2026-12-12T09:00:00Z' }, false)
    await user.click(await screen.findByRole('button', { name: 'Traffic reading is on' }))
    const go = screen.getByRole('button', { name: 'Raise the limit' })
    expect(go.getAttribute('aria-describedby')).toBeTruthy()
    expect(document.getElementById(go.getAttribute('aria-describedby')!.split(' ')[0]!)?.textContent).toContain('Only an admin')
  })

  it('traps focus, closes on Escape and gives focus back', async () => {
    const { user } = mount()
    const entry = await screen.findByRole('button', { name: 'Turn on traffic reading' })
    await user.click(entry)
    const dialog = screen.getByRole('dialog')
    expect(document.activeElement).toBe(dialog)
    const inside = () => within(dialog).getAllByRole('button').concat(within(dialog).getAllByRole('checkbox'))
    expect(inside().length).toBeGreaterThan(2)
    // Tab around: focus never leaves the dialog.
    for (let i = 0; i < 8; i++) {
      await user.tab()
      expect(dialog.contains(document.activeElement)).toBe(true)
    }
    await user.tab({ shift: true })
    expect(dialog.contains(document.activeElement)).toBe(true)
    // The page behind is out of reach.
    expect(screen.getByRole('button', { name: 'Before', hidden: true }).closest('[inert]')).not.toBeNull()
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(document.activeElement).toBe(entry)
    expect(screen.getByRole('button', { name: 'Before' }).closest('[inert]')).toBeNull()
  })

  it('once on, an admin can raise the limit and never lower it', async () => {
    const { user, raise } = mount({ accepted: true, acceptedAt: '2026-12-12T09:00:00Z' })
    await user.click(await screen.findByRole('button', { name: 'Traffic reading is on' }))
    const box = screen.getByLabelText('New monthly limit') as HTMLInputElement
    const go = screen.getByRole('button', { name: 'Raise the limit' }) as HTMLButtonElement
    await user.clear(box)
    await user.type(box, '1500')
    expect(go.disabled).toBe(true)
    await user.clear(box)
    await user.type(box, '5000')
    expect(go.disabled).toBe(false)
    await user.click(go)
    expect(raise).toHaveBeenCalledWith('t1', 'c1', 5000)
    await user.clear(box)
    await user.type(box, '99999')
    expect(go.disabled).toBe(true)
    expect(screen.getByText(/ten times the planned monthly reads/)).toBeTruthy()
  })

  it('shows nothing when the workspace does not have deployment advice', async () => {
    const { container } = (mount({}, true, true), { container: document.body })
    await vi.waitFor(() => expect(screen.queryByRole('button', { name: /traffic reading/ })).toBeNull())
    expect(container.textContent).not.toMatch(/traffic reading/i)
  })

  it('is not asked when deployAdvice is off', async () => {
    const { get } = mount({}, true, false, false)
    await vi.waitFor(() => expect(get).not.toHaveBeenCalled())
    await new Promise((r) => setTimeout(r, 50))
    expect(get).not.toHaveBeenCalled()
    expect(screen.queryByRole('button', { name: /traffic reading/ })).toBeNull()
  })

  it('a server error is an error line, not "off"', async () => {
    const api = new DemoApi(0)
    vi.spyOn(api, 'getTenant').mockResolvedValue({ id: 't1', name: 'x', countryCode: 'NG', displayCurrency: 'NGN', timeZone: 'UTC', mfaRequired: false, status: 'active', createdAt: '', role: 'admin', deployAdvice: true })
    vi.spyOn(api, 'getCloudWatch').mockRejectedValue(new ApiError(500, 'Request failed (500)'))
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(
      <ApiProvider api={api}>
        <QueryClientProvider client={client}>
          <CloudWatchOptIn tenantId="t1" connectionId="c1" isAdmin />
        </QueryClientProvider>
      </ApiProvider>,
    )
    expect((await screen.findByRole('alert')).textContent).toContain('Something went wrong. Try again.')
  })
})
