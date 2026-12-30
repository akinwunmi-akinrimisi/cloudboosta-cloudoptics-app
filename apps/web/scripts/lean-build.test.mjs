// The build-only trims (scripts/lean-build.mjs) must leave the app doing exactly what it did: the
// React stand-in exports React's own values, and an icon loses only its paths' keys.
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { pathToFileURL } from 'node:url'

import {
  APP_CODE,
  LUCIDE_ICON,
  REACT_ENTRIES,
  SELECTOR_SHIM,
  leanBuild,
  leanLucideIcons,
  reactAsEsm,
  reactEsmModule,
  reactExportNames,
  selectorWithoutShim,
  stripIconKeys,
} from './lean-build.mjs'

const require = createRequire(import.meta.url)
const WEB = join(import.meta.dirname, '..')
const SRC = join(WEB, 'src')
const ICONS = join(dirname(require.resolve('lucide-react/package.json')), 'dist', 'esm', 'icons')

const walk = (dir) =>
  readdirSync(dir, { withFileTypes: true }).flatMap((e) => (e.isDirectory() ? walk(join(dir, e.name)) : [join(dir, e.name)]))

/** Every name the app's own code imports from a module (named imports only; `import type` is erased). */
function namesImportedFrom(spec) {
  const names = new Set()
  const from = new RegExp(`import\\s+(?!type\\b)\\{([^}]*)\\}\\s*from\\s*'${spec.replace('/', '\\/')}'`, 'g')
  for (const file of walk(SRC).filter((f) => /\.tsx?$/.test(f))) {
    for (const m of readFileSync(file, 'utf8').matchAll(from)) {
      for (const part of m[1].split(',')) {
        const name = part.trim().split(/\s+as\s+/)[0]
        if (name && !name.startsWith('type ')) names.add(name)
      }
    }
  }
  return names
}

describe('reactAsEsm', () => {
  it('takes the web app’s own modules and no library', () => {
    expect(APP_CODE.test('C:/repo/apps/web/src/pages/Costs.tsx')).toBe(true)
    expect(APP_CODE.test('C:\\repo\\apps\\web\\src\\app\\router.tsx')).toBe(true)
    expect(APP_CODE.test('/home/runner/work/app/apps/web/src/main.tsx')).toBe(true)
    expect(APP_CODE.test('C:/repo/node_modules/.pnpm/@tanstack+react-router@1/node_modules/@tanstack/react-router/src/link.tsx')).toBe(false)
    expect(APP_CODE.test('C:/repo/node_modules/.pnpm/react@19/node_modules/react/index.js')).toBe(false)
  })

  it('sends only the app’s imports of react and react/jsx-runtime to the stand-in', () => {
    const { handler } = reactAsEsm().resolveId
    const app = 'C:/repo/apps/web/src/pages/Costs.tsx'
    const lib = 'C:/repo/node_modules/.pnpm/x/node_modules/@tanstack/react-router/dist/esm/link.js'
    expect(handler('react', app)).toMatch(/^\0.*:react$/)
    expect(handler('react/jsx-runtime', app)).toMatch(/^\0.*:react\/jsx-runtime$/)
    expect(handler('react', lib)).toBeNull()
    expect(handler('react/jsx-runtime', lib)).toBeNull()
    expect(handler('react-dom/client', app)).toBeNull()
    expect(handler('react/jsx-dev-runtime', app)).toBeNull()
    expect(handler('react', undefined)).toBeNull()
    // Its own import of React (from the stand-in, a virtual module) goes to React itself.
    expect(handler('react', handler('react', app))).toBeNull()
    const plugin = reactAsEsm()
    expect(plugin.load(plugin.resolveId.handler('react', app))).toContain('export const useState = m.useState')
    expect(plugin.load('C:/repo/apps/web/src/main.tsx')).toBeNull()
  })

  it('exports every name the app imports from React', () => {
    for (const entry of Object.keys(REACT_ENTRIES)) {
      const exported = new Set(reactExportNames(entry))
      const missing = [...namesImportedFrom(entry)].filter((n) => !exported.has(n))
      expect(missing, entry).toEqual([])
    }
    expect(reactExportNames('react/jsx-runtime').sort()).toEqual(['Fragment', 'jsx', 'jsxs'])
  })

  it('exports React’s own values, the module as default (in Node, production React)', () => {
    const dir = mkdtempSync(join(tmpdir(), 'lean-'))
    try {
      for (const entry of Object.keys(REACT_ENTRIES)) {
        // The stand-in, pointed at React's CommonJS entry by file so Node can load it from a temp dir,
        // and a module that compares what it exports with what React's own module holds.
        const file = require.resolve(entry)
        const standIn = join(dir, `${entry.replace('/', '-')}.mjs`)
        writeFileSync(standIn, reactEsmModule(entry).replaceAll(JSON.stringify(entry), JSON.stringify(pathToFileURL(file).href)))
        const check = join(dir, 'check.mjs')
        writeFileSync(
          check,
          [
            `import * as esm from ${JSON.stringify(pathToFileURL(standIn).href)}`,
            `import { createRequire } from 'node:module'`,
            `const cjs = createRequire(import.meta.url)(${JSON.stringify(file)})`,
            `const differ = Object.keys(esm).filter((n) => (n === 'default' ? esm.default !== cjs : esm[n] !== cjs[n]))`,
            `console.log(JSON.stringify({ names: Object.keys(esm).sort(), differ }))`,
          ].join('\n'),
        )
        const out = JSON.parse(execFileSync(process.execPath, [check], { env: { ...process.env, NODE_ENV: 'production' } }).toString())
        expect(out.differ, entry).toEqual([])
        expect(out.names, entry).toEqual(['default', ...reactExportNames(entry)].sort())
      }
    } finally {
      rmSync(dir, { recursive: true, force: true })
    }
  })
})

