import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

// Review I5: every customer string lives in words.ts (S45 is enforced there), so a
// word list can be checked in one place. Component files carry no text of their own.
// Files that hold only S5b screens: no text of their own at all.
const FILES = [
  'applications/HowItRuns.tsx',
  'applications/TuneMoves.tsx',
  'applications/CloudWatchOptIn.tsx',
  'applications/FixLink.tsx',
  'applications/OtherWays.tsx',
  'applications/OptionDetail.tsx',
  'applications/BreakEvenChart.tsx',
  'applications/Report.tsx',
  'staff/StaffLayout.tsx',
  'staff/DeployReview.tsx',
  'staff/BuildRequests.tsx',
  'staff/Acceptance.tsx',
  'staff/Partners.tsx',
  'staff/Rates.tsx',
]
// Older screens that S5b added to: the S5b strings are named here and must not come back.
const ADDED_TO: Record<string, string[]> = {
  'Settings.tsx': ['Cleared.', 'Enter an amount above zero.', 'Report wording by Claude', 'Send real resource names to Claude'],
  'Staff.tsx': ['Build requests', 'Acceptance'],
  'applications/FourQuestions.tsx': ['Not answered yet'],
}

function strip(src: string): string {
  return src.replace(/\/\*[\s\S]*?\*\//g, '').replace(/(^|[^:])\/\/.*$/gm, '$1')
}

/** Text between tags, and quoted or template strings that read like a sentence. */
export function inlineWords(src: string): string[] {
  const code = strip(src)
  const found: string[] = []
  for (const m of code.matchAll(/(?<![=-])>([^<>{}()=;&|]*[A-Za-z]{2,}[^<>{}()=;&|]*)(?=[<{])/g)) {
    const t = m[1]!.replace(/\s+/g, ' ').trim()
    if (t) found.push(t)
  }
  for (const m of code.matchAll(/(?<![\w$.])(['"`])([A-Z][a-z]+[ ,'][^'"`\n]*)\1/g)) {
    const line = code.slice(code.lastIndexOf('\n', m.index) + 1, m.index)
    if (/(import|from|className|testid|data-)/.test(line)) continue
    found.push(m[2]!)
  }
  return found
}

describe('no customer strings in S5b components (review I5)', () => {
  it('the scanner sees text and sentences', () => {
    expect(inlineWords('<p>Saved.</p>')).toEqual(['Saved.'])
    expect(inlineWords("x = ok ? 'Not answered yet' : y")).toEqual(['Not answered yet'])
    expect(inlineWords('<p>{WORDS.saved}</p>')).toEqual([])
    expect(inlineWords('const f = (a: number) => a > 1')).toEqual([])
  })
  for (const f of FILES) {
    it(f, () => {
      expect(inlineWords(readFileSync(`src/pages/${f}`, 'utf8'))).toEqual([])
    })
  }
  for (const [f, banned] of Object.entries(ADDED_TO)) {
    it(`${f}: the S5b strings live in words.ts`, () => {
      const src = readFileSync(`src/pages/${f}`, 'utf8')
      for (const text of banned) expect(src).not.toContain(text)
    })
  }
  for (const f of [...FILES, ...Object.keys(ADDED_TO), 'applications/words.ts', 'staff/words.ts']) {
    it(`${f}: every number and date format names its locale (M4)`, () => {
      const src = strip(readFileSync(`src/pages/${f}`, 'utf8'))
      // Settings.tsx has older code with local dates; only S5b's money and counts are held to this.
      const bare = [...src.matchAll(/\.toLocale(?:Date|Time)?String\(\s*\)/g)].map((m) => m[0])
      if (f === 'Settings.tsx') return
      expect(bare).toEqual([])
    })
  }
})
