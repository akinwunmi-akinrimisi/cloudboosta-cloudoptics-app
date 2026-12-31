import type { Connection } from '../api/types'

/** The API's 503 title when "Check again" could not run (`check_unavailable`, ADR-029 §8); a
 * queued check that could not run says it too (checkAgain.test.ts ties the two). */
export const CHECK_UNAVAILABLE =
  "We couldn't check this connection just now. Nothing about it has changed; try again in a few minutes."

/** A queued "Check again" that could not run (3a-HOLD-3b): its status left validating and the
 * last check's time is still the one `noted` when the button was pressed. Every check that
 * decides stores a new time; one that could not run stores nothing. */
export const couldntCheck = (noted: string | null | undefined, after: Connection): boolean =>
  after.status !== 'validating' && after.lastValidatedAt === noted
