import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { ApplicationCosts, ConnectionGroups, CostLine } from '../../api/costmap'
import { ApiError } from '../../api/types'
import { foldVolumes } from './CostPanel'
import { ruleText } from './words'
import { appCostsFor, costsFor, detailFor, listFor, open, workspace } from './testing'

// ADR-023 screen 3, the cost panel (stage 3 Task 10): each resource's cost for this
// application, EBS volumes once under their instance, how a shared resource is split (on hover
// and keyboard focus), what could not be split, and the split editor for members and admins.

const SHOP = '00000000-0000-4000-8000-000000000001'
const BATCH = '00000000-0000-4000-8000-000000000002'
const ALB = '111122223333:us-east-1:arn:aws:elasticloadbalancing:us-east-1:111122223333:loadbalancer/app/shop-alb/50dc6c495c0c9188'
const CHANGED = 'This split changed. Reload to see the latest.'

beforeEach(() => {
  localStorage.clear()
  sessionStorage.clear()
})
afterEach(() => {
  cleanup()
  delete document.documentElement.dataset.theme
  vi.restoreAllMocks()
})

/** The captured list with the two applications of the captured costs (shop-prod and Batch). */
function names(connectionId: string): ConnectionGroups[] {
  const [entry] = listFor(connectionId)
  const base = entry!.groups.find((g) => g.name === 'web')!
  return [
    {
      ...entry!,
      groups: [
        { ...base, id: SHOP, name: 'shop-prod' },
        { ...base, id: BATCH, name: 'Batch' },
      ],
    },
  ]
}

async function panel(role: 'admin' | 'member' | 'viewer', over: Partial<ApplicationCosts> = {}, offer = true) {
  const ws = await workspace(role)
  vi.spyOn(ws.api, 'listApplications').mockResolvedValue(names(ws.connectionId))
  vi.spyOn(ws.api, 'getApplication').mockResolvedValue(detailFor(ws.connectionId, { id: SHOP, name: 'shop-prod' }))
  const costs = appCostsFor(ws.connectionId, over)
  const get = vi.spyOn(ws.api, 'getApplicationCosts').mockResolvedValue(costs)
  vi.spyOn(ws.api, 'listMapCosts').mockResolvedValue(costsFor(ws.connectionId))
  vi.spyOn(ws.api, 'getSplitData').mockResolvedValue([{ connectionId: ws.connectionId, offer, state: 'off', natTemplateUrl: 'x' }])
  const { user } = open(ws.api, `/applications/${SHOP}`)
  const region = await screen.findByRole('region', { name: 'Costs of shop-prod' })
  return { ...ws, user, region, costs, get }
}

const rowOf = (region: HTMLElement, name: string) => within(region).getByText(name, { selector: 'td span.font-medium' }).closest('tr')!

