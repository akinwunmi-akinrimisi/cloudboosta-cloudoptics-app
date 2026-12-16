import { cleanup, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { SplitData } from '../../api/costmap'
import { ApiError } from '../../api/types'
import { CREATE_POLICY, ASSOCIATE_POLICY } from './SplitData'
import { open, workspace } from './testing'

// The AWS split cost data opt-in (ADR-023 founder Q5, stage 3 Task 11): three guided steps the
// customer does in AWS (Cloudoptics never changes the setting, the export or a NAT gateway),
// shown only while the API offers it.

beforeEach(() => {
  localStorage.clear()
  sessionStorage.clear()
})
afterEach(() => {
  cleanup()
  delete document.documentElement.dataset.theme
  vi.restoreAllMocks()
})

const STACK_URL =
  'https://us-east-1.console.aws.amazon.com/cloudformation/home?region=us-east-1#/stacks/update/template?stackId=cloudoptics-access&templateURL=x'

async function page(role: 'admin' | 'member' | 'viewer', over: Partial<SplitData> = {}, ownExport = false) {
  const ws = await workspace(role)
  const status: SplitData = {
    connectionId: ws.connectionId,
    offer: true,
    state: 'off',
    natTemplateUrl: 'https://cloudoptics.example/cfn/nat-cost-allocation.yaml',
    ...(role === 'admin' ? { stackUpdateUrl: STACK_URL, stackVersion: '2.1.0', needsTemplate: true } : {}),
    ...over,
  }
  const get = vi.spyOn(ws.api, 'getSplitData').mockResolvedValue([status])
  if (ownExport) {
    const conns = await ws.api.listConnections(ws.tenantId)
    vi.spyOn(ws.api, 'listConnections').mockResolvedValue(conns.map((c) => ({ ...c, createCurExport: false })))
  }
  const view = open(ws.api, '/applications/split-data')
  await screen.findByRole('heading', { level: 1, name: 'Container and NAT gateway costs from AWS (optional)' })
  await screen.findByText(status.offer ? /^Step 1\./ : 'Coming soon.')
  return { ...ws, ...view, get, status }
}

describe('Split cost data', () => {
  it('hidden behind offer flag', async () => {
    await page('admin', { offer: false })
    expect(await screen.findByText('Coming soon.')).toBeTruthy()
    expect(screen.queryByRole('heading', { name: /Step 1/ })).toBeNull()
    expect(screen.queryByRole('link', { name: /Open the stack update page/ })).toBeNull()
  })

  it('shows three steps with management account wording', async () => {
    await page('member')
    expect(await screen.findByRole('heading', { name: 'Step 1. In AWS, in your management account' })).toBeTruthy()
    expect(screen.getByRole('heading', { name: 'Step 2. Update the Cloudoptics stack' })).toBeTruthy()
    expect(screen.getByRole('heading', { name: 'Step 3 (optional). NAT gateways' })).toBeTruthy()
    expect(screen.getByText(/Cloudoptics never changes it for you\./)).toBeTruthy()
    expect(screen.getByText(/AWS starts from the current month; earlier days keep our estimate\./)).toBeTruthy()
    expect(screen.getByText(/Open Billing and Cost Management > Cost Management preferences\./)).toBeTruthy()
    const console = screen.getByRole('link', { name: /Open Cost Management preferences/ })
    expect(console.getAttribute('href')).toBe('https://console.aws.amazon.com/costmanagement/')
    expect(screen.getByText("We'll know it worked when the lines appear (up to 24 hours).")).toBeTruthy()
  })

  it('stack update link and template version prompt for admins only', async () => {
    await page('admin')
    expect(await screen.findByText('Update to version 2.2.0 first.')).toBeTruthy()
    const link = screen.getByRole('link', { name: /Open the stack update page/ })
    expect(link.getAttribute('href')).toBe(STACK_URL)
    expect(screen.getByText(/Set IncludeSplitCostAllocationData to true/)).toBeTruthy()
    cleanup()
    vi.restoreAllMocks()
    localStorage.clear()
    await page('member')
    expect(screen.queryByRole('link', { name: /Open the stack update page/ })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Check now' })).toBeNull()
    expect(screen.getByText('A workspace admin does this step.')).toBeTruthy()
  })

  it('a stack link that does not point at AWS is not shown', async () => {
    await page('admin', { stackUpdateUrl: 'https://evil.example/aws' })
    expect(screen.queryByRole('link', { name: /Open the stack update page/ })).toBeNull()
  })

  it('check now calls the route and shows result', async () => {
    const { api, tenantId, connectionId, user, status } = await page('admin', { needsTemplate: false, stackVersion: '2.2.0' })
    const check = vi
      .spyOn(api, 'checkSplitData')
      .mockResolvedValueOnce({ ...status, export: 'on', state: 'waiting' })
      .mockResolvedValueOnce({ ...status, export: 'off' })
      .mockResolvedValueOnce({ ...status, export: 'unknown', state: 'unknown' })
      .mockRejectedValueOnce(new ApiError(429, 'This account was checked a moment ago. Try again in 540 seconds.'))
    const button = screen.getByRole('button', { name: 'Check now' })
    await user.click(button)
    expect(check).toHaveBeenCalledWith(tenantId, connectionId)
    expect(await screen.findByText('Your export includes split cost data.')).toBeTruthy()
    await user.click(button)
    expect(await screen.findByText('Not yet: your export does not include split cost data.')).toBeTruthy()
    await user.click(button)
    expect(await screen.findByText("We couldn't check. Try again later.")).toBeTruthy()
    await user.click(button)
    expect(await screen.findByText('This account was checked a moment ago. Try again in 540 seconds.')).toBeTruthy()
  })

  it('own export variant', async () => {
    await page('admin', {}, true)
    expect(
      await screen.findByText(
        'Edit your CUR 2.0 export in Data Exports and select Split cost allocation data and Include resource IDs.',
      ),
    ).toBeTruthy()
    expect(screen.queryByRole('link', { name: /Open the stack update page/ })).toBeNull()
  })

  it('cli snippet is copyable and matches the documented commands', async () => {
    const { user } = await page('member')
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
    const nat = screen.getByRole('region', { name: 'Commands for NAT gateways' })
    expect(nat.textContent).toContain(CREATE_POLICY)
    expect(nat.textContent).toContain(ASSOCIATE_POLICY)
    // The documented form (Amazon VPC user guide, "Allocate NAT gateway costs").
    expect(CREATE_POLICY).toContain('aws ec2 create-networking-flex-cost-allocation-policy')
    expect(CREATE_POLICY).toContain('--network-resource-type natgw')
    expect(CREATE_POLICY).toContain(`'{"ReportingGranularity":["eni"],"Dimensions":["data-transfer","data-processing"]}'`)
    expect(CREATE_POLICY).toContain('--show-back-enabled')
    expect(ASSOCIATE_POLICY).toContain('aws ec2 associate-networking-flex-cost-allocation-policy')
    expect(ASSOCIATE_POLICY).toContain('--fca-policy-id')
    expect(ASSOCIATE_POLICY).toContain('--network-resource-ids')
    await user.click(within(nat).getByRole('button', { name: 'Copy the commands' }))
    expect(writeText).toHaveBeenCalledWith(`${CREATE_POLICY}\n\n${ASSOCIATE_POLICY}`)
    expect(await within(nat).findByText('Copied.')).toBeTruthy()
    const template = screen.getByRole('link', { name: 'Open the NAT gateway template (YAML)' })
    expect(template.getAttribute('href')).toBe('https://cloudoptics.example/cfn/nat-cost-allocation.yaml')
    expect(screen.getByText('Without this, NAT costs stay our estimate.')).toBeTruthy()
    expect(screen.getByText(/shared VPC/)).toBeTruthy()
  })

  it('waiting shows the hint for when nothing arrives', async () => {
    await page('viewer', { state: 'waiting', export: 'on' })
    expect(await screen.findByText(/Waiting for the first lines; this can take 24 hours\./)).toBeTruthy()
    expect(
      screen.getByText(
        'No split lines after 48 hours? Check step 1 is saved in the management account, and that you run ECS or EKS on EC2.',
      ),
    ).toBeTruthy()
  })

  it('on state shows since dates', async () => {
    await page('viewer', { state: 'on', export: 'on', containersSince: '2026-12-01', networkingSince: '2026-12-03' })
    expect(await screen.findByText('Containers split since 1 Dec 2026; NAT traffic since 3 Dec 2026.')).toBeTruthy()
    expect(screen.getByText('To turn it off, set the parameter back to false. We go back to our estimates on the next update.')).toBeTruthy()
  })

  it('with several connections, each one heads its own status and steps', async () => {
    const ws = await workspace('member')
    const one: SplitData = {
      connectionId: ws.connectionId,
      offer: true,
      state: 'off',
      natTemplateUrl: 'https://cloudoptics.example/cfn/nat-cost-allocation.yaml',
    }
    const other = { ...one, connectionId: '00000000-0000-4000-8000-0000000000c2' }
    vi.spyOn(ws.api, 'getSplitData').mockResolvedValue([one, other])
    open(ws.api, '/applications/split-data')
    await screen.findAllByText(/^Step 1\./)
    const h2 = screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent)
    expect(h2).toHaveLength(2)
    expect(h2.some((t) => /^Status|^Step/.test(t ?? ''))).toBe(false)
    expect(screen.getAllByRole('heading', { level: 3, name: 'Step 1. In AWS, in your management account' })).toHaveLength(2)
    expect(screen.getAllByRole('heading', { level: 3, name: /^Status for / })).toHaveLength(2)
  })

  it('no FinOps or showback words', async () => {
    await page('admin', { state: 'waiting' })
    const text = document.body.textContent!.toLowerCase()
    for (const word of ['finops', 'showback', 'allocation key', 'anomaly']) expect(text).not.toContain(word)
  })

  it('320px layout', async () => {
    window.innerWidth = 320
    await page('admin')
    const main = screen.getByRole('heading', { level: 1 }).closest('div')!
    const classes = [...main.querySelectorAll('[class]')].flatMap((e) => e.getAttribute('class')!.split(/\s+/))
    // Grids start with one column; code blocks scroll in their own region instead of the page.
    for (const c of classes.filter((c) => c.startsWith('grid-cols-'))) expect(c).toBe('grid-cols-1')
    expect(screen.getByRole('region', { name: 'Commands for NAT gateways' }).className).toContain('overflow-x-auto')
  })

  it('dark mode', async () => {
    document.documentElement.dataset.theme = 'dark'
    await page('admin', { state: 'unknown' })
    const main = screen.getByRole('heading', { level: 1 }).closest('div')!
    const classes = [...main.querySelectorAll('[class]')].flatMap((e) => e.getAttribute('class')!.split(/\s+/))
    expect(classes.filter((c) => /^(bg|text|border)-(white|black|gray|slate|zinc|neutral|red|green|blue|amber|yellow)(-|$)/.test(c))).toEqual([])
    expect(classes.some((c) => c.startsWith('dark:'))).toBe(false)
    expect(screen.getByText("We couldn't check your export. Try again later.")).toBeTruthy()
  })
})
