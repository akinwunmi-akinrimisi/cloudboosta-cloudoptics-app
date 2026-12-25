// Fails the build when the JS exceeds its budgets (PRD FR-UI-10 / NFR-PERF-03: app shell
// ≤ 300 KB gzipped, for 3G-class networks; standard S33 of cost map stage 4).
//
// - App: every JS chunk together except the ELK worker, ≤ 300 KB gzipped (the stricter of
//   "all chunks" and "what the first page load fetches", which is also reported). Pages are
//   split by route (src/app/router.tsx).
// - First load: what index.html fetches, ≤ FIRST_LOAD_BUDGET_KB. This is a project tripwire, not a PRD
//   number: the PRD's ≤ 300 KB is the all-chunks total above. It is set in this file only.
// - Areas: vite.config.ts merges the lazy routes of an area into one `area-*` chunk. Two rules keep
//   that from costing the first load or other pages (areaImportErrors): the first load never reaches
//   an `area-*` or `lazy-common-*` chunk, and nothing outside an area (nor another area) imports an
//   area chunk, unless every chunk that loads it is that area (the diagram's own lazy exports chunk,
//   loaded only from area-applications).
//   Code two areas share goes in `lazy-common-*` (also vite.config.ts).
// - The demo API (src/api/demo*.ts) is kept out of the app build by scripts/forbid-demo-api.mjs.
// - Diagram worker (founder S4-F1): elkjs's lib/elk-worker.min.js, emitted as its own asset by a
//   `?url` import, ≤ 480 KB gzipped. It must not be referenced by index.html (fetched only on the
//   diagram page) and must be byte-identical to node_modules/elkjs/lib/elk-worker.min.js
//   (shipped unmodified, EPL-2.0 §3.3).
// - Customer words (standard S45, S5b): the built app JS holds none of the words in BANNED. The ELK
//   worker is third-party code and is not scanned.
import { createHash } from 'node:crypto'
import { existsSync, readFileSync, readdirSync } from 'node:fs'
import { join } from 'node:path'
import { gzipSync } from 'node:zlib'

export const APP_BUDGET_KB = 300
export const WORKER_BUDGET_KB = 480
// A project tripwire (not a PRD number): the first load was 177.5 KB when this was set.
export const FIRST_LOAD_BUDGET_KB = 190
/** The lazy chunks vite.config.ts builds from whole areas of the app. */
export const AREA_CHUNK = /^area-[\w-]+\.js$/
/** Chunks the first load must never reach: the areas and what they share (vite.config.ts). */
export const LAZY_ONLY_CHUNK = /^(?:area|lazy-common)-[\w-]+\.js$/
export const WORKER_SOURCE = join(import.meta.dirname, '..', 'node_modules', 'elkjs', 'lib', 'elk-worker.min.js')

/** worker: the ELK worker asset; app: any other JS chunk; other: anything else. */
export function classify(file) {
  if (/^elk-worker\.min-[\w-]+\.js$/.test(file)) return 'worker'
  if (file.endsWith('.js')) return 'app'
  return 'other'
}

/**
 * Words that never reach a customer screen (S45). Matched case-insensitively and across spaces,
 * except P50, which is the name of a statistic: only the capital form is customer text, since
 * code is full of `.p50` property names.
 */
export const BANNED = [
  { name: 'FinOps', pattern: /finops/i },
  { name: 'topology', pattern: /topology/i },
  { name: 'allocation key', pattern: /allocation\s+key/i },
  { name: 'showback', pattern: /showback/i },
  { name: 'Monte Carlo', pattern: /monte\s+carlo/i },
  { name: 'P50', pattern: /\bP50\b/ },
]

/** The banned words found in some text. */
export function bannedIn(text) {
  return BANNED.filter((b) => b.pattern.test(text))
}

