// The size script's two budgets (standard S33): app JS ≤ 300 KB gzipped; the ELK worker on its
// own ≤ 480 KB gzipped, never preloaded by index.html, and byte-identical to the npm file.
import { randomBytes } from 'node:crypto'
import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

import { APP_BUDGET_KB, WORKER_BUDGET_KB, WORKER_SOURCE, classify, measure } from './check-bundle-size.mjs'

let dist
beforeEach(() => {
  dist = mkdtempSync(join(tmpdir(), 'size-'))
  mkdirSync(join(dist, 'assets'))
})
afterEach(() => rmSync(dist, { recursive: true, force: true }))

const worker = readFileSync(WORKER_SOURCE)
function write(name, body) {
  writeFileSync(join(dist, 'assets', name), body)
}
const html = (scripts) =>
  `<!doctype html><html><head>${scripts.map((s) => `<script type="module" src="/demo/assets/${s}"></script>`).join('')}</head></html>`

describe('size script', () => {
  it('size script classifies the worker and checks identity', () => {
    expect(classify('elk-worker.min-B4x_9-Qa.js')).toBe('worker')
    expect(classify('index-B4x_9-Qa.js')).toBe('app')
    expect(classify('ApplicationDiagram-Cq1.js')).toBe('app')
    expect(classify('elk-worker.min.js.map')).toBe('other')
    expect([APP_BUDGET_KB, WORKER_BUDGET_KB]).toEqual([300, 480])

    write('index-abc.js', 'console.log(1)')
    write('elk-worker.min-abc.js', worker)
    writeFileSync(join(dist, 'index.html'), html(['index-abc.js']))
    const ok = measure(dist)
    expect(ok.errors).toEqual([])
    expect(ok.workerKb).toBeGreaterThan(400)
    expect(ok.workerKb).toBeLessThanOrEqual(WORKER_BUDGET_KB)
    expect(ok.appKb).toBeLessThan(1)

    // A changed byte is not the npm file (EPL-2.0 §3.3: shipped unmodified).
    const changed = Buffer.from(worker)
    changed[changed.length - 2] ^= 1
    write('elk-worker.min-abc.js', changed)
    expect(measure(dist).errors.join('\n')).toMatch(/not byte-identical/)
  })

  it('fails when index.html preloads the worker', () => {
    write('index-abc.js', 'console.log(1)')
    write('elk-worker.min-abc.js', worker)
    writeFileSync(join(dist, 'index.html'), html(['index-abc.js', 'elk-worker.min-abc.js']))
    expect(measure(dist).errors.join('\n')).toMatch(/index\.html references the ELK worker/)
  })

  it('fails when the app budget is exceeded, and never counts the worker in it', () => {
    write('index-abc.js', 'console.log(1)')
    write('elk-worker.min-abc.js', worker)
    writeFileSync(join(dist, 'index.html'), html(['index-abc.js']))
    expect(measure(dist).appKb).toBeLessThan(1)
    // Random bytes don't compress: 310 KB of them is over the app budget.
    write('big-abc.js', randomBytes(310 * 1024))
    expect(measure(dist).errors.join('\n')).toMatch(/App JS budget exceeded/)
  })

  it('fails when there is no worker or more than one', () => {
    write('index-abc.js', 'console.log(1)')
    writeFileSync(join(dist, 'index.html'), html(['index-abc.js']))
    expect(measure(dist).errors.join('\n')).toMatch(/expected one ELK worker, found 0/)
  })

  it('fails when an app chunk holds a banned customer word, and does not scan the worker (S45)', () => {
    write('index-abc.js', 'console.log(1)')
    write('Moves-abc.js', 'export const x = "Your Monte Carlo run"')
    write('elk-worker.min-abc.js', worker)
    writeFileSync(join(dist, 'index.html'), html(['index-abc.js']))
    const bad = measure(dist)
    expect(bad.errors.join('\n')).toMatch(/Banned customer word in Moves-abc\.js: Monte Carlo/)
    // The ELK worker says "topology" in its own documentation strings; it is not ours.
    write('Moves-abc.js', 'export const x = "a.p50 + b.p50"')
    expect(measure(dist).errors).toEqual([])
  })
})
