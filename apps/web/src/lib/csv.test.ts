import { describe, expect, it } from 'vitest'

import { csvCell, neutralise, toCsv } from './csv'

describe('CSV cells', () => {
  it('neutralises text a spreadsheet would run as a formula', () => {
    // OWASP's list and the full-width = + - @ (review N4), as the API's exports.
    for (const risky of ['=1+1', '+1', '-2', '@SUM(A1)', '\tx', '\rx', '\nx', '  =HYPERLINK(1)', '\uff1d1+1', '\uff0b1', '\uff0d1', '\uff20SUM(A1)']) {
      expect(neutralise(risky)).toBe(`'${risky}`)
    }
    expect(neutralise('Amazon S3')).toBe('Amazon S3')
  })

  it('keeps numbers as numbers and quotes text with commas or quotes', () => {
    expect(csvCell(-20)).toBe('-20.00')
    expect(csvCell(1.23456, 4)).toBe('1.2346')
    expect(csvCell(null)).toBe('')
    expect(csvCell('a, "b"')).toBe('"a, ""b"""')
    expect(csvCell('=a,b')).toBe(`"'=a,b"`)
    expect(toCsv(['name', 'usd'], [['EC2', 1]])).toBe('\ufeffname,usd\r\nEC2,1.00\r\n')
  })

  it('CUR-AC4 rounds a number once, half to even, from its decimal form (review S1)', () => {
    // 2.675 as a binary float is 2.67499...: toFixed would write 2.67.
    expect(csvCell(2.675)).toBe('2.68')
    expect(csvCell(0.125)).toBe('0.12')
    expect(csvCell(-0.125)).toBe('-0.12')
    expect(csvCell(-0.001)).toBe('0.00')
    expect(csvCell(Number.NaN)).toBe('')
  })
})
