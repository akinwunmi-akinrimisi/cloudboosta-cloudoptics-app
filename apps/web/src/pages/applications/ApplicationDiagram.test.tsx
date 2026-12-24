// ADR-023 screen 5: the application diagram page (cost map stage 4 Task 7).
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import ELK from 'elkjs/lib/elk.bundled.js'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import capture from '../../api/__fixtures__/costmap-diagram.json'
import neutralCapture from '../../api/__fixtures__/costmap-diagram-neutral.json'
import type { Diagram, DiagramNode } from '../../api/costmap'
import type { ViewCurrency } from '../../lib/currency'
import { clearLayoutCache, type ElkLike } from '../../diagram/layout'
import { inCurrency, usd } from '../../diagram/testing'
import { addDec, decText, parseDec } from '../../lib/decimal'
import { CONNECTION, detailFor, listFor, open, workspace } from './testing'

// The app lays out in a worker; jsdom has none, so these tests use ELK's bundled build.
const elkFactory = vi.hoisted(() => ({ make: null as null | (() => ElkLike) }))
vi.mock('../../diagram/layout', async (original) => {
  const real = await original<typeof import('../../diagram/layout')>()
  return { ...real, createElk: () => elkFactory.make!() }
})
const terminated = { count: 0 }
function bundledElk(): ElkLike {
  const elk = new ELK()
  return { layout: (g) => elk.layout(g), terminateWorker: () => void (terminated.count += 1) }
}

const GROUP_ID = '00000000-0000-4000-8000-000000000002'

function diagramFor(connectionId: string, over: Partial<Diagram> = {}, base: unknown = capture): Diagram {
  const raw = JSON.stringify(base).replaceAll(CONNECTION, connectionId)
  return { ...(JSON.parse(raw) as Diagram), ...over }
}

async function viewing(
  over: Partial<Diagram> = {},
  path = `/applications/${GROUP_ID}/diagram`,
  base: unknown = capture,
  currency: ViewCurrency = 'USD',
) {
  const ws = await workspace('viewer', currency)
  const d = diagramFor(ws.connectionId, over, base)
  const get = vi.spyOn(ws.api, 'getApplicationDiagram').mockResolvedValue(d)
  const opened = open(ws.api, path)
  await screen.findByRole('heading', { level: 1, name: 'shop-prod' })
  return { ...ws, d, get, ...opened }
}

beforeEach(() => {
  localStorage.clear()
  sessionStorage.clear()
  clearLayoutCache()
  terminated.count = 0
  elkFactory.make = bundledElk
})
afterEach(() => {
  cleanup()
  delete document.documentElement.dataset.theme
  vi.restoreAllMocks()
})

