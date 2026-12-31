import { cleanup, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { ConnectionGroups, GroupDetail } from '../../api/costmap'
import { ApiError } from '../../api/types'
import { costsFor, detailFor, listFor, open, suggestionFor, usdShown, workspace } from './testing'

// ADR-023 screen 3: review one group. Every write sends the version it was drawn from; a 409
// shows the server's words with Reload and is never retried.

const CHANGED = 'This group changed. Reload to see the latest.'

beforeEach(() => {
  localStorage.clear()
  sessionStorage.clear()
})
afterEach(() => {
  cleanup()
  delete document.documentElement.dataset.theme
  vi.restoreAllMocks()
})

async function reviewing(role: 'admin' | 'member' | 'viewer', detail: (connectionId: string) => GroupDetail) {
  const ws = await workspace(role)
  const g = detail(ws.connectionId)
  vi.spyOn(ws.api, 'listApplications').mockResolvedValue(listFor(ws.connectionId))
  const get = vi.spyOn(ws.api, 'getApplication').mockResolvedValue(g)
  const { user } = open(ws.api, `/applications/${g.id}`)
  await screen.findByRole('heading', { level: 1, name: g.name })
  return { ...ws, g, get, user }
}

describe('Group review', () => {
  it('confirm sends version and moves the group', async () => {
    const { api, tenantId, g, user } = await reviewing('member', (c) => suggestionFor(c))
    expect(screen.getByText('Suggested from resources connected to web-alb')).toBeTruthy()
    const decide = vi.spyOn(api, 'decideApplication').mockResolvedValue({ ...g, status: 'confirmed', version: 2 })
    await user.click(screen.getByRole('button', { name: 'Confirm' }))
    expect(decide).toHaveBeenCalledWith(tenantId, g.id, 'confirm', 1)
    expect(await screen.findByText('Confirmed.')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Unconfirm' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Confirm' })).toBeNull()
  })

  it('rename marks the form dirty and Save sends only changed fields', async () => {
    const { api, tenantId, g, user } = await reviewing('member', (c) => suggestionFor(c))
    const save = screen.getByRole('button', { name: 'Save changes' }) as HTMLButtonElement
    expect(save.disabled).toBe(true)
    const name = screen.getByLabelText('Application name')
    await user.clear(name)
    await user.type(name, 'Shop')
    expect(save.disabled).toBe(false)
    expect((screen.getByRole('button', { name: 'Confirm' }) as HTMLButtonElement).disabled).toBe(true)
    expect(screen.getByText('Save your changes before you confirm.')).toBeTruthy()
    const edit = vi.spyOn(api, 'editApplication').mockResolvedValue({ ...g, name: 'Shop', edited: true, version: 2 })
    await user.click(save)
    expect(edit).toHaveBeenCalledWith(tenantId, g.id, { version: 1, name: 'Shop' })
    expect(await screen.findByText('Changes saved.')).toBeTruthy()
  })

  it('exclude and add resources send node ids', async () => {
    const { api, tenantId, g, user } = await reviewing('admin', (c) => suggestionFor(c))
    const first = g.members.find((m) => m.role === 'member' && m.name === 'web-1')!
    await user.click(screen.getByRole('checkbox', { name: 'Exclude web-1' }))
    await user.click(screen.getByRole('button', { name: 'Add resources' }))
    const picker = screen.getByRole('group', { name: 'Not in an application' })
    const add = g.addable[0]!
    await user.click(within(picker).getAllByRole('checkbox')[0]!)
    const edit = vi.spyOn(api, 'editApplication').mockResolvedValue({ ...g, version: 2 })
    await user.click(screen.getByRole('button', { name: 'Save changes' }))
    expect(edit).toHaveBeenCalledWith(tenantId, g.id, { version: 1, include: [add.nodeId], exclude: [first.nodeId] })
  })

  it('409 shows reload, no retry', async () => {
    const { api, get, user } = await reviewing('member', (c) => suggestionFor(c))
    const decide = vi.spyOn(api, 'decideApplication').mockRejectedValue(new ApiError(409, CHANGED))
    await user.click(screen.getByRole('button', { name: 'Reject' }))
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toContain(CHANGED)
    // A space before the button, not only a margin: the alert is read as one text.
    expect(alert.textContent).toMatch(/\S Reload$/)
    expect(decide).toHaveBeenCalledTimes(1)
    const calls = get.mock.calls.length
    await user.click(within(alert).getByRole('button', { name: 'Reload' }))
    await waitFor(() => expect(get.mock.calls.length).toBeGreaterThan(calls))
    expect(decide).toHaveBeenCalledTimes(1)
  })

  it('merge dialog lists only same-connection groups', async () => {
    const ws = await workspace('member')
    const g = suggestionFor(ws.connectionId)
    const [mine] = listFor(ws.connectionId)
    const other: ConnectionGroups = {
      ...mine!,
      connectionId: 'other-connection',
      groups: [{ ...mine!.groups[0]!, id: 'elsewhere', name: 'Elsewhere', connectionId: 'other-connection' }],
    }
    vi.spyOn(ws.api, 'listApplications').mockResolvedValue([mine!, other])
    vi.spyOn(ws.api, 'getApplication').mockResolvedValue(g)
    const { user } = open(ws.api, `/applications/${g.id}`)
    await user.click(await screen.findByRole('button', { name: 'Merge with…' }))
    const panel = screen.getByRole('group', { name: `Merge into ${g.name}` })
    const offered = within(panel)
      .getAllByRole('checkbox')
      .map((c) => c.closest('label')!.textContent)
    expect(offered.sort()).toEqual(
      [
        'EKS cluster analytics (to review)',
        'admin-alb (to review)',
        'Database cluster reports-cluster (to review)',
        'shop-dev (to review)',
      ].sort(),
    )
    const merge = vi.spyOn(ws.api, 'mergeApplications').mockResolvedValue({ ...g, version: 2 })
    await user.click(within(panel).getByRole('checkbox', { name: /admin-alb/ }))
    await user.click(within(panel).getByRole('button', { name: 'Merge' }))
    const admin = mine!.groups.find((x) => x.name === 'admin-alb')!
    expect(merge).toHaveBeenCalledWith(ws.tenantId, g.id, 1, [{ id: admin.id, version: admin.version }])
  })

  it('after a 409 and Reload the form shows the latest name and version', async () => {
    const { api, tenantId, g, get, user } = await reviewing('member', (c) => suggestionFor(c))
    // Someone else renamed it meanwhile.
    get.mockResolvedValue({ ...g, name: 'Storefront', suggestedName: g.name, edited: true, version: 2 })
    vi.spyOn(api, 'decideApplication').mockRejectedValueOnce(new ApiError(409, CHANGED))
    await user.click(screen.getByRole('button', { name: 'Confirm' }))
    await user.click(within(await screen.findByRole('alert')).getByRole('button', { name: 'Reload' }))
    await screen.findByRole('heading', { level: 1, name: 'Storefront' })
    expect((screen.getByLabelText('Application name') as HTMLInputElement).value).toBe('Storefront')
    // Not dirty: Confirm is allowed, and Save changes has nothing to send.
    expect((screen.getByRole('button', { name: 'Confirm' }) as HTMLButtonElement).disabled).toBe(false)
    expect((screen.getByRole('button', { name: 'Save changes' }) as HTMLButtonElement).disabled).toBe(true)
    const decide = vi.spyOn(api, 'decideApplication').mockResolvedValue({ ...g, status: 'confirmed', version: 3 })
    await user.click(screen.getByRole('button', { name: 'Confirm' }))
    expect(decide).toHaveBeenCalledWith(tenantId, g.id, 'confirm', 2)
  })

  it('shared uses say how sure we are: configuration plain, inferred probable, self-reference possible', async () => {
    await reviewing('viewer', (c) => {
      const d = detailFor(c)
      const use = d.members.find((m) => m.role === 'shared_use')!
      return {
        ...d,
        members: [
          ...d.members.filter((m) => m.role === 'member'),
          { ...use, nodeId: 'n-config', name: 'nat-config', confidence: null },
          { ...use, nodeId: 'n-medium', name: 'db-medium', confidence: 'medium' as const },
          { ...use, nodeId: 'n-low', name: 'db-low', confidence: 'low' as const },
        ],
      }
    })
    const uses = screen.getByRole('list', { name: 'Shared resources it uses' })
    const line = (name: string) => within(uses).getByText(name).closest('li')!.textContent
    expect(line('nat-config')).not.toMatch(/probably|possible/)
    expect(line('db-medium')).toMatch(/probably uses it \(from security group rules\)/)
    expect(line('db-low')).toMatch(/possible\. Only a security group that allows itself links them\./)
  })

  it('says when the list of resources to add is cut short', async () => {
    const { user } = await reviewing('member', (c) => suggestionFor(c, { addableTruncated: true }))
    await user.click(screen.getByRole('button', { name: 'Add resources' }))
    const picker = screen.getByRole('group', { name: 'Not in an application' })
    expect(within(picker).getByText(/Showing the first 500\./)).toBeTruthy()
  })

  it('viewer sees no actions', async () => {
    await reviewing('viewer', (c) => suggestionFor(c))
    expect(screen.queryByRole('button', { name: /Confirm|Reject|Save changes|Merge|Add resources/ })).toBeNull()
    expect(screen.queryByRole('checkbox')).toBeNull()
    expect(screen.queryByLabelText('Application name')).toBeNull()
    expect(screen.getByRole('region', { name: 'Resources in web' })).toBeTruthy()
  })

  it('confirmed: new since you confirmed, Mark as seen and Unconfirm', async () => {
    const { api, tenantId, g, user } = await reviewing('member', (c) => {
      const d = detailFor(c)
      return {
        ...d,
        newSinceConfirmed: 1,
        members: d.members.map((m) => (m.name === 'web-2' ? { ...m, newSinceConfirmed: true } : m)),
      }
    })
    expect(screen.getByText('New since you confirmed')).toBeTruthy()
    const edit = vi.spyOn(api, 'editApplication').mockResolvedValue({ ...g, newSinceConfirmed: 0, version: 3 })
    await user.click(screen.getByRole('button', { name: 'Mark as seen' }))
    expect(edit).toHaveBeenCalledWith(tenantId, g.id, { version: g.version, acknowledge: true })
    expect(screen.getByRole('button', { name: 'Unconfirm' })).toBeTruthy()
  })

  it('shows inferred links, possible shared uses and what we couldn\'t see', async () => {
    const { g } = await reviewing('viewer', (c) => {
      const d = detailFor(c)
      return {
        ...d,
        members: d.members.map((m) => (m.role === 'shared_use' ? { ...m, confidence: 'low' as const } : m)),
      }
    })
    expect(screen.getAllByText(/probably uses .+ \(from security group rules\)/).length).toBeGreaterThan(0)
    expect(screen.getAllByText(/possible\. Only a security group that allows itself links them\./).length).toBeGreaterThan(0)
    const unseen = screen.getByRole('list', { name: `What we couldn't see for ${g.name}` })
    expect(within(unseen).getByText('Actual traffic between resources')).toBeTruthy() // on every map (AC7)
  })

  it("shows couldn't-see amounts and links, one row per NAT gateway", async () => {
    const errors = vi.spyOn(console, 'error')
    const ws = await workspace('viewer')
    const nat = 'NAT gateway traffic split is an estimate'
    const g: GroupDetail = {
      ...detailFor(ws.connectionId),
      couldntSee: [
        { key: 'traffic', item: 'Actual traffic between resources', detail: 'No flow logs.', costUsd: null, link: null },
        {
          key: 'data_transfer',
          item: 'Data transfer not tied to a resource',
          detail: 'Across this account, shown as a total, not shared out.',
          costUsd: '4.000000',
          costShown: usdShown('4.00'),
          link: null,
        },
        { key: 'nat_estimate', item: nat, detail: 'shop-nat-a: estimate.', costUsd: null, link: null },
        { key: 'nat_estimate', item: nat, detail: 'shop-nat-b: estimate.', costUsd: null, link: null },
        {
          key: 'containers',
          item: 'Container cost per service',
          detail: "Couldn't split, because split cost data is off.",
          costUsd: null,
          link: 'split_data',
        },
      ],
    }
    vi.spyOn(ws.api, 'listApplications').mockResolvedValue(listFor(ws.connectionId))
    vi.spyOn(ws.api, 'getApplication').mockResolvedValue(g)
    vi.spyOn(ws.api, 'listMapCosts').mockResolvedValue(costsFor(ws.connectionId))
    open(ws.api, `/applications/${g.id}`)
    await screen.findByRole('heading', { level: 1, name: g.name })
    const unseen = screen.getByRole('list', { name: `What we couldn't see for ${g.name}` })
    expect(within(unseen).getAllByRole('listitem')).toHaveLength(5)
    expect(within(unseen).getAllByText(nat)).toHaveLength(2)
    expect(await within(unseen).findByText(/4\.00/)).toBeTruthy()
    const link = within(unseen).getByRole('link', { name: 'Split cost data' })
    expect(link.getAttribute('href')).toBe('/applications/split-data')
    const dup = errors.mock.calls.filter((args) => args.map(String).join(' ').includes('same key'))
    expect(dup).toEqual([])
  })

  it('members table region has a unique aria-label', async () => {
    await reviewing('member', (c) => suggestionFor(c))
    const regions = screen.getAllByRole('region', { name: 'Resources in web' })
    expect(regions).toHaveLength(1)
    expect(regions[0]!.getAttribute('tabindex')).toBe('0')
    expect(regions[0]!.className).toContain('overflow-x-auto')
  })

  it('renders in dark mode with token classes only', async () => {
    document.documentElement.dataset.theme = 'dark'
    await reviewing('member', (c) => detailFor(c))
    const classes = [...document.querySelectorAll('[class]')].map((el) => el.getAttribute('class') ?? '')
    expect(classes.length).toBeGreaterThan(10)
    for (const c of classes) {
      expect(c).not.toMatch(/#|\[(#|rgb|hsl)/)
    }
  })
})
