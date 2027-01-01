import { useEffect, useId, useRef, useState, type ReactNode } from 'react'

import { rangeTable, type BreakEvenView, type Range } from '../../api/deploy'
import { formatAmount, magnitude } from '../../lib/money'
import { rangeCells } from './words'
import { CHART, DETAIL, trafficTimes } from './screenWords'

// Plan Task 33 (ADR-024 §4.5): cost a month against traffic, for how the application runs now and
// one option. Hand-drawn SVG like components/charts.tsx (no chart library in the bundle). Meaning
// never rests on colour alone (WCAG 1.4.1): the two curves differ by line style, the stretch where
// the option is not possible is hatched and labelled in words, and every figure is in a table
// behind a disclosure button (WAI-ARIA APG disclosure pattern; FR-UI-06).

const HEIGHT = 260
const PAD = { left: 64, right: 16, top: 26, bottom: 40 }
const TICKS = [0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 20]

/** A useId value that is safe in a url(#…) reference. */
const safeId = (id: string) => `be${id.replace(/[^a-zA-Z0-9_-]/g, '')}`

function useWidth(fallback: number) {
  const ref = useRef<HTMLDivElement>(null)
  const [width, setWidth] = useState(fallback)
  useEffect(() => {
    const el = ref.current
    if (!el || typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver((entries) => {
      const w = entries[0]?.contentRect.width
      if (w && w > 0) setWidth(Math.round(w))
    })
    ro.observe(el)
    return () => ro.disconnect()
  }, [])
  return { ref, width }
}

/** A point's amount in the reader's currency as the API converted it (`shown`), for drawing only. */
const at = (r: Range, q: 'p10' | 'p50' | 'p90') => magnitude((r.shown ?? r)[q])

export function BreakEvenChart({ data, option, wanted }: { data: BreakEvenView; option: string; wanted: string }) {
  const id = safeId(useId())
  const { ref, width } = useWidth(640)
  const [open, setOpen] = useState(false)
  // The API sends no points for an option the report's time box left out.
  if (data.points.length < 2) return <p className="text-sm text-secondary">{DETAIL.notComputed}</p>

  // The axis is in the currency the API showed the points in (USD when today has no rate).
  const currency = data.points[0]?.present.shown?.currency ?? 'USD'
  const pts = data.points
  const kMin = pts[0]!.k
  const kMax = pts[pts.length - 1]!.k
  const plotW = Math.max(width - PAD.left - PAD.right, 120)
  const plotH = HEIGHT - PAD.top - PAD.bottom
  const x = (k: number) => PAD.left + ((Math.log(k) - Math.log(kMin)) / (Math.log(kMax) - Math.log(kMin))) * plotW
  const top = Math.max(...pts.flatMap((p) => [at(p.present, 'p90'), at(p.alt, 'p90')]), 1) * 1.05
  const y = (amount: number) => PAD.top + plotH - (Math.max(amount, 0) * plotH) / top
  const band = (key: 'present' | 'alt') =>
    pts.map((p) => `${x(p.k)},${y(at(p[key], 'p90'))}`).join(' ') +
    ' ' +
    [...pts]
      .reverse()
      .map((p) => `${x(p.k)},${y(at(p[key], 'p10'))}`)
      .join(' ')
  const line = (key: 'present' | 'alt') => pts.map((p, i) => `${i === 0 ? 'M' : 'L'}${x(p.k)},${y(at(p[key], 'p50'))}`).join(' ')
  /** The likely cost of how it runs now at k, between grid points. */
  const presentAt = (k: number) => {
    const i = Math.max(pts.findIndex((p) => p.k >= k), 1)
    const a = pts[i - 1]!
    const b = pts[i]!
    const t = (Math.log(k) - Math.log(a.k)) / (Math.log(b.k) - Math.log(a.k))
    return at(a.present, 'p50') + t * (at(b.present, 'p50') - at(a.present, 'p50'))
  }
  const yTicks = [0, 0.25, 0.5, 0.75, 1].map((f) => (f * top) / 1.05)
  const narrow = width < 420
  const xTicks = TICKS.filter((k) => k >= kMin && k <= kMax && (!narrow || [0.05, 0.25, 1, 5, 20].includes(k)))
  const clampX = (v: number) => Math.min(Math.max(v, PAD.left + 50), PAD.left + plotW - 50)
  const words = [
    ...data.crossings.map((c) => CHART.crossing(c.k, c.altCheaperAbove, option)),
    ...(data.alwaysCheaper === 'alt' ? [CHART.alwaysAlt(option)] : data.alwaysCheaper === 'present' ? [CHART.alwaysNow] : []),
  ]
  const vetoLabel = (v: BreakEvenView['vetoed'][number]) => `${CHART.vetoed(v.reason)} (${CHART.stretch(v.kLo, v.kHi)})`
  // Either may be null: the 12-week range with too little history (range12wWhy says why), the trend when unknown.
  const { range12wWeeks: weeks, range12wWhy, trend6m } = data
  // The range says how many weeks it covers (fewer than 12 for a newer door); without that it isn't shown.
  const range12w = weeks ? data.range12w : null

  return (
    <figure className="flex min-w-0 flex-col gap-3 text-sm">
      <div ref={ref} className="w-full min-w-0">
        <svg
          width={width}
          height={HEIGHT}
          viewBox={`0 0 ${width} ${HEIGHT}`}
          className="block h-auto max-w-full"
          role="img"
          aria-label={CHART.title(option)}
          aria-describedby={`${id}-words`}
        >
          <defs>
            <Hatch id={`${id}-hatch`} />
          </defs>
          {/* Axes and grid */}
          {yTicks.map((v) => (
            <g key={v}>
              <line x1={PAD.left} x2={PAD.left + plotW} y1={y(v)} y2={y(v)} stroke="var(--border)" />
              <text x={PAD.left - 6} y={y(v)} dy="0.32em" textAnchor="end" fontSize="11" fill="var(--text-secondary)">
                {formatAmount(v.toFixed(2), currency, { compact: true })}
              </text>
            </g>
          ))}
          {xTicks.map((k) => (
            <text key={k} x={x(k)} y={PAD.top + plotH + 16} textAnchor="middle" fontSize="11" fill="var(--text-secondary)">
              {CHART.tick(k)}
            </text>
          ))}
          <text x={PAD.left + plotW / 2} y={HEIGHT - 4} textAnchor="middle" fontSize="11" fill="var(--text-secondary)">
            {CHART.axisX}
          </text>
          {/* Where the option is not possible: hatched, and named in its title and in the key. */}
          {data.vetoed.map((v) => (
            <rect
              key={v.vetoId + v.kLo}
              data-vetoed=""
              x={x(Math.max(v.kLo, kMin))}
              y={PAD.top}
              width={Math.max(x(Math.min(v.kHi, kMax)) - x(Math.max(v.kLo, kMin)), 2)}
              height={plotH}
              fill={`url(#${id}-hatch)`}
              stroke="var(--text-secondary)"
            >
              <title>{vetoLabel(v)}</title>
            </rect>
          ))}
          {/* Low-to-high bands, then the likely lines: solid for now, dashed for the option. */}
          <polygon points={band('present')} fill="var(--text-secondary)" fillOpacity={0.16} />
          <polygon points={band('alt')} fill="var(--accent)" fillOpacity={0.18} />
          <path data-curve="present" d={line('present')} fill="none" stroke="var(--text-secondary)" strokeWidth={2} />
          <path data-curve="alt" d={line('alt')} fill="none" stroke="var(--accent)" strokeWidth={2.5} strokeDasharray="7 4" />
          {/* The last 12 weeks' traffic, as a bar under the curves (null with too little history). */}
          {range12w && (
            <line
              data-range12w=""
              x1={x(Math.max(range12w[0], kMin))}
              x2={x(Math.min(range12w[1], kMax))}
              y1={PAD.top + plotH - 3}
              y2={PAD.top + plotH - 3}
              stroke="var(--text-primary)"
              strokeWidth={5}
            />
          )}
          {/* The six-month trend (null when unknown) and today's traffic. */}
          {trend6m !== null && trend6m >= kMin && trend6m <= kMax && (
            <line data-trend="" x1={x(trend6m)} x2={x(trend6m)} y1={PAD.top} y2={PAD.top + plotH} stroke="var(--text-secondary)" strokeDasharray="1 3" strokeWidth={2} />
          )}
          <line x1={x(data.today)} x2={x(data.today)} y1={PAD.top - 4} y2={PAD.top + plotH} stroke="var(--text-primary)" strokeWidth={1.5} />
          <text x={clampX(x(data.today))} y={PAD.top - 10} textAnchor="middle" fontSize="11" fill="var(--text-primary)">
            {CHART.today}
          </text>
          {data.crossings.map((c) => (
            <circle key={c.k} cx={x(c.k)} cy={y(presentAt(c.k))} r={5} fill="var(--surface-1)" stroke="var(--text-primary)" strokeWidth={2} />
          ))}
        </svg>
      </div>
      <figcaption className="flex flex-col gap-2">
        <ul aria-label={CHART.key} className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-secondary">
          <li className="flex items-center gap-1.5">
            <Swatch>
              <line x1="1" x2="23" y1="7" y2="7" stroke="var(--text-secondary)" strokeWidth={2} />
            </Swatch>
            {CHART.now}
          </li>
          <li className="flex items-center gap-1.5">
            <Swatch>
              <line x1="1" x2="23" y1="7" y2="7" stroke="var(--accent)" strokeWidth={2.5} strokeDasharray="7 4" />
            </Swatch>
            {option}
          </li>
          <li className="flex items-center gap-1.5">
            <Swatch>
              <line x1="12" x2="12" y1="0" y2="14" stroke="var(--text-primary)" strokeWidth={1.5} />
            </Swatch>
            {CHART.today}
          </li>
          {range12w && (
            <li className="flex items-center gap-1.5">
              <Swatch>
                <line x1="2" x2="22" y1="11" y2="11" stroke="var(--text-primary)" strokeWidth={5} />
              </Swatch>
              {CHART.range12w(weeks!)}
            </li>
          )}
          {trend6m !== null && (
            <li className="flex items-center gap-1.5">
              <Swatch>
                <line x1="12" x2="12" y1="0" y2="14" stroke="var(--text-secondary)" strokeDasharray="1 3" strokeWidth={2} />
              </Swatch>
              {CHART.trendKey}
            </li>
          )}
          {data.crossings.length > 0 && (
            <li className="flex items-center gap-1.5">
              <Swatch>
                <circle cx="12" cy="7" r="5" fill="var(--surface-1)" stroke="var(--text-primary)" strokeWidth={2} />
              </Swatch>
              {CHART.crossingKey}
            </li>
          )}
          {data.vetoed.map((v) => (
            <li key={v.vetoId + v.kLo} className="flex items-center gap-1.5">
              <svg data-swatch="vetoed" width="24" height="14" aria-hidden="true" className="shrink-0">
                <defs>
                  <Hatch id={`${id}-key-${v.kLo}`} />
                </defs>
                <rect x="0.5" y="0.5" width="23" height="13" fill={`url(#${id}-key-${v.kLo})`} stroke="var(--text-secondary)" />
              </svg>
              <span className="break-words">{vetoLabel(v)}</span>
            </li>
          ))}
        </ul>
        <div id={`${id}-words`} className="flex flex-col gap-1">
          <p className="text-xs text-secondary">{CHART.bands}</p>
          {words.map((w) => (
            <p key={w}>{w}</p>
          ))}
          {data.vetoed.map((v) => (
            <p key={`${v.vetoId}-${v.kLo}`}>{CHART.vetoedLine(option, v.reason, CHART.stretch(v.kLo, v.kHi))}</p>
          ))}
          {range12w && <p>{CHART.range12wLine(weeks!, trafficTimes(range12w[0]), trafficTimes(range12w[1]))}</p>}
          {range12wWhy && <p>{range12wWhy}</p>}
          {trend6m !== null && <p>{CHART.trend(trafficTimes(trend6m))}</p>}
        </div>
      </figcaption>
      <ChartTable data={data} option={option} wanted={wanted} id={`${id}-table`} open={open} onToggle={() => setOpen((o) => !o)} />
    </figure>
  )
}

function Hatch({ id }: { id: string }) {
  return (
    <pattern id={id} width="8" height="8" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
      <rect width="8" height="8" fill="var(--surface-1)" />
      <line x1="0" y1="0" x2="0" y2="8" stroke="var(--text-secondary)" strokeWidth="3" />
    </pattern>
  )
}

function Swatch({ children }: { children: ReactNode }) {
  return (
    <svg width="24" height="14" aria-hidden="true" className="shrink-0">
      {children}
    </svg>
  )
}

function ChartTable({
  data,
  option,
  wanted,
  id,
  open,
  onToggle,
}: {
  data: BreakEvenView
  option: string
  wanted: string
  id: string
  open: boolean
  onToggle: () => void
}) {
  const rows = (key: 'present' | 'alt') => rangeTable(data.points.map((p) => p[key] as Range), null, wanted).rows
  const now = rows('present')
  const alt = rows('alt')
  const vetoed = (k: number) => data.vetoed.some((v) => k >= v.kLo && k <= v.kHi)
  // The grid point nearest today's traffic (k = 1 on the API's grid).
  const near = (k: number) => Math.abs(Math.log(k) - Math.log(data.today))
  const todayAt = data.points.reduce((best, p, i) => (near(p.k) < near(data.points[best]!.k) ? i : best), 0)
  const which = ['low', 'likely', 'high']
  return (
    <div className="flex flex-col gap-1 text-xs">
      <button type="button" aria-expanded={open} aria-controls={id} onClick={onToggle} className="w-fit py-1 text-left text-link underline" data-print-hide="">
        {open ? CHART.tableHide : CHART.tableShow}
      </button>
      {/* Hidden on screen until asked for; always printed (report.print.css). */}
      <div id={id} hidden={!open} data-chart-table="" className="max-h-72 overflow-auto rounded-sm border border-border" role="region" aria-label={CHART.tableName(option)} tabIndex={0}>
        <table className="w-full text-left tabular-nums">
          <caption className="sr-only">{CHART.tableCaption(option)}</caption>
          <thead className="sticky top-0 bg-surface-2">
            <tr>
              <th scope="col" className="px-2 py-1.5 font-medium">
                {CHART.colTraffic}
              </th>
              {which.map((w) => (
                <th key={`n${w}`} scope="col" className="px-2 py-1.5 font-medium">
                  {CHART.colNow(w)}
                </th>
              ))}
              {which.map((w) => (
                <th key={`a${w}`} scope="col" className="px-2 py-1.5 font-medium">
                  {CHART.colAlt(option, w)}
                </th>
              ))}
              <th scope="col" className="px-2 py-1.5 font-medium">
                {CHART.colNote}
              </th>
            </tr>
          </thead>
          <tbody>
            {data.points.map((p, i) => (
              <tr key={p.k} className="border-t border-border">
                <th scope="row" className="px-2 py-1 font-normal">
                  {String(Number(p.k.toFixed(2)))}
                </th>
                {[...rangeCells(now[i]!), ...rangeCells(alt[i]!)].map((c, j) => (
                  <td key={j} className="px-2 py-1">
                    {c}
                  </td>
                ))}
                <td className="px-2 py-1">{[i === todayAt ? CHART.todayNote : '', vetoed(p.k) ? CHART.notPossible : ''].filter(Boolean).join('. ')}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}