describe('Application diagram', () => {
  it('types match captured server JSON', () => {
    // The captures are written by the API's tests (test_costmap_diagram_routes.py).
    const keys = Object.keys(capture).sort()
    expect(keys).toEqual(
      [
        'boxes', 'connectionId', 'costState', 'couldntSee', 'diagramVersion', 'edges', 'fx', 'fxMissing', 'groupId',
        'iconSet', 'icons', 'name', 'nodes', 'notDrawnUsd', 'notTiedBreakdown', 'notTiedUsd', 'period', 'roundingUsd',
        'snapshotAt', 'snapshotId', 'status', 'totalUsd', 'truncated', 'totalShown', 'notDrawnShown', 'roundingShown',
        'notTiedShown', 'sharedShown', 'boxShown',
      ].sort(),
    )
    expect(Object.keys(neutralCapture).sort()).toEqual(keys)
    const node: Record<keyof DiagramNode, true> = {
      nodeId: true, kind: true, label: true, shortId: true, boxId: true, role: true, shared: true, possible: true,
      spansAzs: true, asg: true, standbyAz: true, nodeCostUsd: true, allocatedUsd: true, share: true, rule: true,
      note: true, source: true, nodeCostShown: true, allocatedShown: true,
    }
    for (const n of capture.nodes) expect(Object.keys(n).sort()).toEqual(Object.keys(node).sort())
    const d: Diagram = capture as Diagram
    expect(d.diagramVersion).toBe('d2')
  })

  it('shows the total, period, shared part and the diagram', async () => {
    const { get, tenantId } = await viewing()
    expect(get).toHaveBeenCalledWith(tenantId, GROUP_ID)
    expect(screen.getByText(/Last 29 complete days \(1 Nov to 29 Nov 2026\)/)).toBeTruthy()
    expect(screen.getByText('Total $121.22, of which shared $33.93')).toBeTruthy()
    expect(screen.getByText('Data transfer not tied to a resource across this account: $11.60 (not in this total)')).toBeTruthy()
    const region = await screen.findByRole('region', { name: 'Diagram of shop-prod' })
    expect(await within(region).findAllByRole('button')).toHaveLength(7)
    expect(screen.getByRole('link', { name: 'Back to shop-prod' }).getAttribute('href')).toBe(`/applications/${GROUP_ID}`)
    expect(screen.getByRole('heading', { name: "What we couldn't see" })).toBeTruthy()
    expect(screen.getByText(/AWS Architecture Icons ©/)).toBeTruthy()
  })

  it('diagram view shows every part, so the parts on screen add up to the total', async () => {
    // S35: badges + not drawn + rounding = the total, in the diagram view itself.
    await viewing({
      totalUsd: '130.230000',
      notDrawnUsd: '9.000000',
      roundingUsd: '0.010000',
      totalShown: usd('130.23'),
      notDrawnShown: usd('9.00'),
      roundingShown: usd('0.01'),
    })
    const region = await screen.findByRole('region', { name: 'Diagram of shop-prod' })
    await within(region).findAllByRole('button', { name: /^shop-/ })
    expect(screen.getByText('Total $130.23, of which shared $33.93')).toBeTruthy()
    expect(screen.getByText('Other resources in this application (not drawn): $9.00')).toBeTruthy()
    expect(screen.getByText('Rounding: $0.01')).toBeTruthy()
    const cents = (t: string) => Math.round(Number(t.replace(/[^0-9.]/g, '')) * 100)
    // Each resource's visible badge: its amount, or "shared: X of Y" where X is its part.
    const badges = [...region.querySelectorAll('[data-node]')].map(
      (n) => /\$[\d,.]+/.exec(n.nextElementSibling?.textContent ?? '')![0],
    )
    expect(badges.length).toBe(capture.nodes.length)
    expect(badges.reduce((n, t) => n + cents(t), 0) + 900 + 1).toBe(13023)
  })

  it('CUR-AC3 a rounding part that shows only in naira is shown to a naira viewer, and the naira parts add up', async () => {
    // 0.0004 USD is $0.00 but about 64 kobo: the server shares the naira out with the total and
    // sends the rounding part as ₦0.64, so the line appears; the page lays it out as sent.
    const fx = { basis: 'official', currency: 'NGN', estimated: false, rate: '1612.37' } as Diagram['fx']
    const naira = inCurrency(capture as Diagram, 'NGN', '1612.370000')
    const roundingShown = { ...naira.totalShown!, amount: '0.64' }
    const parts = naira.nodes.flatMap((n) => (n.allocatedShown ? [n.allocatedShown.amount] : []))
    const sum = [...parts, '0.64'].reduce((a, t) => addDec(a, parseDec(t)), parseDec('0'))
    const totalShown = { ...naira.totalShown!, amount: decText(sum) }
    await viewing(
      { ...naira, fx, totalUsd: '121.220400', roundingUsd: '0.000400', roundingShown, totalShown },
      undefined,
      undefined,
      'NGN',
    )
    const region = await screen.findByRole('region', { name: 'Diagram of shop-prod' })
    await within(region).findAllByRole('button', { name: /^shop-/ })
    const rounding = screen.getByText(/^Rounding: /).textContent!
    expect(rounding).toBe('Rounding: ₦0.64')
    const kobo = (t: string) => Math.round(Number(/₦([\d,.]+)/.exec(t)![1]!.replaceAll(',', '')) * 100)
    const total = screen.getByText(/^Total /).textContent!
    const badges = [...region.querySelectorAll('[data-node]')].map((n) => kobo(n.nextElementSibling!.textContent!))
    expect(badges.reduce((n, k) => n + k, 0) + kobo(rounding)).toBe(kobo(total))
  })

  it('a part that shows no money is left out everywhere', async () => {
    await viewing()
    await screen.findAllByRole('button', { name: /^shop-/ })
    expect(screen.queryByText(/^Other resources in this application \(not drawn\)/)).toBeNull()
    expect(screen.queryByText(/^Rounding/)).toBeNull()
  })

  it('switches to the table and keeps the choice in the address', async () => {
    const { user, router } = await viewing()
    await screen.findByRole('region', { name: 'Diagram of shop-prod' })
    await user.click(screen.getByRole('radio', { name: 'Table' }))
    expect(await screen.findByRole('table', { name: 'Resources in shop-prod' })).toBeTruthy()
    expect(router.state.location.search).toEqual({ view: 'table' })
    expect(screen.queryByRole('region', { name: 'Diagram of shop-prod' })).toBeNull()
    cleanup()
    localStorage.clear()
    await viewing({}, `/applications/${GROUP_ID}/diagram?view=table`)
    expect(screen.getByRole('table', { name: 'Links in shop-prod' })).toBeTruthy()
    expect((screen.getByRole('radio', { name: 'Table' }) as HTMLInputElement).checked).toBe(true)
  })

  it('enter opens node detail and escape returns focus', async () => {
    await viewing()
    const nat = await screen.findByRole('button', { name: /^shop-nat-a/ })
    nat.focus()
    fireEvent.keyDown(nat, { key: 'Enter' })
    const detail = await screen.findByRole('dialog', { name: 'shop-nat-a' })
    expect(within(detail).getByText('NAT gateway')).toBeTruthy()
    expect(within(detail).getByText('$45.82')).toBeTruthy()
    expect(within(detail).getByText('Only this application.')).toBeTruthy()
    expect(within(detail).getByText('Private subnet · shop-private-a routes to it (through a route table)')).toBeTruthy()
    expect(detail.contains(document.activeElement)).toBe(true)
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(document.activeElement).toBe(nat)
  })

  it('zoom buttons change the drawing size without dragging', async () => {
    const { user } = await viewing()
    const region = await screen.findByRole('region', { name: 'Diagram of shop-prod' })
    const svg = await waitFor(() => region.querySelector('svg[role="group"]') as SVGSVGElement)
    const before = Number(svg.getAttribute('width'))
    await user.click(screen.getByRole('button', { name: 'Zoom in' }))
    expect(Number(svg.getAttribute('width'))).toBeGreaterThan(before)
    await user.click(screen.getByRole('button', { name: 'Zoom out' }))
    await user.click(screen.getByRole('button', { name: 'Actual size' }))
    expect(Number(svg.getAttribute('width'))).toBeCloseTo(before)
  })

  it('pending shows updating and no badges', async () => {
    await viewing({
      costState: 'pending',
      totalUsd: null,
      notDrawnUsd: null,
      roundingUsd: null,
      notTiedUsd: null,
      period: null,
      nodes: (capture.nodes as DiagramNode[]).map((n) => ({ ...n, allocatedUsd: null, nodeCostUsd: null, share: null, rule: null })),
    })
    expect(screen.getByText('Updating costs… usually a few minutes')).toBeTruthy()
    const region = await screen.findByRole('region', { name: 'Diagram of shop-prod' })
    await within(region).findAllByRole('button')
    expect(region.textContent).not.toMatch(/\$/)
    expect(screen.queryByText(/^Total /)).toBeNull()
  })

  it('says when no bill has arrived yet', async () => {
    await viewing({ costState: 'no_bills', totalUsd: null, notDrawnUsd: null, roundingUsd: null, period: null })
    expect(screen.getByText('Costs appear after your first bill export arrives.')).toBeTruthy()
  })

  it('over 300 resources shows the table and says why', async () => {
    const make = vi.fn(bundledElk)
    elkFactory.make = make
    const base = capture.nodes[0] as DiagramNode
    const nodes = Array.from({ length: 301 }, (_, i) => ({ ...base, nodeId: `n${i}`, label: `n${i}`, shortId: `n${i}` }))
    await viewing({ nodes, edges: [] })
    expect(
      await screen.findByText('This application has 301 resources, too many to draw well. Use the table.'),
    ).toBeTruthy()
    expect(screen.getByRole('table', { name: 'Resources in shop-prod' })).toBeTruthy()
    expect(screen.queryByRole('region', { name: 'Diagram of shop-prod' })).toBeNull()
    // No worker is even started.
    expect(make).not.toHaveBeenCalled()
  })

  it('layout failure shows the table and says why', async () => {
    elkFactory.make = () => ({ layout: () => Promise.reject(new Error('blocked')), terminateWorker: () => void (terminated.count += 1) })
    await viewing()
    expect(
      await screen.findByText("We couldn't draw this diagram. The table has the same information."),
    ).toBeTruthy()
    expect(screen.getByRole('table', { name: 'Resources in shop-prod' })).toBeTruthy()
    expect(terminated.count).toBeGreaterThan(0)
  })

  it('exports download the drawing as svg, png and draw.io', async () => {
    const { user } = await viewing()
    await screen.findAllByRole('button', { name: /^shop-/ })
    const exports = screen.getByRole('group', { name: 'Export' })
    const names: string[] = []
    const blobs: Blob[] = []
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      names.push(this.download)
    })
    Object.assign(URL, {
      createObjectURL: vi.fn((b: Blob) => (blobs.push(b), `blob:${location.origin}/x`)),
      revokeObjectURL: vi.fn(),
    })
    await user.click(within(exports).getByRole('button', { name: 'draw.io (.drawio)' }))
    await waitFor(() => expect(names).toEqual(['shop-prod.drawio']))
    expect(blobs[0]!.type).toBe('application/vnd.jgraph.mxfile')
    for (const b of within(exports).getAllByRole('button')) expect(b.hasAttribute('disabled')).toBe(false)
  })

  it('layout failure disables exports and says why', async () => {
    elkFactory.make = () => ({ layout: () => Promise.reject(new Error('blocked')), terminateWorker: () => {} })
    await viewing()
    await screen.findByText("We couldn't draw this diagram. The table has the same information.")
    const exports = screen.getByRole('group', { name: 'Export' })
    const reason = 'Exports need the drawing, and this diagram could not be drawn.'
    expect(within(exports).getByText(reason)).toBeTruthy()
    for (const b of within(exports).getAllByRole('button')) {
      expect(b.hasAttribute('disabled')).toBe(true)
      expect(b.getAttribute('aria-describedby')).toBeTruthy()
      expect(document.getElementById(b.getAttribute('aria-describedby')!)!.textContent).toBe(reason)
    }
  })

  it('exports wait while costs are updating', async () => {
    await viewing({
      costState: 'pending',
      totalUsd: null,
      notDrawnUsd: null,
      roundingUsd: null,
      period: null,
      nodes: (capture.nodes as DiagramNode[]).map((n) => ({ ...n, allocatedUsd: null, nodeCostUsd: null, share: null, rule: null })),
    })
    const exports = screen.getByRole('group', { name: 'Export' })
    expect(within(exports).getByText('Exports are available once costs are updated.')).toBeTruthy()
    for (const b of within(exports).getAllByRole('button')) expect(b.hasAttribute('disabled')).toBe(true)
    // Still disabled once drawn (and the layout finishes inside this test, not the next one).
    await screen.findAllByRole('button', { name: /^shop-/ })
    for (const b of within(exports).getAllByRole('button')) expect(b.hasAttribute('disabled')).toBe(true)
  })

  it('stops the worker when the page closes', async () => {
    await viewing()
    await screen.findAllByRole('button', { name: /^shop-/ })
    const before = terminated.count
    cleanup()
    expect(terminated.count).toBe(before + 1)
  })

  it('neutral mode references no aws icon', async () => {
    await viewing({}, undefined, neutralCapture)
    const region = await screen.findByRole('region', { name: 'Diagram of shop-prod' })
    await within(region).findAllByRole('button')
    expect(document.body.innerHTML).not.toContain('aws-icons/')
    expect(screen.queryByText(/AWS Architecture Icons ©/)).toBeNull()
  })

  it('dark theme uses tokens and dark icon variants', async () => {
    // The theme is set before the page loads, as a person who chose dark mode would have it.
    localStorage.setItem('cloudoptics.theme', 'dark')
    document.documentElement.dataset.theme = 'dark'
    await viewing()
    const region = await screen.findByRole('region', { name: 'Diagram of shop-prod' })
    await within(region).findAllByRole('button')
    const hrefs = [...region.querySelectorAll('image')].map((i) => i.getAttribute('href'))
    expect(hrefs).toContain('/aws-icons/2026-07-31/AWS-Cloud_32_Dark.svg')
    expect(region.querySelector('[data-box="cloud"] > rect')?.getAttribute('stroke')).toBe('var(--border-strong)')
  })

  it('copy has no FinOps or topology words', async () => {
    await viewing()
    await screen.findByRole('region', { name: 'Diagram of shop-prod' })
    const text = document.body.textContent ?? ''
    for (const word of [/finops/i, /topology/i, /allocation key/i, /showback/i]) expect(text).not.toMatch(word)
  })
})

