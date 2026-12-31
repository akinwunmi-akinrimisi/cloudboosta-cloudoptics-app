import type { ReactNode } from 'react'

/**
 * A day's bar: `amount` only sets its height; `text` is the figure as shown, converted and
 * rounded by the API (lib/money.ts): charts never format or round money themselves.
 */
export interface DailyBar {
  date: string
  amount: number
  text: string
}

function dayLabel(isoDate: string): string {
  return new Date(`${isoDate}T00:00:00Z`).toLocaleDateString('en-GB', {
    day: 'numeric',
    month: 'short',
    timeZone: 'UTC',
  })
}

// The boxes that give a chart its height, shared with its placeholder so the two cannot drift.
const FIGURE = 'flex flex-col gap-2'
const PLOT = 'h-40 w-full'
const CAPTION = 'flex justify-between text-xs text-muted'
const TABLE_TOGGLE = 'py-1'

/**
 * The chart's figures as a table (PRD FR-UI-06: every chart has a table alternative), behind
 * a disclosure so it does not lengthen the page; screen readers and keyboards reach it like
 * any other content.
 */
export function ChartTable({ label, head, rows }: { label: string; head: string[]; rows: ReactNode[][] }) {
  return (
    <details className="text-xs">
      <summary className={`w-fit cursor-pointer ${TABLE_TOGGLE} text-secondary hover:text-primary`}>
        Show {label.charAt(0).toLowerCase() + label.slice(1)} as a table
      </summary>
      {/* Focusable so keyboard users can scroll a long table (WCAG 2.1.1). */}
      <div
        className="mt-1 max-h-72 overflow-auto rounded-sm border border-border"
        role="region"
        aria-label={label}
        tabIndex={0}
      >
        <table className="w-full text-left text-xs tabular-nums">
          <caption className="sr-only">{label}</caption>
          <thead className="sticky top-0 bg-surface-2">
            <tr>
              {head.map((h, i) => (
                <th key={h} scope="col" className={i === 0 ? 'px-3 py-1.5 font-medium' : 'px-3 py-1.5 text-right font-medium'}>
                  {h}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map(([first, ...rest], r) => (
              <tr key={r} className="border-t border-border">
                <th scope="row" className="px-3 py-1 font-normal">
                  {first}
                </th>
                {rest.map((cell, c) => (
                  <td key={c} className="px-3 py-1 text-right">
                    {cell}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </details>
  )
}

/**
 * Daily spend as bars. Plain SVG keeps the app shell inside its size budget; ECharts
 * (ADR-005) arrives with the Costs Explorer, which needs zoom, stacking and tooltips.
 */
export function DailySpendChart({
  points,
  currency,
  total,
  label = 'Daily spend',
}: {
  points: DailyBar[]
  /** The table's column heading: the currency the figures are in. */
  currency: string
  /** The period's total as shown (a sum over days, rounded once by the API). */
  total: string
  label?: string
}) {
  const width = 600
  const height = 160
  const max = Math.max(...points.map((p) => p.amount), 0)
  const highest = points.reduce<DailyBar | null>((top, p) => (top === null || p.amount > top.amount ? p : top), null)
  const step = width / Math.max(points.length, 1)
  const gap = Math.min(4, step * 0.25)
  const scale = max > 0 ? (height - 4) / max : 0
  const first = points[0]
  const last = points[points.length - 1]

  return (
    <figure className={FIGURE}>
      <svg
        viewBox={`0 0 ${width} ${height}`}
        preserveAspectRatio="none"
        className={PLOT}
        role="img"
        aria-label={`${label}, ${points.length} days, ${total} in total`}
      >
        <line x1={0} y1={height - 0.5} x2={width} y2={height - 0.5} stroke="var(--border)" />
        {points.map((p, i) => {
          const h = Math.max(p.amount * scale, p.amount > 0 ? 1 : 0)
          return (
            <rect
              key={p.date}
              x={i * step + gap / 2}
              y={height - h}
              width={step - gap}
              height={h}
              rx={1.5}
              fill="var(--accent)"
            >
              <title>{`${dayLabel(p.date)}: ${p.text}`}</title>
            </rect>
          )
        })}
      </svg>
      {first && last && (
        <figcaption className={CAPTION}>
          <span>{dayLabel(first.date)}</span>
          <span>Highest day {highest?.text ?? '—'}</span>
          <span>{dayLabel(last.date)}</span>
        </figcaption>
      )}
      {points.length > 0 && (
        <ChartTable
          label={label}
          head={['Day', currency]}
          rows={points.map((p) => [dayLabel(p.date), p.text])}
        />
      )}
    </figure>
  )
}

/**
 * The room of `DailySpendChart` (plot, the line of days and the table's toggle) while its figures
 * are on the way, or saying why they are not (`failure`). What is under the card stays put.
 */
export function DailySpendChartPlaceholder({ failure }: { failure?: string }) {
  return (
    <div role="status" aria-label="Daily spend chart" aria-busy={!failure} className={FIGURE}>
      <p className={`${PLOT} text-sm text-secondary`}>{failure ?? 'Loading…'}</p>
      <p aria-hidden="true" className={CAPTION}>
        &nbsp;
      </p>
      <p aria-hidden="true" className={`${TABLE_TOGGLE} text-xs`}>
        &nbsp;
      </p>
    </div>
  )
}

export interface UsagePoint {
  date: string
  value: number | null
}

/** Daily usage as bars on a fixed scale (0-100 for percentages), gaps where no data. */
export function UsageChart({
  points,
  unit,
  label,
  max,
}: {
  points: UsagePoint[]
  unit: string
  label: string
  max?: number
}) {
  const width = 600
  const height = 120
  const values = points.map((p) => p.value ?? 0)
  const top = max ?? Math.max(...values, 1)
  const step = width / Math.max(points.length, 1)
  const gap = Math.min(4, step * 0.25)
  const peak = Math.max(...values, 0)
  const first = points[0]
  const last = points[points.length - 1]
  const show = (v: number) => `${Math.round(v * 10) / 10}${unit}`
  return (
    <figure className="flex flex-col gap-2">
      <svg
        viewBox={`0 0 ${width} ${height}`}
        preserveAspectRatio="none"
        className="h-28 w-full"
        role="img"
        aria-label={`${label}, ${points.length} days, highest ${show(peak)}`}
      >
        <line x1={0} y1={height - 0.5} x2={width} y2={height - 0.5} stroke="var(--border)" />
        {points.map((p, i) => {
          if (p.value === null) return null
          const h = Math.max((p.value / top) * (height - 4), p.value > 0 ? 1 : 0)
          return (
            <rect
              key={p.date}
              x={i * step + gap / 2}
              y={height - h}
              width={step - gap}
              height={h}
              rx={1.5}
              fill="var(--accent)"
            >
              <title>{`${dayLabel(p.date)}: ${show(p.value)}`}</title>
            </rect>
          )
        })}
      </svg>
      {first && last && (
        <figcaption className="flex justify-between text-xs text-muted">
          <span>{dayLabel(first.date)}</span>
          <span>Highest {show(peak)}</span>
          <span>{dayLabel(last.date)}</span>
        </figcaption>
      )}
      {points.length > 0 && (
        <ChartTable
          label={label}
          head={['Day', unit.trim() ? `Value (${unit.trim()})` : 'Value']}
          rows={points.map((p) => [dayLabel(p.date), p.value === null ? 'No data' : show(p.value)])}
        />
      )}
    </figure>
  )
}

export interface ShareItem {
  key: string
  label: string
  /** The amount as shown (converted and rounded by the API). */
  text: string
  share: number
}

/** A ranked list with a bar per row showing its share of the total. */
export function ShareList({ items }: { items: ShareItem[] }) {
  return (
    <ul className="flex flex-col gap-3">
      {items.map((item) => (
        <li key={item.key} className="flex flex-col gap-1">
          <div className="flex items-baseline justify-between gap-3 text-sm">
            <span className="truncate" title={item.label}>
              {item.label}
            </span>
            <span className="shrink-0 tabular-nums">
              {item.text}{' '}
              <span className="text-xs text-muted">{Math.round(item.share * 100)}%</span>
            </span>
          </div>
          {/* The amount and share are in the text above; the bar only draws them. */}
          <div className="h-1.5 rounded-full bg-surface-2" aria-hidden="true">
            <div
              className="h-1.5 rounded-full bg-accent"
              style={{ width: `${Math.max(item.share * 100, 1)}%` }}
            />
          </div>
        </li>
      ))}
    </ul>
  )
}

/** Heights from the numbers; the figures shown from the texts (converted by the API). */
export interface ExpectedPoint {
  date: string
  actual: number
  expected: number | null
  upper: number | null
  actualText: string
  expectedText: string | null
  upperText: string | null
}

/**
 * Daily cost of one account and service with its expected level (line) and the alert
 * threshold (dashed); the anomaly's day is highlighted.
 */
export function AnomalyChart({ points, highlight }: { points: ExpectedPoint[]; highlight: string }) {
  const width = 600
  const height = 160
  const max = Math.max(...points.flatMap((p) => [p.actual, p.upper ?? 0]), 0)
  const step = width / Math.max(points.length, 1)
  const gap = Math.min(4, step * 0.25)
  const scale = max > 0 ? (height - 4) / max : 0
  const y = (v: number) => height - v * scale
  const line = (key: 'expected' | 'upper') =>
    points
      .map((p, i) => (p[key] === null ? null : `${i * step + step / 2},${y(p[key] as number)}`))
      .filter(Boolean)
      .join(' ')
  const first = points[0]
  const last = points[points.length - 1]
  return (
    <figure className="flex flex-col gap-2">
      <svg
        viewBox={`0 0 ${width} ${height}`}
        preserveAspectRatio="none"
        className="h-40 w-full"
        role="img"
        aria-label={`Daily cost for ${points.length} days against the expected level`}
      >
        <line x1={0} y1={height - 0.5} x2={width} y2={height - 0.5} stroke="var(--border)" />
        {points.map((p, i) => {
          const h = Math.max(p.actual * scale, p.actual > 0 ? 1 : 0)
          return (
            <rect
              key={p.date}
              x={i * step + gap / 2}
              y={height - h}
              width={step - gap}
              height={h}
              rx={1.5}
              fill={p.date === highlight ? 'var(--critical-ink)' : 'var(--accent)'}
              opacity={p.date === highlight ? 1 : 0.55}
            >
              <title>
                {`${dayLabel(p.date)}: ${p.actualText}` + (p.expectedText === null ? '' : `, expected ${p.expectedText}`)}
              </title>
            </rect>
          )
        })}
        <polyline points={line('expected')} fill="none" stroke="var(--text-primary)" strokeWidth={1.5} vectorEffect="non-scaling-stroke" />
        <polyline
          points={line('upper')}
          fill="none"
          stroke="var(--warning-ink)"
          strokeWidth={1.5}
          strokeDasharray="4 3"
          vectorEffect="non-scaling-stroke"
        />
      </svg>
      {first && last && (
        <figcaption className="flex flex-wrap justify-between gap-2 text-xs text-muted">
          <span>{dayLabel(first.date)}</span>
          <span>Bars: daily cost · line: expected · dashed: alert level</span>
          <span>{dayLabel(last.date)}</span>
        </figcaption>
      )}
      {points.length > 0 && (
        <ChartTable
          label="Daily cost against the expected level"
          head={['Day', 'Cost', 'Expected', 'Alert level']}
          rows={points.map((p) => [
            p.date === highlight ? <strong className="font-semibold">{dayLabel(p.date)} (anomaly)</strong> : dayLabel(p.date),
            p.actualText,
            p.expectedText ?? '—',
            p.upperText ?? '—',
          ])}
        />
      )}
    </figure>
  )
}
