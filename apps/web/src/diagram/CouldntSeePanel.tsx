import { Link } from '@tanstack/react-router'

import type { CouldntSee } from '../api/costmap'

// "What we couldn't see" (ADR-023 §11, AC7): the server's lines (couldnt_see.py), each with an
// amount it is about (in the viewer's currency) and where the customer can let us see more.
// The same panel is on the review screen and on every diagram.

// Where a line's link goes ("refresh" has no page of its own).
const LINKS: Partial<Record<string, { to: '/applications' | '/applications/split-data'; label: string }>> = {
  map_role: { to: '/applications', label: 'Set up the map role' },
  split_data: { to: '/applications/split-data', label: 'Split cost data' },
}

export function CouldntSeePanel({
  lines,
  label,
  money,
}: {
  lines: CouldntSee[]
  /** The application's name, for the list's accessible name. */
  label: string
  money: (usd: string) => string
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
              {l.costUsd != null && <span className="ml-2 tabular-nums">{money(l.costUsd)}</span>}
              <span className="block text-secondary">
                {l.detail}
                {l.link && LINKS[l.link] && (
                  <>
                    {' '}
                    <Link to={LINKS[l.link]!.to} className="text-link underline">
                      {LINKS[l.link]!.label}
                    </Link>
                  </>
                )}
              </span>
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}
