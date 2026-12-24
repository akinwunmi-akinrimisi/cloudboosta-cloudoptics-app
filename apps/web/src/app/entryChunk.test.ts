import { existsSync, readFileSync } from 'node:fs'
import { dirname, join, relative } from 'node:path'
import { describe, expect, it } from 'vitest'

// Bundle headroom (PR #196 review): the deployment-advice screens' words load with their lazy
// pages, not with the first page. The first page's JavaScript is what main.tsx reaches through
// static imports (`import type` is erased; dynamic `import()` starts a chunk of its own), so this
// walks those imports from main.tsx and checks which word modules it reaches.

const SRC = join(import.meta.dirname, '..')
const STATIC = /^\s*(?:import|export)\s+(?!type\b)(?:[^'";]*?\sfrom\s+)?['"]([^'"]+)['"]/gm

function resolve(from: string, spec: string): string | null {
  if (!spec.startsWith('.')) return null
  const base = join(dirname(from), spec)
  for (const ext of ['.ts', '.tsx', '/index.ts', '/index.tsx']) if (existsSync(base + ext)) return base + ext
  return null
}

/** Every module the first page loads, as paths under src/ with forward slashes. */
function entryModules(): Set<string> {
  const seen = new Set<string>()
  const todo = [join(SRC, 'main.tsx')]
  while (todo.length > 0) {
    const file = todo.pop()!
    const key = relative(SRC, file).replaceAll('\\', '/')
    if (seen.has(key)) continue
    seen.add(key)
    for (const m of readFileSync(file, 'utf8').matchAll(STATIC)) {
      const next = resolve(file, m[1]!)
      if (next) todo.push(next)
    }
  }
  return seen
}

describe('first-page bundle', () => {
  it('the walker follows static imports only', () => {
    const entry = entryModules()
    expect(entry.has('app/router.tsx')).toBe(true)
    // Lazy pages are dynamic imports in the router: not part of the first page.
    expect(entry.has('pages/applications/Report.tsx')).toBe(false)
  })

  it('the deployment-advice screen and staff words load with their pages, not with the first page', () => {
    const entry = entryModules()
    expect(entry.has('pages/applications/screenWords.ts')).toBe(false)
    expect(entry.has('pages/staff/words.ts')).toBe(false)
    // The staff support page (in the first page for its banner) keeps only the staff nav words.
    expect(entry.has('pages/staff/navWords.ts')).toBe(true)
    for (const f of entry) {
      expect(readFileSync(join(SRC, f), 'utf8'), f).not.toMatch(/How to read this report|Each view is recorded in that workspace|Cost a month as traffic changes|With your discounts and commitments/)
    }
  })
})
