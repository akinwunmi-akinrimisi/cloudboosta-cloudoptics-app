import { cleanup, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { DemoApi } from '../../api/demo'
import { demoAcceptance } from '../../api/demoStaff'
import { JUDGE_STATUS, STAFF } from './words'
import { staffAt } from './testing'

// Plan Task 35: the acceptance page over Task 38's route (counts only).

beforeEach(() => localStorage.clear())
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

async function mount(over: (a: ReturnType<typeof demoAcceptance>) => ReturnType<typeof demoAcceptance> = (a) => a) {
  vi.spyOn(DemoApi.prototype, 'getAcceptance').mockResolvedValue(over(demoAcceptance()))
  const s = await staffAt('/staff/acceptance')
  await screen.findByRole('heading', { level: 1, name: STAFF.acceptanceTitle })
  await screen.findByRole('region', { name: STAFF.judgeA })
  return s
}

const judge = (name: string) => screen.getByRole('region', { name })

describe('Staff: acceptance', () => {
  it('judge (a) reads not yet passed below 20', async () => {
    await mount()
    const a = judge(STAFF.judgeA)
    expect(within(a).getByText(JUDGE_STATUS.not_yet_passed)).toBeTruthy()
    expect(within(a).getByText(STAFF.judgeACounts(4, 4, 6))).toBeTruthy()
    cleanup()
    localStorage.clear()
    vi.restoreAllMocks()
    // Even if a count below 20 came back marked passed, it is not passed yet.
    await mount((x) => ({ ...x, judgeA: { confirmed: 25, judged: 19, within: 19, status: 'passed' } }))
    expect(within(judge(STAFF.judgeA)).getByText(JUDGE_STATUS.not_yet_passed)).toBeTruthy()
    cleanup()
    localStorage.clear()
    vi.restoreAllMocks()
    await mount((x) => ({ ...x, judgeA: { confirmed: 25, judged: 20, within: 19, status: 'passed' } }))
    expect(within(judge(STAFF.judgeA)).getByText(JUDGE_STATUS.passed)).toBeTruthy()
  })

  it('price-check failure row has text, not colour only', async () => {
    await mount()
    const table = within(judge(STAFF.priceTitle)).getByRole('table')
    const rows = within(table).getAllByRole('row').slice(1)
    expect(rows).toHaveLength(1)
    expect(within(rows[0]!).getByText(STAFF.priceFailed)).toBeTruthy()
    expect(rows[0]!.textContent).toContain('af-south-1')
  })

  it('judges (a2), (b), (c) and (d) as reported, and the C1 effort reports', async () => {
    await mount()
    const a2 = within(judge(STAFF.judgeA2)).getByRole('table')
    expect(within(a2).getAllByRole('row').slice(1)).toHaveLength(2)
    expect(a2.textContent).toContain(STAFF.passedYes)
    expect(a2.textContent).toContain(STAFF.passedNone)
    expect(within(judge(STAFF.judgeB)).getByText(STAFF.judgeBCounts(3, 7, 9, '4.1%'))).toBeTruthy()
    expect(within(judge(STAFF.judgeC)).getByText(STAFF.judgeCCounts(4, 5, 3))).toBeTruthy()
    const ci = within(judge(STAFF.judgeD)).getByRole('link', { name: new RegExp(STAFF.judgeDLink) })
    expect(ci.getAttribute('href')).toMatch(/^https:\/\/github\.com\/.+\/actions\/workflows\/ci\.yml/)
    const effort = within(judge(STAFF.effortTitle)).getByRole('table')
    expect(within(effort).getAllByRole('row').slice(1)).toHaveLength(2)
    expect(screen.getByText(STAFF.audit)).toBeTruthy()
  })
})
