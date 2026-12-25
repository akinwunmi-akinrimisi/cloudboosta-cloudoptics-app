/// <reference types="node" />
// SVG export (ADR-023 §7, standard S36): inert and self-contained, names as text, the currency
// basis stated (CUR AC4), light colours whatever the viewer's theme, attribution in aws mode.
import { readFileSync } from 'node:fs'
import { join } from 'node:path'

import neutralCapture from '../api/__fixtures__/costmap-diagram-neutral.json'
import type { Diagram } from '../api/costmap'
import { exportHeader, rateNote } from './exportHeader'
import { exportSvg } from './exportSvg'
import { EXPORT_THEME } from './exportTheme'
import { ATTRIBUTION } from './icons'
import { HOSTILE, blobText, exportInputFor, hostileNames, inCurrency, mockIconFetch, threeTier, usd } from './testing'

const neutral = neutralCapture as Diagram

async function svgOf(d: Diagram = threeTier, opts: Parameters<typeof exportInputFor>[1] = {}) {
  const { calls } = mockIconFetch()
  const blob = await exportSvg(await exportInputFor(d, opts))
  const text = await blobText(blob)
  const doc = new DOMParser().parseFromString(text, 'image/svg+xml')
  return { blob, text, doc, calls }
}

afterEach(() => {
  vi.restoreAllMocks()
  delete document.documentElement.dataset.theme
})

