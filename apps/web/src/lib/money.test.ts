import { describe, expect, it, vi } from 'vitest'

import cases from './money-cases.json'
import { formatAmount, formatRate, rateWords, showMoney, type Shown } from './money'
import { FAILED, MAX_WORK, ShownStore, chunks, keyOf, storeFor, type ShowItem } from './shownStore'

// Intl puts a non-breaking space between a currency code and the figure; emails use a space.
const plain = (s: string) => s.replace(/\u00a0/g, ' ')

const shown = (over: Partial<Shown> = {}): Shown => ({
  amount: '15380.12',
  currency: 'NGN',
  kind: 'day',
  estimated: false,
  rate: '1500.500000',
  rateDate: '2021-07-05',
  basis: 'official',
  noRate: false,
  ...over,
})

describe('money is laid out, never converted or rounded here (review B1)', () => {
  it('lays out compact chart ticks and keeps the sign on credits', () => {
    // Was lib/currency.formatMoney; a chart's axis ticks now go through formatAmount too.
    expect(formatAmount('1234567', 'NGN', { compact: true })).toBe('₦1.2M')
    expect(formatAmount('-5.00', 'NGN')).toBe('-₦5.00')
    expect(plain(formatAmount('1234567.89', 'KES'))).toBe('KES 1,234,567.89')
  })

  it.each(cases.cases)('CUR-AC4 $name: the web shows the API\'s figure, as the email words it', (c) => {
    // The API sent c.amount (apps/api/tests/test_cur_money.py checks that for the same case).
    expect(formatAmount(c.amount, c.currency)).toBe(c.web)
    // The report page (and its PDF) uses codes, as the email does; Intl puts a minus first.
    expect(plain(formatAmount(c.amount, c.currency, { code: true }))).toBe(c.words.replace(`${c.currency} -`, `-${c.currency} `))
  })

  it('CUR-AC4 takes the decimal string as it is: no float on the way', () => {
    // As a number this would be 12345678901234568: the string keeps every digit.
    expect(formatAmount('12345678901234567.89', 'USD')).toBe('$12,345,678,901,234,567.89')
    // Digits the API sent are shown, never rounded away (it already rounded to the minor unit).
    expect(formatAmount('2.675', 'USD')).toBe('$2.675')
    expect(plain(formatAmount('480000', 'UGX'))).toBe('UGX 480,000')
    expect(formatAmount('-50.00', 'GBP')).toBe('-£50.00')
  })

  it('refuses anything that is not a decimal string', () => {
    for (const bad of ['', '1e3', 'NaN', '1,000.00', ' 1', '1.']) expect(() => formatAmount(bad, 'USD')).toThrow(RangeError)
  })

  it('CUR-AC6 marks an estimated rate with ≈ and a missing rate in words (fail closed)', () => {
    expect(showMoney(shown({ estimated: true }), 'NGN')).toBe('≈₦15,380.12')
    expect(showMoney(shown({ amount: '10.25', currency: 'USD', noRate: true, rate: null }), 'NGN')).toBe('$10.25 (no NGN rate)')
  })

  it('CUR-AC6 a rate keeps up to six places, as the API sent it', () => {
    expect(formatRate('1500.500000')).toBe('1,500.50')
    expect(formatRate('0.123456')).toBe('0.123456')
    expect(() => formatRate('1.5e3')).toThrow(RangeError)
  })

  it('CUR-AC6 the tooltip says the rate, its date and its basis', () => {
    expect(rateWords('NGN', shown())).toBe("1 USD = NGN 1,500.50 on 5 Jul 2021: the day's official rate.")
    expect(rateWords('NGN', shown({ kind: 'latest', estimated: true }))).toBe(
      "1 USD = NGN 1,500.50 on 5 Jul 2021: today's official rate (estimated).",
    )
    expect(rateWords('NGN', shown({ kind: 'days', rate: null }), '1520.000000')).toBe(
      'Each day at its own official rate; average rate this month 1 USD = NGN 1,520.00.',
    )
    expect(rateWords('NGN', shown({ kind: 'days' }), '1500.500000')).toBe('1 USD = NGN 1,500.50 on each day: the official rate.')
    expect(rateWords('NGN', shown({ kind: 'days', noRate: true }))).toBe('No NGN rate for a day in the period: shown in USD.')
    expect(rateWords('NGN', shown({ kind: 'usd' }))).toBe('A price AWS sets in US dollars: shown as it is, not converted.')
    expect(rateWords('USD', shown())).toBe('Amounts are in US dollars, as billed.')
  })
})

