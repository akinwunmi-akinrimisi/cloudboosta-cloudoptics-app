import { Link } from '@tanstack/react-router'

import type { DeployCouldntCheck } from '../../api/deploy'
import { FIX_TEXT } from './words'

/** "How to let us see more" for a couldn't-check line: a link to where the customer fixes it. */
export function FixLink({ fix, canAnswer }: { fix: DeployCouldntCheck['fix']; canAnswer: boolean }) {
  if (fix === null || fix === 'raise_limit') return fix === null ? null : <span>{FIX_TEXT.raise_limit}</span>
  if (fix === 'update_access') {
    return (
      <Link to="/settings/connections" className="text-link underline">
        {FIX_TEXT.update_access}
      </Link>
    )
  }
  if (fix === 'day_rate') {
    return (
      <Link to="/settings" search={{ section: 'preferences' }} className="text-link underline">
        {FIX_TEXT.day_rate}
      </Link>
    )
  }
  if (!canAnswer) return <span>{FIX_TEXT.askToAnswer(fix === 'answer_q5' ? 5 : 6)}</span>
  // Questions 5 and 6 are on this page: go to them (a link with "#" would change the demo's route).
  return (
    <button
      type="button"
      className="text-link underline"
      onClick={() => {
        const section = document.getElementById('four-questions')
        section?.scrollIntoView?.({ behavior: 'smooth' })
        const key = fix === 'answer_q5' ? 'replaceable' : 'firstRequestDelay'
        const target = section?.querySelector<HTMLElement>(`[data-question="${key}"] input`) ?? section?.querySelector<HTMLElement>('input')
        target?.focus()
      }}
    >
      {FIX_TEXT[fix]}
    </button>
  )
}
