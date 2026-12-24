/// <reference types="node" />
// The SVG renderer (ADR-023 §7, standard S34): AWS group conventions, costs on the drawing,
// meaning never by colour alone, one tab stop with roving focus, and neutral glyphs (Q6).
import { readFileSync } from 'node:fs'
import { join } from 'node:path'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import ELK from 'elkjs/lib/elk.bundled.js'

import capture from '../api/__fixtures__/costmap-diagram.json'
import neutralCapture from '../api/__fixtures__/costmap-diagram-neutral.json'
import type { Diagram } from '../api/costmap'
import { diagramAmounts } from './amounts'
import { AWS_GROUP } from './awsColours'
import { DiagramSvg } from './DiagramSvg'
import { NODE } from './elkGraph'
import { ATTRIBUTION } from './icons'
import { Legend } from './Legend'
import { layoutDiagram } from './layout'
import { tableOrder } from './model'
import { inCurrency, showFor } from './testing'
import type { Layout } from './types'

const three = capture as Diagram
const neutral = neutralCapture as Diagram

async function layoutOf(d: Diagram): Promise<Layout> {
  const elk = new ELK()
  const r = await layoutDiagram(d, { layout: (g) => elk.layout(g), terminateWorker: () => {} })
  if (!r.ok) throw new Error(r.reason)
  return r.layout
}

async function draw(d: Diagram = three, over: Partial<Parameters<typeof DiagramSvg>[0]> = {}) {
  const layout = await layoutOf(d)
  const onOpenNode = vi.fn()
  const view = render(
    <DiagramSvg
      diagram={d}
      layout={layout}
      amounts={diagramAmounts(d, showFor('USD'))}
      show={showFor('USD')}
      theme="light"
      mode="screen"
      onOpenNode={onOpenNode}
      {...over}
    />,
  )
  return { ...view, onOpenNode, layout }
}

const nodeEl = (container: HTMLElement, label: string) => {
  const n = three.nodes.find((x) => x.label === label)!
  return container.querySelector(`[data-node="${CSS.escape(n.nodeId)}"]`) as SVGGElement
}

/** The text drawn under a resource (beside its button, hidden from assistive technology). */
const shown = (node: SVGGElement) => node.nextElementSibling!.textContent

afterEach(() => {
  cleanup()
  delete document.documentElement.dataset.theme
})