/** The icon data an icon module defines, evaluated. */
function iconData(code) {
  const m = code.match(/const __iconData = (\{[\s\S]*?\n\});/)
  return m ? new Function(`return ${m[1]}`)() : null
}

const withoutKeys = (node) => node.map(([tag, attrs, children]) => {
  const { key: _key, ...rest } = attrs
  return children ? [tag, rest, withoutKeys(children)] : [tag, rest]
})

describe('leanLucideIcons', () => {
  const files = readdirSync(ICONS).filter((f) => f.endsWith('.mjs'))

  it('drops only the keys and the empty statement, in every icon lucide-react ships', () => {
    let icons = 0
    for (const f of files) {
      const code = readFileSync(join(ICONS, f), 'utf8')
      const before = iconData(code)
      if (!before) continue // an alias that re-exports another icon
      icons += 1
      const after = stripIconKeys(code)
      expect(after.length, f).toBe(code.length)
      expect(after.split('\n').length, f).toBe(code.split('\n').length)
      expect(after, f).not.toMatch(/\bkey:/)
      expect(after, f).not.toMatch(/__iconData\.node;/)
      expect(after, f).toContain(`const ${code.match(/const (\w+) = createLucideIcon\(__iconData\);/)[1]} = createLucideIcon(__iconData);`)
      expect(iconData(after), f).toEqual({ ...before, node: withoutKeys(before.node) })
    }
    expect(icons).toBeGreaterThan(1000)
    // Some 5,000 files: a few seconds alone, longer beside the rest of the suite.
  }, 60_000)

  it('touches lucide-react icon modules only', () => {
    const { transform } = leanLucideIcons()
    const icon = readFileSync(join(ICONS, 'circle.mjs'), 'utf8')
    expect(LUCIDE_ICON.test('C:/repo/node_modules/.pnpm/lucide-react@1/node_modules/lucide-react/dist/esm/icons/circle.mjs')).toBe(true)
    expect(transform(icon, 'C:/repo/apps/web/src/components/icons.ts')).toBeNull()
    expect(transform(icon, 'C:/repo/node_modules/lucide-react/dist/esm/Icon.mjs')).toBeNull()
    const out = transform(icon, 'C:\\repo\\node_modules\\lucide-react\\dist\\esm\\icons\\circle.mjs')
    expect(out.map).toBeNull()
    expect(out.code).not.toContain('key:')
  })
})

describe('selectorWithoutShim', () => {
  it('sends the shim’s selector import to the React 18+ entry of the same package', async () => {
    const calls = []
    const ctx = { resolve: (...args) => (calls.push(args), { id: 'resolved' }) }
    const { handler } = selectorWithoutShim().resolveId
    expect(await handler.call(ctx, SELECTOR_SHIM, '/x/node_modules/@tanstack/react-store/dist/useSelector.js')).toEqual({ id: 'resolved' })
    expect(calls).toEqual([['use-sync-external-store/with-selector', '/x/node_modules/@tanstack/react-store/dist/useSelector.js', { skipSelf: true }]])
    expect(handler.call(ctx, 'use-sync-external-store/shim', '/x/a.js')).toBeNull()
    expect(handler.call(ctx, 'react', '/x/a.js')).toBeNull()
  })

  it('the non-shim entry has the same hook, and React has the store hook the shim would fall back from', () => {
    // @tanstack/react-store comes with @tanstack/react-router; resolve it the way the router does.
    const fromRouter = createRequire(require.resolve('@tanstack/react-router/package.json'))
    const fromStore = createRequire(fromRouter.resolve('@tanstack/react-store/package.json'))
    expect(typeof fromStore('use-sync-external-store/with-selector').useSyncExternalStoreWithSelector).toBe('function')
    expect(typeof fromStore('use-sync-external-store/shim/with-selector').useSyncExternalStoreWithSelector).toBe('function')
    expect(typeof require('react').useSyncExternalStore).toBe('function')
  })
})

describe('leanBuild', () => {
  it('is the three trims', () => {
    expect(leanBuild().map((p) => p.name)).toEqual(['cloudoptics-react-as-esm', 'cloudoptics-lean-lucide-icons', 'cloudoptics-selector-without-shim'])
  })
})
