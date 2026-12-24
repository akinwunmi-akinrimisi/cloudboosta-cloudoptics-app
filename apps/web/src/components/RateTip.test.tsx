import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it } from 'vitest'

import { RateTip } from './RateTip'

const TIP = '1 USD = NGN 1,500.50 on 5 Jul 2021: the day’s official rate.'

describe('RateTip (WCAG 2.2 1.4.13)', () => {
  it('CUR-AC6 stays open while the pointer moves from the amount onto the tip (hoverable)', async () => {
    const user = userEvent.setup()
    render(
      <p>
        Spend <RateTip tip={TIP}>₦15,380.12</RateTip>
      </p>,
    )
    const trigger = screen.getByRole('button', { name: '₦15,380.12' })
    await user.hover(trigger)
    const tip = screen.getByRole('tooltip')
    expect(tip.hidden).toBe(false)
    // The gap between them belongs to the tip's own box (padding), never a margin the pointer
    // would cross outside it (review S6): no margin on the tooltip, padding at its top.
    expect(tip.className).not.toMatch(/(^|\s)-?m[tby]?-/)
    expect(tip.className).toMatch(/(^|\s)pt-/)
    await user.hover(tip)
    expect(screen.getByRole('tooltip').hidden).toBe(false)
    expect(trigger.getAttribute('aria-describedby')).toBe(tip.id)
    await user.unhover(tip)
    expect(screen.getByRole('tooltip', { hidden: true }).hidden).toBe(true)
  })

  it('CUR-AC6 opens on focus and closes with Escape without moving focus (dismissible)', async () => {
    const user = userEvent.setup()
    render(<RateTip tip={TIP}>₦15,380.12</RateTip>)
    await user.tab()
    expect(screen.getByRole('tooltip').textContent).toBe(TIP)
    await user.keyboard('{Escape}')
    expect(screen.getByRole('tooltip', { hidden: true }).hidden).toBe(true)
    expect(document.activeElement).toBe(screen.getByRole('button', { name: '₦15,380.12' }))
  })
})