/** The chunks a chunk's code imports statically (not `import()`), by file name. */
export function staticImports(code) {
  return [...code.matchAll(/(?:^|[;}\s])(?:import|export)\s*(?:[^'"`;()]*?\bfrom)?\s*"\.\/([^"]+\.js)"/g)].map((m) => m[1])
}

/** The chunks a chunk's code loads on demand with `import()`, by file name. */
export function dynamicImports(code) {
  return [...code.matchAll(/\bimport\(\s*["'`]\.\/([^"'`]+\.js)["'`]\s*\)/g)].map((m) => m[1])
}

/**
 * The area rules, over a graph of chunk file name → { imports, lazy } (static and `import()` edges),
 * for the entry chunks given:
 * - the first load reaches no area and no lazy-common chunk;
 * - a chunk imports an area chunk only if it is that area, or is loaded only from inside it: every
 *   chunk that loads it (statically or with `import()`) is that area or is itself allowed to import it.
 *   So the diagram's own `exports-*` chunk may, because only area-applications loads it, while a page
 *   outside the area, another area, or a chunk a page outside the area loads, may not.
 */
export function areaImportErrors(graph, entries) {
  const errors = []
  const seen = new Set()
  const visit = (f) => {
    if (seen.has(f) || !graph.has(f)) return
    seen.add(f)
    if (LAZY_ONLY_CHUNK.test(f)) errors.push(`First load reaches the lazy chunk ${f}: it would load with every first visit`)
    graph.get(f).imports.forEach(visit)
  }
  entries.forEach(visit)

  const loaders = new Map()
  for (const [file, { imports, lazy }] of graph) {
    for (const t of [...imports, ...lazy]) loaders.set(t, [...(loaders.get(t) ?? []), file])
  }
  const insideArea = (file, area, path = new Set()) => {
    if (file === area) return true
    const from = loaders.get(file) ?? []
    if (from.length === 0 || path.has(file)) return false
    path.add(file)
    const ok = from.every((l) => insideArea(l, area, path))
    path.delete(file)
    return ok
  }
  for (const [file, { imports }] of graph) {
    for (const i of imports) {
      if (AREA_CHUNK.test(i) && !insideArea(file, i)) {
        errors.push(
          `${file} imports the area chunk ${i}: ${AREA_CHUNK.test(file) ? 'one area must not load another' : 'a page outside the area would fetch all of it'}. Put what they share in lazy-common (vite.config.ts)`,
        )
      }
    }
  }
  return errors
}

const sha256 = (b) => createHash('sha256').update(b).digest('hex')

export function measure(dist, workerSource = WORKER_SOURCE) {
  const dir = join(dist, 'assets')
  const gz = (f) => gzipSync(readFileSync(join(dir, f))).length / 1024
  const files = readdirSync(dir)
  const app = files.filter((f) => classify(f) === 'app')
  const workers = files.filter((f) => classify(f) === 'worker')
  const html = existsSync(join(dist, 'index.html')) ? readFileSync(join(dist, 'index.html'), 'utf8') : ''
  const initial = [...html.matchAll(/(?:src|href)="[^"]*\/assets\/([^"/]+\.js)"/g)].map((m) => m[1])
  const errors = []
  const appKb = app.reduce((sum, f) => sum + gz(f), 0)
  const initialKb = initial.filter((f) => classify(f) === 'app').reduce((sum, f) => sum + gz(f), 0)
  if (initial.length === 0) errors.push('No script found in dist/index.html')
  const graph = new Map()
  for (const f of app) {
    const text = readFileSync(join(dir, f), 'utf8')
    graph.set(f, { imports: staticImports(text), lazy: dynamicImports(text) })
    const found = bannedIn(text).map((b) => b.name)
    if (found.length) errors.push(`Banned customer word in ${f}: ${found.join(', ')}`)
  }
  errors.push(...areaImportErrors(graph, initial))
  if (initialKb > FIRST_LOAD_BUDGET_KB) {
    errors.push(`First load JS budget exceeded: ${initialKb.toFixed(1)} KB > ${FIRST_LOAD_BUDGET_KB} KB`)
  }
  if (appKb > APP_BUDGET_KB) errors.push(`App JS budget exceeded: ${appKb.toFixed(1)} KB > ${APP_BUDGET_KB} KB`)
  if (workers.length !== 1) errors.push(`expected one ELK worker, found ${workers.length}`)
  let workerKb = 0
  for (const w of workers) {
    workerKb = gz(w)
    if (workerKb > WORKER_BUDGET_KB) errors.push(`Diagram worker budget exceeded: ${workerKb.toFixed(1)} KB > ${WORKER_BUDGET_KB} KB`)
    if (html.includes(w)) errors.push(`index.html references the ELK worker ${w}: it must load only on the diagram page`)
    if (sha256(readFileSync(join(dir, w))) !== sha256(readFileSync(workerSource))) {
      errors.push(`${w} is not byte-identical to elkjs/lib/elk-worker.min.js`)
    }
  }
  return { appKb, initialKb, initialCount: initial.length, appCount: app.length, workerKb, workers, errors }
}

if (process.argv[1] && import.meta.filename === process.argv[1]) {
  const r = measure(join(import.meta.dirname, '..', 'dist'))
  console.log(`First load JS: ${r.initialKb.toFixed(1)} KB gzipped (${r.initialCount} files)`)
  console.log(`App JS: ${r.appKb.toFixed(1)} KB gzipped in ${r.appCount} chunks (budget ${APP_BUDGET_KB} KB)`)
  console.log(`Diagram worker: ${r.workerKb.toFixed(1)} KB gzipped (budget ${WORKER_BUDGET_KB} KB; byte-identical, not preloaded)`)
  for (const e of r.errors) console.error(e)
  if (r.errors.length) process.exit(1)
}
