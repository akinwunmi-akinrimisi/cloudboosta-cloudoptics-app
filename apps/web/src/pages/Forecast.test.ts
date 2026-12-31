import { describe, expect, it } from 'vitest'

import type { CostContributor } from '../api/types'
import { changeSentence } from './Forecast'

const contributor = (changePercent: number | null, changeUsd: number): CostContributor => ({
  serviceCode: 'AmazonEC2',
  serviceName: 'AmazonEC2',
  region: 'af-south-1',
  usd: 100 + changeUsd,
  previousUsd: 100,
  changeUsd,
  changePercent,
  usageType: null,
  usageTypeChangeUsd: 0,
  changeShown: null,
  sentence: '',
})

describe('changeSentence', () => {
  it.each([
    [-0.3, -3.01, 'fell $3.01 (under 1%)'],
    [0.4, 3.01, 'rose $3.01 (under 1%)'],
    // The API rounds the percent to one place: a small enough change arrives as -0.
    [-0, -3.01, 'fell $3.01 (under 1%)'],
    [0, 0, 'fell $3.01 (0%)'],
    [-1.4, -3.01, 'fell $3.01 (-1%)'],
    [null, 3.01, 'rose $3.01 (new this month)'],
    // The same words as the API's percent_change: a half rounds away from zero, and no change
    // reads "0%" whatever the percent says.
    [2.5, 3.01, 'rose $3.01 (+3%)'],
    [-2.5, -3.01, 'fell $3.01 (-3%)'],
    [0.4, 0, 'fell $3.01 (0%)'],
  ])('words a change of %s percent', (percent, change, words) => {
    expect(changeSentence(contributor(percent, change), () => '$3.01')).toBe(`AmazonEC2 in af-south-1 ${words}.`)
  })
})