describe('ShownStore: the API converts what a page asks for, in one call', () => {
  const answer = (items: ShowItem[]) =>
    Promise.resolve({ amounts: items.map((i) => shown({ amount: 'days' in i ? '1.00' : i.usd })), version: '1.1' })

  it('CUR-AC7 gathers the amounts asked for in one render into one request, once each', async () => {
    const send = vi.fn(answer)
    const store = new ShownStore(send)
    const listener = vi.fn()
    store.subscribe(listener)
    expect(store.get({ usd: '10.25', day: '2021-07-05' })).toBeUndefined()
    expect(store.get({ usd: '10.25', day: '2021-07-05' })).toBeUndefined()
    expect(store.get({ usd: '3', move: 20 })).toBeUndefined()
    await vi.waitFor(() => expect(listener).toHaveBeenCalled())
    expect(send).toHaveBeenCalledTimes(1)
    expect(send.mock.calls[0]![0]).toEqual([
      { usd: '10.25', day: '2021-07-05' },
      { usd: '3', move: 20 },
    ])
    expect(store.get({ usd: '10.25', day: '2021-07-05' })).toMatchObject({ amount: '10.25' })
  })

  it('a failed request shows "—", never a figure in the wrong currency', async () => {
    const store = new ShownStore(() => Promise.reject(new Error('offline')))
    const listener = vi.fn()
    store.subscribe(listener)
    store.get({ usd: '1' })
    await vi.waitFor(() => expect(listener).toHaveBeenCalled())
    expect(store.get({ usd: '1' })).toBe(FAILED)
  })

  it('keys tell the rate apart: a day, today, a scenario, USD only, a sum', () => {
    const keys = [
      { usd: '1', day: '2021-07-05' },
      { usd: '1' },
      { usd: '1', move: 10 },
      { usd: '1', usdOnly: true },
      { days: [['2021-07-05', '1']] as [string, string][] },
    ].map(keyOf)
    expect(new Set(keys).size).toBe(keys.length)
  })

  it('CUR-AC7 calls stay within the API cap of 20,000 days of amounts (review round 2, item 8)', () => {
    const days = (n: number): ShowItem => ({ days: Array.from({ length: n }, (_, i) => [`2021-07-${i}`, '1'] as [string, string]) })
    const batch: [string, ShowItem][] = Array.from({ length: 60 }, (_, i) => [`k${i}`, days(400)])
    const parts = chunks([...batch, ['one', { usd: '1' }]])
    const weight = (part: [string, ShowItem][]) => part.reduce((n, [, item]) => n + ('days' in item ? item.days.length : 1), 0)
    expect(parts.map(weight)).toEqual([MAX_WORK, 4001])
    expect(parts.flat().map(([k]) => k)).toEqual([...batch.map(([k]) => k), 'one'])
    expect(chunks(Array.from({ length: 1001 }, (_, i) => [`u${i}`, { usd: '1' }] as [string, ShowItem])).map((p) => p.length)).toEqual([500, 500, 1])
  })

  it('an answer from newer rates drops the amounts kept, so the page asks again (review r2 item 10)', async () => {
    let rate = '1500'
    let version = '7.1'
    const send = vi.fn((items: ShowItem[]) =>
      Promise.resolve({ amounts: items.map(() => shown({ amount: rate })), version }),
    )
    const store = new ShownStore(send)
    const listener = vi.fn()
    store.subscribe(listener)
    store.get({ usd: '1' })
    await vi.waitFor(() => expect(store.get({ usd: '1' })).toMatchObject({ amount: '1500' }))
    // Same version: kept answers stay and are not asked for again.
    store.get({ usd: '2' })
    await vi.waitFor(() => expect(store.get({ usd: '2' })).toMatchObject({ amount: '1500' }))
    expect(send).toHaveBeenCalledTimes(2)
    expect(store.get({ usd: '1' })).toMatchObject({ amount: '1500' })
    // Staff enter a new rate: the next answer names a new version and the old amounts go.
    rate = '1600'
    version = '8.1'
    store.get({ usd: '3' })
    await vi.waitFor(() => expect(store.get({ usd: '3' })).toMatchObject({ amount: '1600' }))
    expect(store.get({ usd: '1' })).toBeUndefined()
    await vi.waitFor(() => expect(store.get({ usd: '1' })).toMatchObject({ amount: '1600' }))
  })

  it('a store is renewed after ten minutes, so a rate entered today reaches open pages', () => {
    const owner = {}
    const first = storeFor(owner, 't|NGN', answer, 0)
    expect(storeFor(owner, 't|NGN', answer, 60_000)).toBe(first)
    expect(storeFor(owner, 't|NGN', answer, 11 * 60_000)).not.toBe(first)
  })
})