describe('svg export', () => {
  it('svg export has only data hrefs', async () => {
    const { blob, text, doc } = await svgOf()
    expect(blob.type).toBe('image/svg+xml')
    expect(doc.querySelector('parsererror')).toBeNull()
    const images = [...doc.querySelectorAll('image')]
    expect(images.length).toBeGreaterThan(0)
    for (const el of doc.querySelectorAll('*')) {
      for (const a of el.attributes) {
        if (a.localName === 'href') expect(a.value).toMatch(/^data:image\/svg\+xml;base64,/)
        expect(a.name.toLowerCase().startsWith('on')).toBe(false)
      }
    }
    expect(doc.querySelectorAll('script, foreignObject, iframe, a, use').length).toBe(0)
    // No external URL anywhere except the SVG namespace itself.
    expect(text.replaceAll('http://www.w3.org/2000/svg', '').replaceAll('http://www.w3.org/1999/xlink', '')).not.toMatch(/https?:/)
    // S36: labels never ARNs, and no account ids or resource ids in attributes either.
    expect(text).not.toMatch(/arn:aws/)
    expect(text).not.toContain('111122223333')
  })

  it('svg export keeps names as text nodes', async () => {
    const d = hostileNames()
    const { text, doc } = await svgOf(d)
    expect(doc.querySelector('parsererror')).toBeNull()
    expect(doc.querySelectorAll('img, script, b').length).toBe(0)
    expect(text).not.toContain('<img')
    const texts = [...doc.querySelectorAll('text, title')].map((t) => t.textContent)
    for (const name of HOSTILE) expect(texts.some((t) => t?.includes(name.slice(0, 18)))).toBe(true)
    expect(texts).toContain('<b>shop</b> & "prod"')
  })

  it('svg export states currency and rate basis', async () => {
    const usd = await svgOf()
    const usdLines = [...usd.doc.querySelectorAll('text')].map((t) => t.textContent)
    expect(usdLines).toContain('Amounts in USD.')
    vi.restoreAllMocks()
    const naira = { ...inCurrency(threeTier, 'NGN', '1500', true), fx: { currency: 'NGN', rate: '1500.000000', estimated: true, basis: 'official' as const } }
    const local = await svgOf(naira, { wanted: 'NGN' })
    const lines = [...local.doc.querySelectorAll('text')].map((t) => t.textContent ?? '')
    expect(lines.join(' ')).toContain("Amounts in NGN. Billed in USD; each day converted at that day's official rate (average about ≈NGN 1,500.00 per $).")
  })

  it('CUR-AC4 the header names the basis the amounts were converted at (review r2 item 4)', () => {
    const fx = (basis: 'official' | 'market' | 'paid' | null) => ({ fx: { currency: 'NGN', rate: '1450.000000', estimated: false, basis } })
    expect(rateNote(fx('official'))).toBe("Billed in USD; each day converted at that day's official rate (average about NGN 1,450.00 per $).")
    expect(rateNote(fx('market'))).toBe("Billed in USD; each day converted at that day's market rate (average about NGN 1,450.00 per $).")
    expect(rateNote(fx('paid'))).toBe('Billed in USD; each day converted at the rate paid (average about NGN 1,450.00 per $).')
    // Review r3: a period mixing months with and without a rate paid, as the API says it.
    const mixed = { fx: { currency: 'NGN', rate: '1590.000000', estimated: true, basis: 'paid' as const, standIn: true } }
    expect(rateNote(mixed)).toBe(
      'Billed in USD; each day converted at the rate paid (the market rate for a month without one) (average about ≈NGN 1,590.00 per $).',
    )
    // No average from another currency's rate, and no basis claimed without one.
    expect(rateNote({ fx: null }, 'NGN')).toBe("Billed in USD; each day converted at that day's rate.")
  })

  it('header has the name, period, total, parts and drawn-on line', async () => {
    const i = await exportInputFor()
    const lines = exportHeader(i)
    expect(lines[0]).toBe('shop-prod')
    expect(lines).toContain('Last 29 complete days (1 Nov to 29 Nov 2026)')
    expect(lines).toContain('Total $121.22, of which shared $33.93')
    expect(lines).toContain('Drawn from configuration on 16 Dec 2026. Advisory only.')
    expect(lines).toContain(ATTRIBUTION)
    // S35: when parts beyond the drawing carry money they are stated, so the parts add up.
    const withParts = await exportInputFor({
      ...threeTier,
      notDrawnUsd: '1.000000',
      totalUsd: '122.220000',
      notDrawnShown: usd('1.00'),
      totalShown: usd('122.22'),
    })
    expect(exportHeader(withParts)).toContain('Other resources in this application (not drawn): $1.00')
    // The same rule as the page and the table: a part that shows no money is left out.
    expect(lines.some((l) => l.includes('not drawn'))).toBe(false)
    // The server shares a part that rounds to nothing out as 0.00.
    const tiny = await exportInputFor({
      ...threeTier,
      notDrawnUsd: '0.000400',
      totalUsd: '121.220400',
      notDrawnShown: usd('0.00'),
    })
    expect(exportHeader(tiny).some((l) => l.includes('not drawn'))).toBe(false)
  })

  it('exports use light colours from dark mode', async () => {
    const css = readFileSync(join(import.meta.dirname, '..', '..', '..', '..', 'packages', 'design-tokens', 'clear-ledger.css'), 'utf8')
    const root = /:root\s*\{([^}]*)\}/.exec(css)![1]!
    const token = (name: string) => new RegExp(`--${name}:\\s*(#[0-9a-fA-F]{6})`).exec(root)![1]!.toLowerCase()
    expect(EXPORT_THEME).toEqual({
      card: token('card'),
      bg2: token('bg-2'),
      ink: token('ink'),
      ink2: token('ink-2'),
      bd2: token('bd-2'),
      controlBorder: token('control-border'),
    })
    document.documentElement.dataset.theme = 'dark'
    const { text, doc } = await svgOf()
    expect(text).not.toContain('var(')
    expect(doc.querySelector('[data-canvas]')!.getAttribute('fill')).toBe(EXPORT_THEME.card)
    for (const t of doc.querySelectorAll('text')) expect([EXPORT_THEME.ink, EXPORT_THEME.ink2]).toContain(t.getAttribute('fill'))
    // Light icon variants: no _Dark file was inlined (the fetch spy saw only light ones).
    expect(text).not.toContain('_Dark')
  })

  it('svg export carries attribution in aws mode only', async () => {
    const aws = await svgOf()
    expect([...aws.doc.querySelectorAll('text')].map((t) => t.textContent).join(' ')).toContain('AWS Architecture Icons')
    vi.restoreAllMocks()
    const plain = await svgOf(neutral)
    expect(plain.text).not.toContain('AWS Architecture Icons')
    expect(plain.doc.querySelectorAll('image').length).toBe(0)
    expect(plain.calls).toEqual([])
  })

  it('export makes no request other than same-origin icons', async () => {
    const { calls } = await svgOf()
    expect(calls.length).toBeGreaterThan(0)
    for (const c of calls) {
      const url = new URL(c.url)
      expect(c.method).toBe('GET')
      expect(url.origin).toBe(window.location.origin)
      expect(url.pathname).toMatch(new RegExp(`^${import.meta.env.BASE_URL}aws-icons/2026-07-31/[\\w.-]+\\.svg$`))
    }
    // Each icon is fetched once per export.
    expect(new Set(calls.map((c) => c.url)).size).toBe(calls.length)
  })
})
