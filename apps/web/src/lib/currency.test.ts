import { describe, expect, it } from 'vitest'

import { formatMoney } from './currency'

// Intl inserts non-breaking spaces for some currencies; compare with plain spaces.
const plain = (s: string) => s.replace(/ /g, ' ')

describe('formatMoney', () => {
  it.each([
    ['USD', '$1,234,567.89'],
    ['NGN', '₦1,234,567.89'],
    ['KES', 'KES 1,234,567.89'],
    ['GHS', 'GH₵1,234,567.89'],
    ['ZAR', 'R 1,234,567.89'],
    ['EGP', 'E£1,234,567.89'],
  ])('formats %s', (currency, expected) => {
    expect(plain(formatMoney(1234567.891, currency))).toBe(expected)
  })

  it('formats compact values for tiles', () => {
    expect(formatMoney(1_234_567, 'NGN', { compact: true })).toBe('₦1.2M')
  })

  it('keeps the sign on credits', () => {
    expect(formatMoney(-5, 'NGN')).toBe('-₦5.00')
  })
})
