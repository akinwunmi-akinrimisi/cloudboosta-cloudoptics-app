import { useId, useMemo, useRef, useState, type KeyboardEvent, type MouseEvent } from 'react'

import type { CurrencyMode, FxRate } from '../lib/currency'
import { nodeBadge, nodeBadgeLines, type DiagramAmounts } from './amounts'
import { AWS_GROUP, UNKNOWN_SUBNET, type AwsGroupStyle } from './awsColours'
import { BOX_ICON_SIZE, NODE, drawnEdges } from './elkGraph'
import { EXPORT_FONT, EXPORT_THEME, SCREEN_THEME, type Palette } from './exportTheme'
import {
  NEUTRAL_BOX_ICON,
  NEUTRAL_ICON,
  boxIconFile,
  boxKey,
  iconUrl,
  kindIconFile,
  type Theme,
} from './icons'
import { EDGE_DASH } from './Legend'
import { boxTitle, kindLabel, tableOrder, whereText } from './model'
import type { Diagram, DiagramBox, DiagramNode, Layout, Rect } from './types'

// The diagram as SVG (ADR-023 §7): AWS group conventions (colour on outlines and group icons,
// labels in ink), icons at the package's sizes, a cost badge under every resource, edges styled
// by how we know them. On screen it is one tab stop: resources are buttons with a roving
// tabindex in table order (WAI-ARIA APG); edges are hidden from assistive technology and listed
// in the links table. `mode="export"` draws the same picture inert and always light.

export interface DiagramSvgProps {
  diagram: Diagram
  layout: Layout
  amounts: DiagramAmounts | null
  fx: FxRate | null
  view: CurrencyMode
  theme: Theme
  mode: 'screen' | 'export'
  /** Drawing scale on screen (zoom buttons). */
  scale?: number
  /** Where an icon file is loaded from: the bundled URL on screen, a data: URI in exports. */
  iconHref?: (file: string) => string
  /** Space above the drawing for an export's header block. */
  top?: number
  /** Lines drawn in that space (exports only). */
  header?: string[]
  /** At least this wide (exports: room for the header). */
  minWidth?: number
  onOpenNode?: (nodeId: string) => void
}

const LABEL_CHARS = 18

/** Up to two lines of about 18 characters, broken at separators; an ellipsis when cut. */
export function wrapLabel(label: string, width = LABEL_CHARS): string[] {
  const lines: string[] = []
  let rest = label
  while (rest.length > 0 && lines.length < 2) {
    if (rest.length <= width) {
      lines.push(rest)
      rest = ''
      break
    }
    const slice = rest.slice(0, width + 1)
    const cut = Math.max(slice.lastIndexOf(' '), slice.lastIndexOf('-'), slice.lastIndexOf('_'), slice.lastIndexOf('.'))
    const at = cut > width / 3 ? cut + 1 : width
    lines.push(rest.slice(0, at).trimEnd())
    rest = rest.slice(at).trimStart()
  }
  if (rest.length > 0) lines[1] = `${lines[1]!.slice(0, width - 1)}…`
  return lines
}

function groupStyle(box: DiagramBox): AwsGroupStyle | null {
  const key = boxKey(box)
  if (key && key !== 'internet') return AWS_GROUP[key]
  if (box.kind === 'az') return AWS_GROUP.az
  if (box.kind === 'subnet') return UNKNOWN_SUBNET
  return null
}

const safeId = (s: string) => s.replace(/[^A-Za-z0-9_-]/g, '')