describe('links to the diagram', () => {
  it('review screen links to the diagram and uses the shared panel', async () => {
    const ws = await workspace('viewer')
    const g = detailFor(ws.connectionId)
    vi.spyOn(ws.api, 'listApplications').mockResolvedValue(listFor(ws.connectionId))
    vi.spyOn(ws.api, 'getApplication').mockResolvedValue(g)
    open(ws.api, `/applications/${g.id}`)
    await screen.findByRole('heading', { level: 1, name: g.name })
    expect(screen.getByRole('link', { name: 'View diagram' }).getAttribute('href')).toBe(`/applications/${g.id}/diagram`)
    const list = screen.getByRole('list', { name: `What we couldn't see for ${g.name}` })
    expect(list.closest('[data-couldnt-see]')).toBeTruthy()
  })

  it('the list has a diagram link per confirmed or suggested application', async () => {
    const ws = await workspace('viewer')
    const list = listFor(ws.connectionId)
    vi.spyOn(ws.api, 'listApplications').mockResolvedValue(list)
    open(ws.api, '/applications')
    const review = await screen.findByRole('list', { name: 'Groups to review' })
    const confirmed = screen.getByRole('list', { name: 'Confirmed applications' })
    const links = [...within(review).getAllByRole('link'), ...within(confirmed).getAllByRole('link')]
    const diagramLinks = links.filter((a) => a.textContent?.startsWith('Diagram'))
    const groups = list[0]!.groups.filter((g) => !g.shared && (g.status === 'confirmed' || g.status === 'suggested'))
    expect(diagramLinks.map((a) => a.textContent).sort()).toEqual(groups.map((g) => `Diagram of ${g.name}`).sort())
    for (const g of groups) {
      expect(diagramLinks.find((a) => a.textContent === `Diagram of ${g.name}`)!.getAttribute('href')).toBe(`/applications/${g.id}/diagram`)
    }
    // Shared and rejected groups have no diagram link.
    expect(within(screen.getByRole('list', { name: 'Shared groups' })).queryAllByText(/^Diagram/)).toHaveLength(0)
  })
})