describe('Cost panel', () => {
  it('lists lines with allocated cost and ebs children', async () => {
    const { region, costs } = await panel('viewer')
    expect(screen.getByText('$121.22')).toBeTruthy()
    const web1 = rowOf(region, 'shop-web-1')
    expect(web1.textContent).toContain('$29.87')
    // The volume is shown once, under its instance, and not as its own line.
    const child = web1.nextElementSibling!
    expect(child.textContent).toContain('vol-0a3tweb0000000001')
    expect(child.textContent).toContain('+ $7.25 storage')
    expect(within(region).getAllByText('vol-0a3tweb0000000001')).toHaveLength(1)
    // The total still counts it once: the server's total equals the lines shown.
    const folded = foldVolumes(costs.lines)
    const shown = folded.reduce(
      (n, l) => n + Number(l.allocatedUsd) + l.volumes.reduce((m, v) => m + Number(v.allocatedUsd), 0),
      0,
    )
    expect(shown.toFixed(2)).toBe(Number(costs.costUsd).toFixed(2))
  })

  it('a volume shared by several applications keeps its own line (rule, split, marker)', async () => {
    const SHARED_VOL = appCostsFor('c').lines.find((l) => l.name === 'vol-0a3tweb0000000001')!
    const users = [
      { groupId: SHOP, share: '0.50000' },
      { groupId: BATCH, share: '0.50000' },
    ]
    const lines = appCostsFor('c').lines.map((l) =>
      l.nodeId === SHARED_VOL.nodeId ? { ...l, users, rule: 'even' as const, note: 'split evenly between 2 applications' } : l,
    )
    expect(foldVolumes(lines).some((l) => l.nodeId === SHARED_VOL.nodeId)).toBe(true)
    const { region } = await panel('member', { lines })
    const own = rowOf(region, 'vol-0a3tweb0000000001')
    expect(within(own).getByRole('button', { name: 'Change split for vol-0a3tweb0000000001' })).toBeTruthy()
    expect(rowOf(region, 'shop-web-1').nextElementSibling!.textContent).not.toContain('vol-0a3tweb0000000001')
  })

  it('member without cost shows zero for the period', async () => {
    const { region } = await panel('viewer')
    expect(rowOf(region, 'shop-web-asg').textContent).toContain('No cost in the last 29 days')
  })

  it('shared line shows x of y', async () => {
    const { region } = await panel('viewer')
    expect(rowOf(region, 'shop-alb').textContent).toContain('shared: $10.73 of $21.46')
  })

  it('rule tooltip opens on hover and focus with rule text', async () => {
    const { region, user } = await panel('viewer')
    const how = within(rowOf(region, 'shop-db')).getByRole('button', { name: /Evenly/ })
    const tip = document.getElementById(how.getAttribute('aria-describedby')!)!
    expect(tip.getAttribute('role')).toBe('tooltip')
    expect(tip.textContent).toBe('Split evenly between 2 applications.')
    expect(tip.hidden).toBe(true)
    await user.hover(how)
    expect(tip.hidden).toBe(false)
    await user.unhover(how)
    expect(tip.hidden).toBe(true)
    // Opened by the pointer alone (focus elsewhere), Escape still closes it (WCAG 2.2, 1.4.13).
    await user.hover(how)
    expect(tip.hidden).toBe(false)
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(tip.hidden).toBe(true)
    await user.unhover(how)
    act(() => how.focus())
    expect(tip.hidden).toBe(false)
    // Dismissible without moving focus (WCAG 2.2, 1.4.13).
    fireEvent.keyDown(how, { key: 'Escape' })
    expect(tip.hidden).toBe(true)
    const alb = within(rowOf(region, 'shop-alb')).getByRole('button', { name: /Evenly/ })
    expect(document.getElementById(alb.getAttribute('aria-describedby')!)!.textContent).toBe(
      "Split evenly: couldn't read request counts (no resource role).",
    )
    expect(screen.getByText('rules a1')).toBeTruthy()
  })

  it('rule texts', () => {
    expect(ruleText('alb_requests', 'by requests per target group, 2026-11-01–2026-11-29')).toBe(
      'Split by requests to each target group, 1 Nov to 29 Nov 2026.',
    )
    expect(ruleText('nat_enis', 'estimate: 3 of 4 running network interfaces in subnets that use this NAT gateway')).toMatch(
      /^Estimate: split by running network interfaces in subnets that use this NAT gateway \(3 of 4 here\)\./,
    )
    expect(ruleText('aws_split', 'traffic from AWS split cost data (from 2026-11-03); hours by estimate')).toBe(
      'From AWS split cost data. Traffic from AWS split cost data (from 2026-11-03); hours by estimate.',
    )
    expect(ruleText('custom', 'set by your team')).toBe('Set by your team.')
    expect(ruleText('excluded_low_confidence', 'possible use; not counted in the split')).toBe('Possible use, not counted.')
    expect(ruleText('own', 'only this application')).toBe('Only this application.')
  })

  it('a possible use is shown without money', async () => {
    const lines: CostLine[] = [
      ...appCostsFor('c').lines,
      {
        ...appCostsFor('c').lines.find((l) => l.kind === 'rds_instance')!,
        nodeId: '111122223333:us-east-1:shared-db',
        name: 'shared-db',
        rule: 'excluded_low_confidence',
        note: 'possible use; not counted in the split',
        share: '0.00000',
        allocatedUsd: '0.000000',
        users: [],
      },
    ]
    const { region } = await panel('viewer', { lines })
    const row = rowOf(region, 'shared-db')
    expect(row.textContent).toContain('Possible use, not counted')
    expect(row.textContent).not.toMatch(/\$/)
  })

  it('could not split lines link to split data', async () => {
    const { region } = await panel('viewer', {
      couldNotSplit: ['Container cost per service: could not split (split cost data is off)'],
    })
    expect(region).toBeTruthy()
    expect(screen.getByText('Container cost per service: could not split (split cost data is off)')).toBeTruthy()
    const link = screen.getByRole('link', { name: 'How to get container costs per service' })
    expect(link.getAttribute('href')).toBe('/applications/split-data')
  })

  it('could not split links are hidden while the opt-in is not offered', async () => {
    await panel('viewer', { couldNotSplit: ['Container cost per service: could not split (split cost data is off)'] }, false)
    expect(screen.queryByRole('link', { name: 'How to get container costs per service' })).toBeNull()
  })

  it('split editor requires 100 percent', async () => {
    const { region, user } = await panel('member')
    await user.click(within(rowOf(region, 'shop-alb')).getByRole('button', { name: 'Change split for shop-alb' }))
    const editor = screen.getByRole('group', { name: 'Split shop-alb between applications' })
    const shop = within(editor).getByLabelText('shop-prod (%)')
    const batch = within(editor).getByLabelText('Batch (%)')
    expect((shop as HTMLInputElement).value).toBe('50.00')
    const save = within(editor).getByRole('button', { name: 'Save split' }) as HTMLButtonElement
    expect(save.disabled).toBe(false)
    await user.clear(shop)
    await user.type(shop, '70')
    expect(within(editor).getByText('Total: 120.00%. Must add up to 100%; 20.00% too much.')).toBeTruthy()
    expect(save.disabled).toBe(true)
    await user.clear(batch)
    await user.type(batch, '30')
    expect(within(editor).getByText('Total: 100.00%')).toBeTruthy()
    expect(save.disabled).toBe(false)
  })

  it('a total off 100% is said in words, marks the inputs and points them at the total', async () => {
    const { region, user } = await panel('member')
    await user.click(within(rowOf(region, 'shop-alb')).getByRole('button', { name: 'Change split for shop-alb' }))
    const editor = screen.getByRole('group', { name: 'Split shop-alb between applications' })
    const shop = within(editor).getByRole('textbox', { name: 'shop-prod (%)' })
    const batch = within(editor).getByRole('textbox', { name: 'Batch (%)' })
    expect(shop.getAttribute('aria-invalid')).toBe('false')
    await user.clear(shop)
    await user.type(shop, '47')
    const total = within(editor).getByText('Total: 97.00%. Must add up to 100%; 3.00% left.')
    for (const input of [shop, batch]) {
      expect(input.getAttribute('aria-invalid')).toBe('true')
      expect(input.getAttribute('aria-describedby')?.split(' ')).toContain(total.id)
    }
  })

  it('an empty part is not 0 and blocks saving', async () => {
    const { region, user } = await panel('member')
    await user.click(within(rowOf(region, 'shop-alb')).getByRole('button', { name: 'Change split for shop-alb' }))
    const editor = screen.getByRole('group', { name: 'Split shop-alb between applications' })
    const shop = within(editor).getByRole('textbox', { name: 'shop-prod (%)' })
    const batch = within(editor).getByRole('textbox', { name: 'Batch (%)' })
    await user.clear(shop)
    await user.clear(batch)
    await user.type(batch, '100')
    expect(within(editor).getByText('Enter a percentage from 0 to 100.')).toBeTruthy()
    expect(within(editor).getByText('Total: —. Fix the parts marked above.')).toBeTruthy()
    expect(shop.getAttribute('aria-invalid')).toBe('true')
    expect((within(editor).getByRole('button', { name: 'Save split' }) as HTMLButtonElement).disabled).toBe(true)
  })

  it('more than 2 decimal places is refused', async () => {
    const { region, user } = await panel('member')
    await user.click(within(rowOf(region, 'shop-alb')).getByRole('button', { name: 'Change split for shop-alb' }))
    const editor = screen.getByRole('group', { name: 'Split shop-alb between applications' })
    const shop = within(editor).getByRole('textbox', { name: 'shop-prod (%)' })
    await user.clear(shop)
    await user.type(shop, '50.001')
    expect(within(editor).getByText('Use at most 2 decimal places.')).toBeTruthy()
    expect((within(editor).getByRole('button', { name: 'Save split' }) as HTMLButtonElement).disabled).toBe(true)
  })

  it('a decimal comma is read like a decimal point', async () => {
    const { api, tenantId, connectionId, region, user } = await panel('member')
    const put = vi.spyOn(api, 'putSplit').mockResolvedValue({ nodeId: ALB, version: 1, mode: 'custom', shares: [] })
    await user.click(within(rowOf(region, 'shop-alb')).getByRole('button', { name: 'Change split for shop-alb' }))
    const editor = screen.getByRole('group', { name: 'Split shop-alb between applications' })
    const shop = within(editor).getByRole('textbox', { name: 'shop-prod (%)' })
    expect(shop.getAttribute('inputmode')).toBe('decimal')
    await user.clear(shop)
    await user.type(shop, '66,67')
    await user.clear(within(editor).getByRole('textbox', { name: 'Batch (%)' }))
    await user.type(within(editor).getByRole('textbox', { name: 'Batch (%)' }), '33,33')
    expect(within(editor).getByText('Total: 100.00%')).toBeTruthy()
    await user.click(within(editor).getByRole('button', { name: 'Save split' }))
    expect(put).toHaveBeenCalledWith(tenantId, connectionId, ALB, {
      version: 0,
      mode: 'custom',
      shares: [
        { groupId: SHOP, share: '0.66670' },
        { groupId: BATCH, share: '0.33330' },
      ],
    })
  })

  it('split editor sends version and five decimal shares', async () => {
    const { api, tenantId, connectionId, region, user, get } = await panel('member')
    const put = vi.spyOn(api, 'putSplit').mockResolvedValue({ nodeId: ALB, version: 1, mode: 'custom', shares: [] })
    await user.click(within(rowOf(region, 'shop-alb')).getByRole('button', { name: 'Change split for shop-alb' }))
    const editor = screen.getByRole('group', { name: 'Split shop-alb between applications' })
    await user.clear(within(editor).getByLabelText('shop-prod (%)'))
    await user.type(within(editor).getByLabelText('shop-prod (%)'), '66.67')
    await user.clear(within(editor).getByLabelText('Batch (%)'))
    await user.type(within(editor).getByLabelText('Batch (%)'), '33.33')
    const before = get.mock.calls.length
    await user.click(within(editor).getByRole('button', { name: 'Save split' }))
    expect(put).toHaveBeenCalledWith(tenantId, connectionId, ALB, {
      version: 0,
      mode: 'custom',
      shares: [
        { groupId: SHOP, share: '0.66670' },
        { groupId: BATCH, share: '0.33330' },
      ],
    })
    await waitFor(() => expect(get.mock.calls.length).toBeGreaterThan(before))
    expect(await screen.findByText('Split saved.')).toBeTruthy()
  })

  it('use default rule sends mode rule', async () => {
    const lines = appCostsFor('c').lines.map((l) =>
      l.kind === 'alb' ? { ...l, rule: 'custom' as const, note: 'set by your team', overrideVersion: 3 } : l,
    )
    const { api, tenantId, connectionId, region, user } = await panel('admin', { lines })
    const put = vi.spyOn(api, 'putSplit').mockResolvedValue({ nodeId: ALB, version: 0, mode: 'rule', shares: [] })
    await user.click(within(rowOf(region, 'shop-alb')).getByRole('button', { name: 'Change split for shop-alb' }))
    await user.click(screen.getByRole('button', { name: 'Use the default rule' }))
    expect(put).toHaveBeenCalledWith(tenantId, connectionId, ALB, { version: 3, mode: 'rule' })
  })

  it('after a reset the line keeps its version and offers no reset', async () => {
    // The server keeps the row (mode 'rule') and bumps the version; the line is back on its rule.
    const lines = appCostsFor('c').lines.map((l) => (l.kind === 'alb' ? { ...l, overrideVersion: 4 } : l))
    const { api, region, user } = await panel('admin', { lines })
    const put = vi.spyOn(api, 'putSplit').mockResolvedValue({ nodeId: ALB, version: 5, mode: 'custom', shares: [] })
    await user.click(within(rowOf(region, 'shop-alb')).getByRole('button', { name: 'Change split for shop-alb' }))
    expect(screen.queryByRole('button', { name: 'Use the default rule' })).toBeNull()
    await user.click(screen.getByRole('button', { name: 'Save split' }))
    expect(put.mock.calls[0]![3]).toMatchObject({ version: 4, mode: 'custom' })
  })

  it('409 shows reload, no retry', async () => {
    const { api, region, user, get } = await panel('member')
    const put = vi.spyOn(api, 'putSplit').mockRejectedValue(new ApiError(409, CHANGED))
    await user.click(within(rowOf(region, 'shop-alb')).getByRole('button', { name: 'Change split for shop-alb' }))
    await user.click(screen.getByRole('button', { name: 'Save split' }))
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toContain(CHANGED)
    expect(put).toHaveBeenCalledTimes(1)
    const before = get.mock.calls.length
    await user.click(within(alert).getByRole('button', { name: 'Reload' }))
    await waitFor(() => expect(get.mock.calls.length).toBeGreaterThan(before))
    expect(put).toHaveBeenCalledTimes(1)
  })

  it('out of date override message', async () => {
    const { region } = await panel('member', { overridesOutOfDate: [ALB] })
    expect(within(rowOf(region, 'shop-alb')).getByText(
      "Your split no longer matches the applications using this resource. We're using the default rule until you save a new one.",
    )).toBeTruthy()
  })

  it('viewer sees no change split', async () => {
    const { region } = await panel('viewer')
    expect(within(region).queryByRole('button', { name: /Change split/ })).toBeNull()
  })

  it('only shared lines can be split', async () => {
    const { region } = await panel('admin')
    expect(within(rowOf(region, 'shop-web-1')).queryByRole('button', { name: /Change split/ })).toBeNull()
    expect(within(rowOf(region, 'shop-db')).getByRole('button', { name: 'Change split for shop-db' })).toBeTruthy()
  })

  it('cost table region has unique aria-label', async () => {
    const { region } = await panel('viewer')
    expect(region.getAttribute('tabindex')).toBe('0')
    expect(region.className).toContain('overflow-x-auto')
    expect(screen.getAllByRole('region', { name: 'Costs of shop-prod' })).toHaveLength(1)
  })

  it('dark mode token classes only', async () => {
    document.documentElement.dataset.theme = 'dark'
    const { region } = await panel('member', { couldNotSplit: ['x: traffic split is an estimate (no AWS cost allocation policy)'] })
    const card = region.closest('section')!
    const classes = [...card.querySelectorAll('[class]')].flatMap((e) => e.getAttribute('class')!.split(/\s+/))
    expect(classes.filter((c) => /^(bg|text|border)-(white|black|gray|slate|zinc|neutral|red|green|blue|amber|yellow)(-|$)/.test(c))).toEqual([])
    expect(classes.some((c) => c.startsWith('dark:'))).toBe(false)
  })
})
