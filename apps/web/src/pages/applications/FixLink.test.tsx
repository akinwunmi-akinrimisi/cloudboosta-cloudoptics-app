import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it } from 'vitest'

import { FixLink } from './FixLink'

afterEach(cleanup)

function page(canAnswer: boolean, fix: 'answer_q5' | 'answer_q6') {
  render(
    <div>
      <FixLink fix={fix} canAnswer={canAnswer} />
      <section id="four-questions">
        <fieldset>
          <input type="radio" name="live" aria-label="live yes" />
        </fieldset>
        <fieldset data-question="replaceable">
          <input type="radio" name="replaceable" aria-label="q5 yes" />
          <input type="radio" name="replaceable" aria-label="q5 no" />
        </fieldset>
        <fieldset data-question="firstRequestDelay">
          <input type="radio" name="delay" aria-label="q6 yes" />
        </fieldset>
      </section>
    </div>,
  )
}

describe('FixLink to a question (review M3)', () => {
  it('"Answer question 5" focuses question 5, not the first question on the page', async () => {
    page(true, 'answer_q5')
    await userEvent.setup().click(screen.getByRole('button', { name: 'Answer question 5' }))
    expect(document.activeElement).toBe(screen.getByLabelText('q5 yes'))
  })

  it('"Answer question 6" focuses question 6', async () => {
    page(true, 'answer_q6')
    await userEvent.setup().click(screen.getByRole('button', { name: 'Answer question 6' }))
    expect(document.activeElement).toBe(screen.getByLabelText('q6 yes'))
  })

  it('a viewer gets words, not a dead control', () => {
    page(false, 'answer_q5')
    expect(screen.queryByRole('button', { name: 'Answer question 5' })).toBeNull()
    expect(screen.getByText('Ask a member or an admin to answer question 5.')).toBeTruthy()
  })
})