export function DiagramSvg(props: DiagramSvgProps) {
  const { diagram: d, layout, amounts, fx, view, mode, scale = 1, top = 0, header = [], minWidth = 0, onOpenNode } = props
  const theme: Theme = mode === 'export' ? 'light' : props.theme
  const iconHref = props.iconHref ?? iconUrl
  const p: Palette = mode === 'export' ? EXPORT_THEME : SCREEN_THEME
  const screen = mode === 'screen'
  const uid = safeId(useId())
  const order = useMemo(() => tableOrder(d), [d])
  const [active, setActive] = useState(0)
  const [focused, setFocused] = useState<string | null>(null)
  const refs = useRef(new Map<string, SVGGElement>())

  const kids = useMemo(() => {
    const m = new Map<string | null, DiagramBox[]>()
    const known = new Set(d.boxes.map((b) => b.boxId))
    for (const b of [...d.boxes].sort((x, y) => (x.boxId < y.boxId ? -1 : 1))) {
      const parent = b.parent !== null && known.has(b.parent) ? b.parent : null
      m.set(parent, [...(m.get(parent) ?? []), b])
    }
    return m
  }, [d.boxes])
  const nodesIn = useMemo(() => {
    const m = new Map<string, DiagramNode[]>()
    for (const n of order) m.set(n.boxId, [...(m.get(n.boxId) ?? []), n])
    return m
  }, [order])

  const edgeById = useMemo(() => new Map(drawnEdges(d).map((e) => [e.id, e])), [d])
  const loose = useMemo(() => {
    const known = new Set(d.boxes.map((b) => b.boxId))
    return order.filter((n) => !known.has(n.boxId))
  }, [d.boxes, order])

  const azs = d.boxes.filter((b) => b.kind === 'az').length
  const desc = `${d.nodes.length.toLocaleString()} ${d.nodes.length === 1 ? 'resource' : 'resources'} in ${azs} Availability ${azs === 1 ? 'Zone' : 'Zones'}. ${
    amounts ? `Total ${amounts.total}.` : d.costState === 'pending' ? 'Costs are being updated.' : 'No costs yet.'
  } The table view has the same information.`

  const move = (to: number) => {
    const i = Math.max(0, Math.min(order.length - 1, to))
    setActive(i)
    const el = refs.current.get(order[i]!.nodeId)
    el?.focus()
    // Keep the focused resource in view (WCAG 2.4.11); jsdom has no scrollIntoView.
    el?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' })
  }
  const onKey = (e: KeyboardEvent, i: number, nodeId: string) => {
    const keys: Record<string, () => void> = {
      ArrowRight: () => move(i + 1),
      ArrowDown: () => move(i + 1),
      ArrowLeft: () => move(i - 1),
      ArrowUp: () => move(i - 1),
      Home: () => move(0),
      End: () => move(order.length - 1),
      Enter: () => onOpenNode?.(nodeId),
      ' ': () => onOpenNode?.(nodeId),
    }
    const run = keys[e.key]
    if (run) {
      e.preventDefault()
      run()
    }
  }

  const icon = (file: string, x: number, y: number, size: number) => (
    <image href={iconHref(file)} x={x} y={y} width={size} height={size} preserveAspectRatio="xMidYMid meet" />
  )

  const drawBox = (b: DiagramBox) => {
    const r = layout.boxes.get(b.boxId)
    if (!r) return null
    const style = groupStyle(b)
    let stroke = style?.stroke ?? p.bd2
    if (b.kind === 'aws_cloud' && theme === 'dark') stroke = p.controlBorder
    const fill = theme === 'dark' ? 'none' : (style?.fill ?? 'none')
    const dashed = style?.dashed ?? b.kind !== 'internet'
    const file = d.icons === 'aws' ? boxIconFile(b, theme) : null
    const Glyph = NEUTRAL_BOX_ICON[b.kind]
    const total = amounts?.box.get(b.boxId)
    const hasIcon = d.icons === 'neutral' || file !== null
    // In neutral mode the name says the box type ("VPC · …"), not only its outline style.
    const title = boxTitle(d, b)
    // The Internet's icon is a resource icon (Res_Internet_48): drawn at its package size, centred,
    // its name under it, as a resource is.
    const internet = d.icons === 'aws' && b.kind === 'internet' && file !== null
    return (
      // Exports carry no ids (S36: no ARNs or account ids leave in a file) and no roles.
      <g key={b.boxId} {...(screen ? { 'data-box': b.boxId, role: 'group', 'aria-label': total ? `${title}, ${total}` : title } : {})}>
        <rect
          x={r.x}
          y={r.y}
          width={r.width}
          height={r.height}
          fill={fill}
          stroke={stroke}
          strokeWidth={b.kind === 'aws_cloud' ? 2 : 1.5}
          strokeDasharray={dashed ? '6 4' : undefined}
        />
        {internet
          ? icon(file, r.x + r.width / 2 - NODE.icon / 2, r.y + 6, NODE.icon)
          : d.icons === 'aws'
          ? file && icon(file, r.x, r.y, BOX_ICON_SIZE)
          : <g data-glyph="">
              <Glyph x={r.x + 6} y={r.y + 6} width={20} height={20} color={p.ink2} strokeWidth={1.75} aria-hidden="true" />
            </g>}
        <text
          x={internet ? r.x + r.width / 2 : r.x + (hasIcon ? BOX_ICON_SIZE + 8 : 8)}
          y={internet ? r.y + 6 + NODE.icon + 16 : r.y + 21}
          fill={p.ink}
          fontSize={12}
          fontWeight={600}
          textAnchor={internet ? 'middle' : undefined}
        >
          {title}
        </text>
        {total && (
          // On its own row under the name, so a long name or a Both-view total can't overlap.
          <text x={r.x + r.width - 8} y={r.y + 40} fill={p.ink} style={{ fontVariantNumeric: 'tabular-nums' }} fontSize={11} textAnchor="end">
            {total}
          </text>
        )}
        {(kids.get(b.boxId) ?? []).map(drawBox)}
        {(nodesIn.get(b.boxId) ?? []).map(drawNode)}
      </g>
    )
  }

  const drawNode = (n: DiagramNode) => {
    const r: Rect | undefined = layout.nodes.get(n.nodeId)
    if (!r) return null
    const i = order.indexOf(n)
    const badge = nodeBadge(n, amounts, fx, view) ?? (n.shared ? 'shared' : null)
    const badgeLines = nodeBadgeLines(n, amounts)
    const lines = wrapLabel(n.label)
    const where = whereText(d, n)
    const label = [n.label, kindLabel(n.kind), where, n.possible ? 'possible use, not counted' : badge]
      .filter(Boolean)
      .join(', ')
    const Glyph = NEUTRAL_ICON[n.kind] ?? NEUTRAL_ICON.other!
    const cx = r.x + r.width / 2
    const interactive = screen
      ? {
          role: 'button',
          'aria-label': label,
          tabIndex: i === active ? 0 : -1,
          onKeyDown: (e: KeyboardEvent) => onKey(e, i, n.nodeId),
          onClick: (e: MouseEvent<SVGGElement>) => {
            // Safari doesn't focus an SVG <g> on click: focus it, so closing the details returns here.
            e.currentTarget.focus()
            setActive(i)
            onOpenNode?.(n.nodeId)
          },
          onFocus: () => {
            setActive(i)
            setFocused(n.nodeId)
          },
          onBlur: () => setFocused((f) => (f === n.nodeId ? null : f)),
          ref: (el: SVGGElement | null) => {
            if (el) refs.current.set(n.nodeId, el)
            else refs.current.delete(n.nodeId)
          },
          style: { cursor: 'pointer', outline: 'none' },
        }
      : {}
    // The name and cost are drawn beside the button, not inside it: the button's name (which
    // starts with the resource's full name) is then its only text, so a wrapped or shortened
    // label never contradicts it (WCAG 2.5.3 Label in Name). They are hidden from assistive
    // technology, which reads the button's name instead.
    return (
      <g key={n.nodeId}>
        <g {...(screen ? { 'data-node': n.nodeId } : {})} {...interactive}>
          <title>{label}</title>
          <rect x={r.x} y={r.y} width={r.width} height={r.height} fill={p.card} fillOpacity={0} />
          {n.shared && (
            <rect
              data-shared-outline=""
              x={r.x + 1}
              y={r.y + 1}
              width={r.width - 2}
              height={r.height - 2}
              rx={4}
              fill="none"
              stroke={p.ink2}
              strokeDasharray="4 3"
            />
          )}
          {d.icons === 'aws' ? (
            icon(kindIconFile(n.kind, theme), cx - NODE.icon / 2, r.y + 6, NODE.icon)
          ) : (
            <g data-glyph="">
              <Glyph x={cx - 16} y={r.y + 14} width={32} height={32} color={p.ink} strokeWidth={1.5} aria-hidden="true" />
            </g>
          )}
          {screen && focused === n.nodeId && (
            <rect x={r.x - 2} y={r.y - 2} width={r.width + 4} height={r.height + 4} rx={6} fill="none" stroke="var(--accent)" strokeWidth={2} />
          )}
        </g>
        <g {...(screen ? { 'aria-hidden': true } : {})} pointerEvents="none">
          {lines.map((line, k) => (
            <text key={k} x={cx} y={r.y + 68 + k * 13} fill={p.ink} fontSize={11} textAnchor="middle">
              {line}
            </text>
          ))}
          {badgeLines.length > 0 && (
            <g data-badge="">
              {badgeLines.map((line, k) => (
                <text key={k} x={cx} y={r.y + 100 + k * 13} fill={p.ink} style={{ fontVariantNumeric: 'tabular-nums' }} fontSize={11} fontWeight={600} textAnchor="middle">
                  {line}
                </text>
              ))}
            </g>
          )}
        </g>
      </g>
    )
  }

  const arrow = `arrow-${uid}`
  const dot = `dot-${uid}`
  const width = Math.max(layout.width, minWidth)
  const height = layout.height + top
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      role="group"
      aria-labelledby={`${uid}-title ${uid}-desc`}
      width={width * scale}
      height={height * scale}
      viewBox={`0 0 ${width} ${height}`}
      fontFamily={screen ? 'inherit' : EXPORT_FONT}
    >
      <title id={`${uid}-title`}>Diagram of {d.name}</title>
      <desc id={`${uid}-desc`}>{desc}</desc>
      <defs>
        <marker id={arrow} viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path d="M0,0 L10,5 L0,10 z" fill={p.ink2} />
        </marker>
        <marker id={dot} viewBox="0 0 10 10" refX="5" refY="5" markerWidth="6" markerHeight="6">
          <circle cx="5" cy="5" r="4" fill={p.ink2} />
        </marker>
      </defs>
      <rect data-canvas="" x={0} y={0} width={width} height={height} fill={p.card} />
      {header.map((line, k) => (
        <text key={k} x={12} y={22 + k * 18} fill={k === 0 ? p.ink : p.ink2} fontSize={k === 0 ? 16 : 12} fontWeight={k === 0 ? 600 : 400}>
          {line}
        </text>
      ))}
      <g transform={top ? `translate(0 ${top})` : undefined}>
        {(kids.get(null) ?? []).map(drawBox)}
        {loose.map(drawNode)}
        <g data-edges="" aria-hidden="true" fill="none">
          {layout.edges.map((e) => {
            const prov = edgeById.get(e.id)?.provenance ?? 'config'
            return (
              <path
                key={e.id}
                data-edge={e.id}
                data-provenance={prov}
                d={e.points.map((pt, k) => `${k ? 'L' : 'M'}${pt.x} ${pt.y}`).join(' ')}
                stroke={p.ink2}
                strokeWidth={1.5}
                strokeDasharray={EDGE_DASH[prov] ?? undefined}
                markerEnd={`url(#${arrow})`}
                markerStart={prov === 'customer' ? `url(#${dot})` : undefined}
              />
            )
          })}
        </g>
      </g>
    </svg>
  )
}
