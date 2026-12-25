import { readdirSync, readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

// PRD v2 CUR AC7, review r2 item 2: the API converts every amount (apps/api fx/shown.py) and the
// web only lays out the strings it sends. A page that multiplies money by a rate converts twice,
// or at a rate the reader did not choose (Tune moves once showed a $50 saving as -₦20,000.00).
// This scan fails when any web source outside the allow-list multiplies by a rate, turns a rate
// into a number, or uses decimal multiplication.

/** Files that may do rate maths, each with its reason. Nothing else may. */
const ALLOWED: Record<string, string> = {
  'api/demo.ts': 'the demo plays the API server, which converts',
  'api/demoMoney.ts': "the demo's copy of the API's money rules (fx/shown.py)",
  'api/demoCommitments.ts': "the demo's commitments routes, converted as the API does",
  'api/demoLocation.ts': "the demo's region planner route, converted as the API does",
  'lib/decimal.ts': 'defines decimal multiplication for the demo',
  'diagram/testing.ts': 'test helper that plays the API in diagram tests',
}

const RATE = String.raw`(?:\brate|[A-Za-z_$]Rate|\bfx|[A-Za-z_$]Fx|\bquote)\b`
const RULES: { name: string; re: RegExp }[] = [
  // "usd * fx.rate", "Number(r.p50) * c.rate * 100", "rate * usd", "(x * latestRate)".
  { name: 'multiplies by a rate', re: new RegExp(String.raw`(?:[^*]\*\s*(?:Number\(\s*)?[\w$.?!]*${RATE})|(?:${RATE}[\w$.?!\])]*\s*\*(?!\*))`) },
  // "Number(fx.rate)", "parseFloat(quote.rate)": a rate as a float is a rate about to be used.
  { name: 'turns a rate into a number', re: new RegExp(String.raw`\b(?:Number|parseFloat)\([^)]*${RATE}`) },
  { name: 'multiplies decimals', re: /\bmulDec\(/ },
]

function strip(src: string): string {
  return src.replace(/\/\*[\s\S]*?\*\//g, '').replace(/(^|[^:])\/\/.*$/gm, '$1')
}

/** The rules a source breaks, with the line: empty when it never does rate maths. */
export function rateMaths(src: string): string[] {
  const found: string[] = []
  strip(src)
    .split('\n')
    .forEach((line, i) => {
      for (const r of RULES) if (r.re.test(line)) found.push(`${i + 1}: ${r.name}: ${line.trim()}`)
    })
  return found
}

const SOURCES = (readdirSync('src', { recursive: true }) as string[])
  .map((f) => f.replaceAll('\\', '/'))
  .filter((f) => /\.(ts|tsx)$/.test(f) && !/\.test\.tsx?$/.test(f) && !f.includes('__fixtures__'))

describe('the web never multiplies money by a rate (CUR AC7, review r2 item 2)', () => {
  it('the scanner sees rate maths in the shapes it has taken', () => {
    // The old Tune moves rangeTable, toLocal and formatDual.
    expect(rateMaths('const m = Math.round(Number(r.p50) * c.rate * 100)')).not.toEqual([])
    expect(rateMaths('const value = usd * fx.rate')).not.toEqual([])
    expect(rateMaths('return latestRate * amount')).not.toEqual([])
    expect(rateMaths('const r = Number(view.latest.rate)')).not.toEqual([])
    expect(rateMaths('const local = mulDec(parseDec(usd), r)')).not.toEqual([])
    // Not rate maths: layout, counts, separate words.
    expect(rateMaths('const w = width * 0.5 // the rate here is a comment')).toEqual([])
    expect(rateMaths("const words = separate ? 'a' : 'b'")).toEqual([])
    expect(rateMaths('return formatRate(s.rate)')).toEqual([])
    expect(rateMaths('const n = 2 ** rate')).toEqual([])
  })

  it('scans the whole web source', () => {
    expect(SOURCES.length).toBeGreaterThan(100)
    for (const f of Object.keys(ALLOWED)) expect(SOURCES).toContain(f)
  })

  it('CUR-AC7 no file outside the allow-list multiplies money by a rate', () => {
    const broken = SOURCES.filter((f) => !(f in ALLOWED))
      .map((f) => [f, rateMaths(readFileSync(`src/${f}`, 'utf8'))] as const)
      .filter(([, found]) => found.length > 0)
    expect(broken).toEqual([])
  })
})
