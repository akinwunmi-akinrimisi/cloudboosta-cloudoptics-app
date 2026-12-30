import { Link, useRouterState } from '@tanstack/react-router'
import { useRef, type ReactNode, type RefObject } from 'react'

import { ApiError } from '../../api/types'
import { usePageTitle, useRouteFocus } from '../../app/routeFocus'
import { Alert, Logo } from '../../components/ui'
import { STAFF } from './words'

// The frame of the staff pages for deployment advice (plan Task 35): the staff header, links
// between the staff pages, and the banner that every view is in the workspace's audit log.

const LINKS = [
  { to: '/staff', label: STAFF.support },
  { to: '/staff/reviews', label: STAFF.reviews },
  { to: '/staff/build-requests', label: STAFF.builds },
  { to: '/staff/acceptance', label: STAFF.acceptance },
  { to: '/staff/partners', label: STAFF.partners },
  { to: '/staff/rates', label: STAFF.rates },
] as const

/** An API refusal in its own words (the staff MFA message for a session without MFA). */
export const staffProblem = (error: unknown): string => (error instanceof ApiError ? error.message : STAFF.problem)

export function StaffLayout({
  title,
  children,
  audit = true,
  headingRef,
}: {
  title: string
  children: ReactNode
  audit?: boolean
  /** For a page that moves focus back to its heading (a row it showed is gone). */
  headingRef?: RefObject<HTMLHeadingElement | null>
}) {
  // Outside the app shell: the same tab title and focus move on each new page as the app's pages.
  const mainRef = useRef<HTMLElement>(null)
  const pathname = useRouterState({ select: (state) => (state.resolvedLocation ?? state.location).pathname })
  useRouteFocus(pathname, mainRef)
  usePageTitle(title)
  return (
    <div className="min-h-screen bg-surface-2">
      <header className="flex min-h-14 flex-wrap items-center justify-between gap-3 bg-brand-navy px-4 py-2 text-white">
        <div className="flex items-center gap-2 font-semibold">
          <Logo size={26} /> {STAFF.brand}
        </div>
        <nav aria-label={STAFF.nav}>
          <ul className="flex flex-wrap gap-x-4 gap-y-1 text-sm">
            {LINKS.map((l) => (
              <li key={l.to}>
                <Link to={l.to} className="underline" activeOptions={{ exact: l.to === '/staff' }} activeProps={{ 'aria-current': 'page', className: 'font-semibold' }}>
                  {l.label}
                </Link>
              </li>
            ))}
          </ul>
        </nav>
      </header>
      <main ref={mainRef} className="mx-auto flex max-w-5xl flex-col gap-6 px-4 py-6">
        <h1 ref={headingRef} tabIndex={-1} className="text-xl font-semibold break-words">
          {title}
        </h1>
        {audit && <Alert tone="info">{STAFF.audit}</Alert>}
        {children}
      </main>
    </div>
  )
}
