import { ATTRIBUTION, type IconMode } from './icons'

// What the lines and marks on the diagram mean, in words (WCAG 1.4.1: never colour alone).

/** Line style per link provenance: a dash pattern, so it reads in greyscale too. */
export const EDGE_DASH: Record<string, string | null> = {
  config: null,
  derived: null,
  inferred: '8 4',
  customer: null,
  bill: '2 4',
}

const LINES: { dash: string | null; dot?: boolean; text: string }[] = [
  { dash: null, text: 'Read from your configuration, or worked out from your configuration: solid line' },
  { dash: '8 4', text: 'Inferred from security group rules: dashed line' },
  { dash: null, dot: true, text: 'Added by your team: solid line with a dot where it starts' },
  { dash: '2 4', text: 'Seen only on the bill: dotted line' },
]

const SHARED = 'Shared with other applications: dashed outline and the word “shared”, with this application’s part of its cost'
const POSSIBLE = 'Possible use, not counted: no amount is shown or added'

/** The key in words, for exports (the same sentences as on screen). */
export const KEY_TEXT: string[] = [...LINES.map((l) => l.text), SHARED, POSSIBLE]

export function drawnOn(iso: string): string {
  return new Date(iso).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' })
}

export function Legend({ icons, snapshotAt }: { icons: IconMode; snapshotAt: string | null }) {
  return (
    <section aria-labelledby="diagram-legend" className="flex flex-col gap-2 text-sm">
      <h2 id="diagram-legend" className="font-medium">
        Key
      </h2>
      <ul className="flex flex-col gap-1">
        {LINES.map((l) => (
          <li key={l.text} className="flex items-center gap-2">
            <svg width="40" height="10" aria-hidden="true" className="shrink-0">
              <line x1="2" y1="5" x2="38" y2="5" stroke="var(--text-secondary)" strokeWidth="2" strokeDasharray={l.dash ?? undefined} />
              {l.dot && <circle cx="4" cy="5" r="3" fill="var(--text-secondary)" />}
            </svg>
            <span>{l.text}</span>
          </li>
        ))}
        <li className="flex items-center gap-2">
          <svg width="40" height="14" aria-hidden="true" className="shrink-0">
            <rect x="2" y="2" width="36" height="10" fill="none" stroke="var(--text-secondary)" strokeDasharray="4 3" />
          </svg>
          <span>{SHARED}</span>
        </li>
        <li className="flex items-center gap-2">
          <span className="w-10 shrink-0 text-center text-xs">possible</span>
          <span>{POSSIBLE}</span>
        </li>
      </ul>
      {snapshotAt && <p className="text-secondary">Drawn from configuration on {drawnOn(snapshotAt)}. Advisory only.</p>}
      {icons === 'aws' && <p className="text-secondary">{ATTRIBUTION}</p>}
    </section>
  )
}
