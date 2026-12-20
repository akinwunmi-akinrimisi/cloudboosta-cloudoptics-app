// Fails the build when the JS exceeds its budgets (PRD FR-UI-10 / NFR-PERF-03: app shell
// ≤ 300 KB gzipped, for 3G-class networks; standard S33 of cost map stage 4).
//
// - App: every JS chunk together except the ELK worker, ≤ 300 KB gzipped (the stricter of
//   "all chunks" and "what the first page load fetches", which is also reported). Pages are
//   split by route (src/app/router.tsx).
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
  for (const f of app) {
    const found = bannedIn(readFileSync(join(dir, f), 'utf8')).map((b) => b.name)
    if (found.length) errors.push(`Banned customer word in ${f}: ${found.join(', ')}`)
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
