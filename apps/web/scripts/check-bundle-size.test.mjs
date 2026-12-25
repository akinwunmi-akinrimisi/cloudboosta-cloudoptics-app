// The size script's two budgets (standard S33): app JS ≤ 300 KB gzipped; the ELK worker on its
// own ≤ 480 KB gzipped, never preloaded by index.html, and byte-identical to the npm file.
import { randomBytes } from 'node:crypto'
import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

import {
  APP_BUDGET_KB,
  FIRST_LOAD_BUDGET_KB,
  areaImportErrors,
  dynamicImports,
  staticImports,
  WORKER_BUDGET_KB,
  WORKER_SOURCE,
  classify,
  measure,
} from './check-bundle-size.mjs'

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

  it('fails when the first page load is over its budget, even if all chunks are under theirs', () => {
    write('elk-worker.min-abc.js', worker)
    // A lazy chunk wrongly pulled into the first load (a code-splitting group that swallowed
    // modules the entry needs) shows up here, not in the all-chunks total.
    write('index-abc.js', randomBytes((FIRST_LOAD_BUDGET_KB + 5) * 1024))
    writeFileSync(join(dist, 'index.html'), html(['index-abc.js']))
    const r = measure(dist)
    expect(r.errors.join('\n')).toMatch(/First load JS budget exceeded/)
    expect(r.errors.join('\n')).not.toMatch(/App JS budget exceeded/)
  })

  it('reads static imports and dynamic imports apart', () => {
    const code =
      'import{a as b}from"./index-abc.js";import"./side-abc.js";export{x}from"./re-abc.js";const l=()=>import("./Lazy-abc.js"),m=()=>import(`./Tick-abc.js`);'
    expect(staticImports(code)).toEqual(['index-abc.js', 'side-abc.js', 're-abc.js'])
    expect(dynamicImports(code)).toEqual(['Lazy-abc.js', 'Tick-abc.js'])
  })

  describe('area chunks (shared lazy code)', () => {
    // chunks: file -> { imports: static, lazy: import() }
    const app = (name, { imports = [], lazy = [] }) =>
      write(
        name,
        `${imports.map((i) => `import"./${i}";`).join('')}${lazy.map((l) => `const x${l.length}=()=>import("./${l}");`).join('')}console.log("${name}")`,
      )
    const setup = (chunks, scripts = ['index-abc.js']) => {
      write('elk-worker.min-abc.js', worker)
      for (const [name, edges] of Object.entries(chunks)) app(name, Array.isArray(edges) ? { imports: edges } : edges)
      writeFileSync(join(dist, 'index.html'), html(scripts))
    }
    const errors = () => measure(dist).errors.join('\n')
    const routes = ['Settings-abc.js', 'area-applications-abc.js', 'area-spend-abc.js']

    it('passes when areas load only from their routes and share code through a common chunk', () => {
      setup({
        'index-abc.js': { lazy: [...routes, 'lazy-common-abc.js'] },
        'lazy-common-abc.js': ['index-abc.js'],
        'area-applications-abc.js': { imports: ['index-abc.js', 'lazy-common-abc.js'], lazy: ['exports-abc.js'] },
        'area-spend-abc.js': ['index-abc.js', 'lazy-common-abc.js'],
        'Settings-abc.js': ['index-abc.js', 'lazy-common-abc.js'],
        // The diagram's own lazy chunk, loaded only from inside area-applications.
        'exports-abc.js': ['index-abc.js', 'area-applications-abc.js'],
      })
      expect(errors()).toBe('')
    })

    it('fails when the first load reaches an area or the shared lazy chunk, directly or through another chunk', () => {
      setup({ 'index-abc.js': ['mid-abc.js'], 'mid-abc.js': ['area-spend-abc.js', 'lazy-common-abc.js'], 'area-spend-abc.js': [], 'lazy-common-abc.js': [] })
      expect(errors()).toMatch(/First load reaches the lazy chunk area-spend-abc\.js/)
      expect(errors()).toMatch(/First load reaches the lazy chunk lazy-common-abc\.js/)
    })

    it('fails when a page outside the areas imports an area (it would fetch the whole area)', () => {
      setup({
        'index-abc.js': { lazy: ['Settings-abc.js'] },
        'Settings-abc.js': ['area-applications-abc.js'],
        'area-applications-abc.js': [],
      })
      expect(errors()).toMatch(/Settings-abc\.js imports the area chunk area-applications-abc\.js/)
    })

    it('fails when one area imports another', () => {
      setup({ 'index-abc.js': [], 'area-staff-abc.js': ['area-applications-abc.js'], 'area-applications-abc.js': [] })
      expect(errors()).toMatch(/area-staff-abc\.js imports the area chunk area-applications-abc\.js/)
    })

    it('does not trust a chunk name: an exports chunk a page outside the area loads may not import the area', () => {
      setup({
        'index-abc.js': { lazy: ['Settings-abc.js', 'area-applications-abc.js'] },
        'Settings-abc.js': { lazy: ['exports-b-abc.js'] },
        'exports-b-abc.js': ['area-applications-abc.js'],
        'area-applications-abc.js': [],
      })
      expect(errors()).toMatch(/exports-b-abc\.js imports the area chunk area-applications-abc\.js/)
    })

    it('an exports chunk loaded from both its area and a page outside it is not allowed either', () => {
      setup({
        'index-abc.js': { lazy: ['Settings-abc.js', 'area-applications-abc.js'] },
        'Settings-abc.js': { lazy: ['exports-abc.js'] },
        'area-applications-abc.js': { lazy: ['exports-abc.js'] },
        'exports-abc.js': ['area-applications-abc.js'],
      })
      expect(errors()).toMatch(/exports-abc\.js imports the area chunk area-applications-abc\.js/)
    })

    it('areaImportErrors names each bad edge once', () => {
      const edge = (imports = [], lazy = []) => ({ imports, lazy })
      const graph = new Map([
        ['index-abc.js', edge([], ['A-abc.js'])],
        ['A-abc.js', edge(['area-x-abc.js'])],
        ['area-x-abc.js', edge(['area-y-abc.js'])],
        ['area-y-abc.js', edge()],
      ])
      expect(areaImportErrors(graph, ['index-abc.js'])).toHaveLength(2)
    })
  })
})