describe('DiagramSvg', () => {
  it('svg has title desc and node names with cost', async () => {
    const { container } = await draw()
    const svg = container.querySelector('svg[role="group"]')!
    expect(svg.querySelector('title')?.textContent).toBe('Diagram of shop-prod')
    expect(svg.querySelector('desc')?.textContent).toBe(
      '7 resources in 1 Availability Zone. Total $121.22. The table view has the same information.',
    )
    expect(svg.getAttribute('aria-labelledby')).toBeTruthy()
    const nat = screen.getByRole('button', { name: /^shop-nat-a/ })
    expect(nat.getAttribute('aria-label')).toBe(
      'shop-nat-a, NAT gateway, us-east-1 › shop-prod-vpc › us-east-1a › Public subnet · shop-public-a, $45.82',
    )
    // Edges are decoration here: the links table lists them.
    expect(container.querySelector('[data-edges]')?.getAttribute('aria-hidden')).toBe('true')
  })

  it('boxes nest as the containment tree', async () => {
    const { container } = await draw()
    for (const b of three.boxes) {
      const el = container.querySelector(`[data-box="${CSS.escape(b.boxId)}"]`)!
      expect(el.getAttribute('role')).toBe('group')
      const parent = el.parentElement!.closest('[data-box]')
      expect(parent?.getAttribute('data-box') ?? null).toBe(b.parent)
    }
    for (const n of three.nodes) {
      const el = container.querySelector(`[data-node="${CSS.escape(n.nodeId)}"]`)!
      expect(el.closest('[data-box]')!.getAttribute('data-box')).toBe(n.boxId)
    }
    // Box totals are on the box: the AZ's is the sum of what is drawn inside it.
    const az = container.querySelector('[data-box="az:111122223333:us-east-1:vpc-0a3t00000000000001:us-east-1a"]')!
    expect(az.getAttribute('aria-label')).toBe('us-east-1a, $106.14')
  })

  it('a box total sits on its own row under the box name, so it can never cover it', async () => {
    const naira = inCurrency(three, 'NGN', '1612.37')
    const { container } = await draw(naira, { amounts: diagramAmounts(naira, showFor('NGN')), show: showFor('NGN') })
    let seen = 0
    for (const box of container.querySelectorAll('[data-box]')) {
      const [name, total] = [...box.querySelectorAll(':scope > text')]
      if (!total) continue
      seen += 1
      const rect = box.querySelector(':scope > rect')!
      const y = (e: Element, a: string) => Number(e.getAttribute(a))
      // A row of its own (12 px name, 11 px total), and still inside the box's top padding (44).
      expect(y(total, 'y') - y(name!, 'y')).toBeGreaterThanOrEqual(16)
      expect(y(total, 'y') - y(rect, 'y')).toBeLessThanOrEqual(41)
      expect(total.getAttribute('text-anchor')).toBe('end')
      expect(y(total, 'x')).toBe(y(rect, 'x') + y(rect, 'width') - 8)
    }
    expect(seen).toBeGreaterThan(3)
  })

  it('group labels use ink not aws colours', async () => {
    const { container } = await draw()
    const aws = new Set(Object.values(AWS_GROUP).map((g) => g.stroke.toLowerCase()))
    for (const t of container.querySelectorAll('[data-box] > text')) {
      expect(t.getAttribute('fill')).toBe('var(--text-primary)')
      expect(aws.has((t.getAttribute('fill') ?? '').toLowerCase())).toBe(false)
    }
    // The AWS colour is on the outline: Region dashed teal, VPC solid purple.
    const region = container.querySelector('[data-box="region:111122223333:us-east-1"] > rect')!
    expect(region.getAttribute('stroke')).toBe(AWS_GROUP.region.stroke)
    expect(region.getAttribute('stroke-dasharray')).toBeTruthy()
    const vpc = container.querySelector('[data-box="vpc:111122223333:us-east-1:vpc-0a3t00000000000001"] > rect')!
    expect(vpc.getAttribute('stroke')).toBe(AWS_GROUP.vpc.stroke)
    expect(vpc.getAttribute('stroke-dasharray')).toBeNull()
  })

  it('shared node has dashed outline and shared x of y text', async () => {
    const { container } = await draw()
    const db = nodeEl(container, 'shop-db')
    expect(db.querySelector('[data-shared-outline]')?.getAttribute('stroke-dasharray')).toBeTruthy()
    // On the drawing: "shared" and the amount, each on its own line; "of $46.40" is in the
    // resource's name, the table and its details (it did not fit a 128 px resource in Both view).
    expect([...db.nextElementSibling!.querySelectorAll('[data-badge] text')].map((t) => t.textContent)).toEqual(['shared', '$23.20'])
    expect(db.getAttribute('aria-label')).toContain('shared: $23.20 of $46.40')
    const nat = nodeEl(container, 'shop-nat-a')
    expect(nat.querySelector('[data-shared-outline]')).toBeNull()
    expect(shown(nat)).toContain('$45.82')
  })

  it('every badge line fits inside its resource, in USD and in naira at an estimated rate', async () => {
    // A generous measure: 11 px semibold digits and currency signs are at most 0.62 em wide.
    for (const [d, show] of [
      [three, showFor('USD')],
      [inCurrency(three, 'NGN', '1612.37', true), showFor('NGN')],
    ] as const) {
      const { container } = await draw(d, { amounts: diagramAmounts(d, show), show })
      const texts = [...container.querySelectorAll('[data-badge] text')]
      expect(texts.length).toBeGreaterThan(d.nodes.length)
      for (const t of texts) {
        expect(t.getAttribute('font-size')).toBe('11')
        expect(t.textContent!.length * 11 * 0.62).toBeLessThanOrEqual(NODE.width - 8)
      }
      cleanup()
    }
  })

  it('a shared resource says "shared" before costing, in its name and on the drawing', async () => {
    const d: Diagram = {
      ...three,
      costState: 'pending',
      totalUsd: null,
      notDrawnUsd: null,
      roundingUsd: null,
      nodes: three.nodes.map((n) => ({ ...n, allocatedUsd: null, nodeCostUsd: null })),
    }
    const { container } = await draw(d, { amounts: null })
    const db = nodeEl(container, 'shop-db')
    expect(db.getAttribute('aria-label')).toMatch(/, shared$/)
    expect(shown(db)).toContain('shared')
    expect(nodeEl(container, 'shop-nat-a').getAttribute('aria-label')).not.toContain('shared')
  })

  it('resource buttons carry no visible text that could differ from their name', async () => {
    // WCAG 2.5.3 Label in Name: a wrapped or shortened label must not contradict the name.
    const { container } = await draw()
    for (const n of three.nodes) {
      const el = nodeEl(container, n.label)
      expect(el.querySelectorAll('text')).toHaveLength(0)
      expect(el.getAttribute('aria-label')!.startsWith(`${n.label}, `)).toBe(true)
      const sibling = el.nextElementSibling!
      expect(sibling.getAttribute('aria-hidden')).toBe('true')
      expect(sibling.querySelectorAll('text').length).toBeGreaterThan(0)
    }
  })

  it('possible use shows the word and no money', async () => {
    const d: Diagram = {
      ...three,
      nodes: three.nodes.map((n) => (n.label === 'shop-db' ? { ...n, possible: true, allocatedUsd: null } : n)),
      totalUsd: '98.020000',
    }
    const { container } = await draw(d)
    const db = nodeEl(container, 'shop-db')
    expect(shown(db)).toContain('possible')
    expect(shown(db)).not.toMatch(/\$/)
    expect(db.getAttribute('aria-label')).toMatch(/possible use, not counted$/)
  })

  it('provenance styles have legend words', async () => {
    const { container } = await draw()
    const styles = new Map(
      [...container.querySelectorAll('[data-edge]')].map((e) => [e.getAttribute('data-provenance'), e.getAttribute('stroke-dasharray')]),
    )
    expect(styles.get('inferred')).toBe('8 4')
    expect(styles.get('config')).toBeNull()
    cleanup()
    render(<Legend icons="aws" snapshotAt="2026-12-16T09:00:00Z" />)
    for (const words of [
      'Read from your configuration',
      'Worked out from your configuration',
      'Inferred',
      'Added by your team',
      'Seen only on the bill',
      'Shared with other applications',
      'Possible use, not counted',
    ]) {
      expect(screen.getByText(words, { exact: false })).toBeTruthy()
    }
    expect(screen.getByText(ATTRIBUTION)).toBeTruthy()
    expect(screen.getByText(/Drawn from configuration on 16 Dec 2026/)).toBeTruthy()
  })

  it('diagram is one tab stop with roving focus and arrow keys', async () => {
    const { container } = await draw()
    const buttons = screen.getAllByRole('button')
    expect(buttons).toHaveLength(three.nodes.length)
    expect(buttons.filter((b) => b.getAttribute('tabindex') === '0')).toHaveLength(1)
    const order = tableOrder(three).map((n) => n.nodeId)
    const first = container.querySelector(`[data-node="${CSS.escape(order[0]!)}"]`) as SVGGElement
    expect(first.getAttribute('tabindex')).toBe('0')
    first.focus()
    fireEvent.keyDown(first, { key: 'ArrowRight' })
    const second = container.querySelector(`[data-node="${CSS.escape(order[1]!)}"]`) as SVGGElement
    expect(document.activeElement).toBe(second)
    expect(second.getAttribute('tabindex')).toBe('0')
    expect(first.getAttribute('tabindex')).toBe('-1')
    fireEvent.keyDown(second, { key: 'End' })
    expect(document.activeElement?.getAttribute('data-node')).toBe(order.at(-1))
    fireEvent.keyDown(document.activeElement!, { key: 'ArrowDown' })
    expect(document.activeElement?.getAttribute('data-node')).toBe(order.at(-1))
    fireEvent.keyDown(document.activeElement!, { key: 'Home' })
    expect(document.activeElement?.getAttribute('data-node')).toBe(order[0])
    fireEvent.keyDown(document.activeElement!, { key: 'ArrowLeft' })
    expect(document.activeElement?.getAttribute('data-node')).toBe(order[0])
  })

  it('enter or space asks to open the node detail', async () => {
    const { container, onOpenNode } = await draw()
    const nat = nodeEl(container, 'shop-nat-a')
    fireEvent.keyDown(nat, { key: 'Enter' })
    fireEvent.keyDown(nat, { key: ' ' })
    fireEvent.click(nat)
    expect(onOpenNode).toHaveBeenCalledTimes(3)
    expect(onOpenNode).toHaveBeenLastCalledWith(three.nodes.find((n) => n.label === 'shop-nat-a')!.nodeId)
  })

  it('a mouse click focuses the resource first, so closing its details returns there', async () => {
    // Safari does not focus an SVG <g> on click; the page records the opener as activeElement.
    const { container, onOpenNode } = await draw()
    const nat = nodeEl(container, 'shop-nat-a')
    let focusedWhenOpened: Element | null = null
    onOpenNode.mockImplementation(() => (focusedWhenOpened = document.activeElement))
    expect(document.activeElement).not.toBe(nat)
    fireEvent.click(nat)
    expect(focusedWhenOpened).toBe(nat)
  })

  it('pending shows no badges', async () => {
    const d: Diagram = {
      ...three,
      costState: 'pending',
      totalUsd: null,
      notDrawnUsd: null,
      roundingUsd: null,
      nodes: three.nodes.map((n) => ({ ...n, allocatedUsd: null, nodeCostUsd: null })),
    }
    const { container } = await draw(d, { amounts: null })
    expect(container.textContent).not.toMatch(/\$/)
    expect(container.querySelector('desc')?.textContent).toBe(
      '7 resources in 1 Availability Zone. Costs are being updated. The table view has the same information.',
    )
  })

  it('icons come from the bundled set under the base path', async () => {
    const { container } = await draw()
    const hrefs = [...container.querySelectorAll('image')].map((i) => i.getAttribute('href')!)
    expect(hrefs.length).toBeGreaterThan(0)
    for (const h of hrefs) expect(h).toMatch(/^\/aws-icons\/2026-07-31\/[A-Za-z0-9_.-]+\.svg$/)
    expect(hrefs).toContain('/aws-icons/2026-07-31/Res_Amazon-VPC_NAT-Gateway_48.svg')
    expect(hrefs).toContain('/aws-icons/2026-07-31/AWS-Cloud_32.svg')
  })

  it('the Internet is drawn with its 48 px resource icon, at the package size, name under it', async () => {
    const { container, layout } = await draw()
    const box = container.querySelector('[data-box="internet"]')!
    const img = box.querySelector(':scope > image')!
    expect(img.getAttribute('href')).toContain('Res_Internet_48_Light.svg')
    expect([img.getAttribute('width'), img.getAttribute('height')]).toEqual(['48', '48'])
    const r = layout.boxes.get('internet')!
    expect(Number(img.getAttribute('x'))).toBe(r.x + r.width / 2 - 24)
    const name = box.querySelector(':scope > text')!
    expect(name.textContent).toBe('Internet')
    expect(name.getAttribute('text-anchor')).toBe('middle')
    expect(Number(name.getAttribute('y'))).toBeGreaterThan(Number(img.getAttribute('y')) + 48)
    expect(Number(name.getAttribute('y'))).toBeLessThanOrEqual(r.y + r.height)
  })

  it('neutral mode names each box type in words, not only by its outline', async () => {
    const { container } = await draw(neutral, { amounts: diagramAmounts(neutral, showFor('USD')) })
    const name = (kind: string) => {
      const b = neutral.boxes.find((x) => x.kind === kind)!
      const el = container.querySelector(`[data-box="${CSS.escape(b.boxId)}"]`)!
      return [el.querySelector(':scope > text')!.textContent, el.getAttribute('aria-label')!.split(', ')[0]]
    }
    expect(name('region')).toEqual(['Region · us-east-1', 'Region · us-east-1'])
    expect(name('vpc')).toEqual(['VPC · shop-prod-vpc', 'VPC · shop-prod-vpc'])
    expect(name('az')).toEqual(['Availability Zone · us-east-1a', 'Availability Zone · us-east-1a'])
    // Names that already say their type are left alone.
    expect(name('asg')[0]).toBe('Auto Scaling group · shop-web-asg')
    expect(name('region_services')[0]).toBe('Region services')
    // With AWS icons the icon says the type; names are as given.
    const aws = await draw()
    const vpc = three.boxes.find((x) => x.kind === 'vpc')!
    expect(aws.container.querySelector(`[data-box="${CSS.escape(vpc.boxId)}"] > text`)!.textContent).toBe('shop-prod-vpc')
  })

  it('neutral mode references no aws icon', async () => {
    const { container } = await draw(neutral)
    expect(container.querySelectorAll('image')).toHaveLength(0)
    expect(container.innerHTML).not.toContain('aws-icons/')
    // Neutral glyphs keep every resource and box recognisable, with the same labels and costs.
    expect(container.querySelectorAll('[data-glyph]').length).toBe(neutral.nodes.length + neutral.boxes.length)
    expect(screen.getByRole('button', { name: /^shop-nat-a, NAT gateway/ })).toBeTruthy()
    cleanup()
    render(<Legend icons="neutral" snapshotAt="2026-12-16T09:00:00Z" />)
    expect(screen.queryByText(ATTRIBUTION)).toBeNull()
  })

  it('dark theme uses tokens and dark icon variants', async () => {
    const { container } = await draw(three, { theme: 'dark' })
    const cloud = container.querySelector('[data-box="cloud"] > rect')!
    expect(cloud.getAttribute('stroke')).toBe('var(--border-strong)')
    const subnet = container.querySelector('[data-box="subnet:111122223333:us-east-1:subnet-0a3tpub000000000a"] > rect')!
    expect(subnet.getAttribute('fill')).toBe('none')
    const hrefs = [...container.querySelectorAll('image')].map((i) => i.getAttribute('href'))
    expect(hrefs).toContain('/aws-icons/2026-07-31/AWS-Cloud_32_Dark.svg')
    expect(hrefs).toContain('/aws-icons/2026-07-31/Res_Internet_48_Dark.svg')
    expect(hrefs).not.toContain('/aws-icons/2026-07-31/AWS-Cloud_32.svg')
    expect(container.querySelector('svg[role="group"] > rect[data-canvas]')?.getAttribute('fill')).toBe('var(--surface-1)')
  })

  it('every colour token the drawing uses exists in the app tokens, light and dark', async () => {
    // The app loads packages/design-tokens/tokens.css; a missing token paints black.
    const css = readFileSync(join(import.meta.dirname, '..', '..', '..', '..', 'packages', 'design-tokens', 'tokens.css'), 'utf8')
    const block = (re: RegExp) => re.exec(css)![1]!
    const light = block(/:root\s*\{([^}]*)\}/)
    const dark = block(/:root\[data-theme='dark'\]\s*\{([^}]*)\}/)
    const { container } = await draw(three, { theme: 'dark' })
    const used = new Set<string>()
    for (const el of container.querySelectorAll('*')) {
      for (const a of el.getAttributeNames()) for (const m of (el.getAttribute(a) ?? '').matchAll(/var\((--[\w-]+)\)/g)) used.add(m[1]!)
    }
    const { container: legend } = render(<Legend icons="aws" snapshotAt={null} />)
    for (const el of legend.querySelectorAll('*')) {
      for (const a of el.getAttributeNames()) for (const m of (el.getAttribute(a) ?? '').matchAll(/var\((--[\w-]+)\)/g)) used.add(m[1]!)
    }
    expect(used.size).toBeGreaterThan(3)
    for (const name of used) {
      expect(light, name).toMatch(new RegExp(`\\s${name}:`))
      expect(dark, name).toMatch(new RegExp(`\\s${name}:`))
    }
  })
})
