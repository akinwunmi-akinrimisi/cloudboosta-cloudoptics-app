import { Link } from '@tanstack/react-router'
import { ExternalLink } from 'lucide-react'

import type { CouldntSee } from '../api/costmap'
import type { Shown } from '../lib/money'
import { COMPUTE_OPTIMIZER_URL, COULDNT_SEE_LINK, FIX_TEXT } from '../pages/applications/words'

// "What we couldn't see" (ADR-023 §11, AC7): the server's lines (couldnt_see.py), each with an
// amount it is about (in the viewer's currency) and where the customer can let us see more.
// The same panel is on the review screen and on every diagram.

type To = '/applications' | '/applications/split-data' | '/settings/connections'

// Where a line's link goes ("refresh" has no page of its own).
const LINKS: Partial<Record<string, { to: To; label: string }>> = {
  map_role: { to: '/applications', label: 'Set up the map role' },
  split_data: { to: '/applications/split-data', label: 'Split cost data' },
  // Deployment advice (ADR-024 section 11): the read limit is on each connection's card.
  cw_limit: { to: '/settings/connections', label: FIX_TEXT.raise_limit },
}
// Deployment advice lines that need the 2.3.0 access update (the map is already on).
const UPDATE_KEYS = new Set(['scaling_settings', 'ecs_schedules', 'lmi_limits', 'startup_time'])
const UPDATE = { to: '/settings/connections' as const, label: FIX_TEXT.update_access }

/** The line's link after its detail (with a space before it), or nothing. */
function LineLink({ line }: { line: CouldntSee }) {
  if (line.link === 'compute_optimizer') {
    return (
      <>
        {' '}
        <a href={COMPUTE_OPTIMIZER_URL} target="_blank" rel="noopener noreferrer" className="text-link underline">
          {COULDNT_SEE_LINK.computeOptimizer}{' '}
          <ExternalLink size={12} aria-hidden="true" className="inline align-baseline" />
          <span className="sr-only">{COULDNT_SEE_LINK.newTab}</span>
        </a>
      </>
    )
  }
  const to = line.link === 'map_role' && UPDATE_KEYS.has(line.key ?? '') ? UPDATE : line.link ? LINKS[line.link] : undefined
  if (!to) return null
  return (
    <>
      {' '}
      <Link to={to.to} className="text-link underline">
        {to.label}
      </Link>
    </>
  )
}

export function CouldntSeePanel({
  lines,
  label,
  show,
}: {
  lines: CouldntSee[]
  /** The application's name, for the list's accessible name. */
  label: string
  /** Lays out an amount the server sent in the viewer's currency. */
  show: (shown: Shown | null | undefined) => string
}) {
  return (
    <section className="text-sm" data-couldnt-see="">
      <h2 className="font-medium">What we couldn&apos;t see</h2>
      {lines.length === 0 ? (
        <p className="mt-1 text-secondary">Nothing to report.</p>
      ) : (
        <ul aria-label={`What we couldn't see for ${label}`} className="mt-1 flex flex-col gap-1">
          {lines.map((l, i) => (
            // Keys can repeat (one NAT estimate line per gateway), so the position makes it unique.
            <li key={`${l.key ?? l.item}:${i}`}>
              <span className="font-medium">{l.item}</span>
              {/* A space, not only a margin: screen readers otherwise read the item and amount as one word. */}
              {l.costShown != null && (
                <>
                  {' '}
                  <span className="ml-1 tabular-nums">{show(l.costShown)}</span>
                </>
              )}
              <span className="block text-secondary">
                {l.detail}
                <LineLink line={l} />
              </span>
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}
