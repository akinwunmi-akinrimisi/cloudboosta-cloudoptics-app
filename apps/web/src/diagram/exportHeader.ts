// What every export says above the drawing (ADR-023 §7, CUR AC4): the application, the period,
// the total and its parts (S35), the currency and rate basis, when the configuration was read,
// the key in words, and the AWS attribution in aws mode. Shared by the SVG, PNG and draw.io files.
import { formatMoney, type CurrencyMode, type FxRate } from '../lib/currency'
import { periodText } from '../pages/applications/CostSummary'
import type { DiagramAmounts } from './amounts'
import { ATTRIBUTION } from './icons'
import { KEY_TEXT, drawnOn } from './Legend'
import type { Diagram, Layout } from './types'

export interface ExportInput {
  diagram: Diagram
  layout: Layout
  amounts: DiagramAmounts | null
  /** The rate and currency view the amounts were made with (the viewer's, as on screen). */
  fx: FxRate | null
  view: CurrencyMode
  generatedAt: Date
}

export function currencyBasis(d: Diagram, fx: FxRate | null, view: CurrencyMode): string {
  if (fx === null || view === 'usd' || fx.currency === 'USD') {
    return d.fxMissing ? 'Amounts in USD. No local-currency rate for some days.' : 'Amounts in USD.'
  }
  const which = view === 'local' ? fx.currency : `USD and ${fx.currency}`
  return `Amounts in ${which}. Billed in USD; converted at about ${fx.estimated ? '≈' : ''}${formatMoney(fx.rate, fx.currency)} per $ (average of daily rates).`
}

/** [name, period, total, parts, currency basis, drawn-on, exported-on, attribution (aws)]. */
export function exportHeader(i: ExportInput): string[] {
  const { diagram: d, amounts: a } = i
  const lines = [d.name]
  if (d.period) lines.push(periodText(d.period))
  if (a) {
    lines.push(`Total ${a.total}, of which shared ${a.shared}`)
    // S35: the parts not on the drawing are stated, so the displayed parts add up to the total.
    if (a.notDrawn !== null && d.notDrawnUsd !== null && Number(d.notDrawnUsd) !== 0) {
      lines.push(`Other resources in this application (not drawn): ${a.notDrawn}`)
    }
    if (a.rounding) lines.push(`Rounding: ${a.rounding}`)
    lines.push(currencyBasis(d, i.fx, i.view))
  } else {
    lines.push(d.costState === 'pending' ? 'Costs are being updated; no amounts are shown.' : 'No costs yet.')
  }
  if (d.truncated) lines.push('This diagram shows the first 2,000 resources.')
  lines.push(d.snapshotAt ? `Drawn from configuration on ${drawnOn(d.snapshotAt)}. Advisory only.` : 'Drawn from configuration. Advisory only.')
  lines.push(`Exported on ${drawnOn(i.generatedAt.toISOString())}.`)
  if (d.icons === 'aws') lines.push(ATTRIBUTION)
  return lines
}

export const EXPORT_MIN_WIDTH = 760
export const LINE_HEIGHT = 18
const CHAR_WIDTH = 6.8 // a generous average for 12 px system sans, so lines never run off the page

export function exportWidth(i: Pick<ExportInput, 'layout'>): number {
  return Math.max(i.layout.width, EXPORT_MIN_WIDTH)
}

function wrap(line: string, chars: number): string[] {
  const out: string[] = []
  let rest = line
  while (rest.length > chars) {
    const cut = rest.lastIndexOf(' ', chars)
    const at = cut > chars / 3 ? cut : chars
    out.push(rest.slice(0, at).trimEnd())
    rest = rest.slice(at).trimStart()
  }
  out.push(rest)
  return out
}

/** The header and the key, wrapped to the export's width: one string per drawn line. */
export function exportLines(i: ExportInput): string[] {
  const chars = Math.floor((exportWidth(i) - 24) / CHAR_WIDTH)
  return [...exportHeader(i), 'Key:', ...KEY_TEXT.map((k) => `• ${k}`)].flatMap((l) => wrap(l, chars))
}

/** Space above the drawing for those lines. */
export function exportTop(i: ExportInput): number {
  return 16 + exportLines(i).length * LINE_HEIGHT + 16
}

export function exportSize(i: ExportInput): { width: number; height: number } {
  return { width: exportWidth(i), height: i.layout.height + exportTop(i) }
}
