// The build-only trims (scripts/lean-build.mjs) must leave the app doing exactly what it did: the
// React stand-in exports React's own values, and an icon loses only its paths' keys. A trim that stops
// applying must fail the build, and vite.config.ts must keep them wired in, resolvers first.
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { pathToFileURL } from 'node:url'

import {
  APP_SRC,
  LUCIDE_ICON,
  REACT_ENTRIES,
  SELECTOR_SHIM,
  isAppCode,
  leanBuild,
  leanLucideIcons,
  loadedOnDemandOnly,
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
const TRIMS = ['cloudoptics-react-as-esm', 'cloudoptics-lean-lucide-icons', 'cloudoptics-selector-without-shim']

/** An app module's id as Rolldown gives it: an absolute path with forward slashes. */
const appId = (path) => join(SRC, path).replaceAll('\\', '/')

/** A plugin context whose `error` throws, as Rolldown's does. */
const context = (extra = {}) => ({
  error(message) {
    throw new Error(message)
  },
  ...extra,
})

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
  it('takes the web app’s own modules (apps/web/src) and nothing else', () => {
    expect(join(APP_SRC)).toBe(join(SRC, '/'))
    expect(isAppCode(appId('pages/Costs.tsx'))).toBe(true)
    expect(isAppCode(join(SRC, 'app', 'router.tsx'))).toBe(true)
    if (process.platform === 'win32') expect(isAppCode(appId('main.tsx').replace(/^./, (d) => (d === 'c' ? 'C' : 'c')))).toBe(true)
    expect(isAppCode(join(WEB, 'node_modules', 'react', 'index.js'))).toBe(false)
    expect(isAppCode(join(WEB, '..', 'site', 'src', 'pages', 'index.astro'))).toBe(false)
    expect(isAppCode(join(WEB, 'srcx', 'main.tsx'))).toBe(false)
    expect(isAppCode('/home/runner/work/other/src/main.tsx')).toBe(false)
    expect(isAppCode('C:/repo/node_modules/.pnpm/@tanstack+react-router@1/node_modules/@tanstack/react-router/src/link.tsx')).toBe(false)
  })

  it('sends only the app’s imports of react and react/jsx-runtime to the stand-in', () => {
    const { handler } = reactAsEsm().resolveId
    const app = appId('pages/Costs.tsx')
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
    expect(plugin.load.handler(plugin.resolveId.handler('react', app))).toContain('export const useState = m.useState')
    expect(plugin.load.handler(appId('main.tsx'))).toBeNull()
  })

  it('exports every name the app imports from React', () => {
    for (const entry of Object.keys(REACT_ENTRIES)) {
      const exported = new Set(reactExportNames(entry))
      const missing = [...namesImportedFrom(entry)].filter((n) => !exported.has(n))
      expect(missing, entry).toEqual([])
    }
    expect(reactExportNames('react/jsx-runtime').sort()).toEqual(['Fragment', 'jsx', 'jsxs'])
    // Reads every .ts/.tsx file under src/: about a second alone, several on a busy machine.
  }, 60_000)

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

  it('fails the build when the app’s imports did not reach the stand-in', () => {
    const plugin = reactAsEsm()
    const app = appId('main.tsx')
    plugin.buildStart()
    expect(() => plugin.buildEnd.call(context())).toThrow(/React trim did not apply.*react and react\/jsx-runtime/)
    plugin.load.handler(plugin.resolveId.handler('react', app))
    expect(() => plugin.buildEnd.call(context())).toThrow(/did not apply.*react\/jsx-runtime did not reach/)
    plugin.load.handler(plugin.resolveId.handler('react/jsx-runtime', app))
    expect(() => plugin.buildEnd.call(context())).not.toThrow()
    // A new build starts counting again; a build that already failed reports its own error only.
    plugin.buildStart()
    expect(() => plugin.buildEnd.call(context())).toThrow(/did not apply/)
    expect(() => plugin.buildEnd.call(context(), new Error('earlier'))).not.toThrow()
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
  const iconPath = (name) => join(ICONS, name).replaceAll('\\', '/')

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
    // About 2,500 .mjs files (2,197 icons with data in lucide-react 1.92.0): a few seconds alone, longer
    // beside the rest of the suite.
  }, 60_000)

  it('touches lucide-react icon modules only', () => {
    const { handler } = leanLucideIcons().transform
    const icon = readFileSync(join(ICONS, 'circle.mjs'), 'utf8')
    expect(LUCIDE_ICON.test('C:/repo/node_modules/.pnpm/lucide-react@1/node_modules/lucide-react/dist/esm/icons/circle.mjs')).toBe(true)
    expect(handler(icon, appId('components/icons.ts'))).toBeNull()
    expect(handler(icon, 'C:/repo/node_modules/lucide-react/dist/esm/Icon.mjs')).toBeNull()
    const out = handler.call(context(), icon, 'C:\\repo\\node_modules\\lucide-react\\dist\\esm\\icons\\circle.mjs')
    expect(out.map).toBeNull()
    expect(out.code).not.toContain('key:')
  })

  it('fails the build when no icon was trimmed, or an icon’s data no longer matches', () => {
    const plugin = leanLucideIcons()
    const icon = readFileSync(join(ICONS, 'circle.mjs'), 'utf8')
    plugin.buildStart()
    expect(() => plugin.buildEnd.call(context())).toThrow(/lucide-react icon trim did not apply.*no module matched/)
    plugin.transform.handler.call(context(), icon, iconPath('circle.mjs'))
    expect(() => plugin.buildEnd.call(context())).not.toThrow()
    // Icon data the trim cannot change (here: already trimmed) means lucide-react's format moved on.
    expect(() => plugin.transform.handler.call(context(), stripIconKeys(icon), iconPath('circle.mjs'))).toThrow(/no longer recognises/)
    // An alias module has no data of its own and is left as it is.
    let alias
    for (const f of files) {
      const code = readFileSync(join(ICONS, f), 'utf8')
      if (!code.includes('__iconData')) {
        alias = [f, code]
        break
      }
    }
    expect(alias, 'an alias icon module').toBeDefined()
    expect(plugin.transform.handler.call(context(), alias[1], iconPath(alias[0]))).toBeNull()
    plugin.buildStart()
    expect(() => plugin.buildEnd.call(context(), new Error('earlier'))).not.toThrow()
  })
})

describe('selectorWithoutShim', () => {
  it('sends the shim’s selector import to the React 18+ entry of the same package', async () => {
    const calls = []
    const ctx = context({ resolve: async (...args) => (calls.push(args), { id: 'resolved' }) })
    const { handler } = selectorWithoutShim().resolveId
    expect(await handler.call(ctx, SELECTOR_SHIM, '/x/node_modules/@tanstack/react-store/dist/useSelector.js')).toEqual({ id: 'resolved' })
    expect(calls).toEqual([['use-sync-external-store/with-selector', '/x/node_modules/@tanstack/react-store/dist/useSelector.js', { skipSelf: true }]])
    expect(await handler.call(ctx, 'use-sync-external-store/shim', '/x/a.js')).toBeNull()
    expect(await handler.call(ctx, 'react', '/x/a.js')).toBeNull()
  })

  it('the non-shim entry has the same hook, and React has the store hook the shim would fall back from', () => {
    // @tanstack/react-store comes with @tanstack/react-router; resolve it the way the router does.
    const fromRouter = createRequire(require.resolve('@tanstack/react-router/package.json'))
    const fromStore = createRequire(fromRouter.resolve('@tanstack/react-store/package.json'))
    expect(typeof fromStore('use-sync-external-store/with-selector').useSyncExternalStoreWithSelector).toBe('function')
    expect(typeof fromStore('use-sync-external-store/shim/with-selector').useSyncExternalStoreWithSelector).toBe('function')
    expect(typeof require('react').useSyncExternalStore).toBe('function')
  })

  it('fails the build when no import was sent to the React 18+ entry', async () => {
    const plugin = selectorWithoutShim()
    plugin.buildStart()
    expect(() => plugin.buildEnd.call(context())).toThrow(/selector trim did not apply/)
    // The package without the React 18+ entry: the import stays on the shim, and that counts as nothing.
    await plugin.resolveId.handler.call(context({ resolve: async () => null }), SELECTOR_SHIM, '/x/a.js')
    expect(() => plugin.buildEnd.call(context())).toThrow(/selector trim did not apply/)
    await plugin.resolveId.handler.call(context({ resolve: async () => ({ id: 'resolved' }) }), SELECTOR_SHIM, '/x/a.js')
    expect(() => plugin.buildEnd.call(context())).not.toThrow()
    plugin.buildStart()
    expect(() => plugin.buildEnd.call(context(), new Error('earlier'))).not.toThrow()
  })
})

describe('hook filters', () => {
  it('let through exactly what each handler acts on', () => {
    const app = appId('main.tsx')
    const specs = ['react', 'react/jsx-runtime', 'react/jsx-dev-runtime', 'react-dom', 'react-dom/client', 'reactive', SELECTOR_SHIM, 'use-sync-external-store/with-selector', 'use-sync-external-store/shim']
    const react = reactAsEsm()
    for (const s of specs) expect(react.resolveId.filter.id.test(s), s).toBe(react.resolveId.handler(s, app) !== null)
    expect(react.load.filter.id.test(react.resolveId.handler('react', app))).toBe(true)
    expect(react.load.filter.id.test(app)).toBe(false)
    const selector = selectorWithoutShim().resolveId
    for (const s of specs) expect(selector.filter.id.test(s), s).toBe(s === SELECTOR_SHIM)
    expect(leanLucideIcons().transform.filter.id).toBe(LUCIDE_ICON)
  })
})

describe('loadedOnDemandOnly', () => {
  const chunk = (name, imports = [], dynamicImports = []) => ({ type: 'chunk', name, fileName: `assets/${name}-x.js`, imports, dynamicImports })
  const bundle = (...chunks) => Object.fromEntries(chunks.map((c) => [c.fileName, c]))
  const run = (b) => loadedOnDemandOnly('AzureConnect').generateBundle.call(context(), {}, b)

  it('passes while the chunk is only loaded with import()', () => {
    expect(() =>
      run(bundle(chunk('index', [], ['assets/AzureConnect-x.js']), chunk('AzureConnect', ['assets/index-x.js']), chunk('ConnectInvite', ['assets/index-x.js'], ['assets/AzureConnect-x.js']))),
    ).not.toThrow()
  })

  it('fails the build when a chunk imports it statically, or when it is gone', () => {
    expect(() => run(bundle(chunk('index'), chunk('AzureConnect'), chunk('ConnectInvite', ['assets/AzureConnect-x.js', 'assets/index-x.js'])))).toThrow(
      /ConnectInvite import\(s\) the "AzureConnect" chunk statically/,
    )
    // The message names both causes: a group test that stopped matching one of its pages, and the
    // dependencies setting.
    expect(() => run(bundle(chunk('index'), chunk('AzureConnect'), chunk('AzureSetupAgain', ['assets/AzureConnect-x.js'])))).toThrow(
      /AzureSetupAgain import\(s\).*its test must still match every page.*includeDependenciesRecursively must stay false/,
    )
    expect(() => run(bundle(chunk('index'), chunk('ConnectInvite')))).toThrow(/no "AzureConnect" chunk/)
  })
})

describe('vite.config.ts', () => {
  it('runs the trims and the Azure chunk check in the production build, resolvers first', async () => {
    const { default: config } = await import('../vite.config.ts')
    const plugins = config.build.rolldownOptions.plugins
    expect(plugins.map((p) => p.name)).toEqual([...TRIMS, 'cloudoptics-loaded-on-demand-only:AzureConnect'])
    // Plugins here run after Vite's own resolver unless their resolveId hook asks to go first.
    const resolvers = plugins.filter((p) => p.resolveId)
    expect(resolvers.map((p) => p.name)).toEqual(['cloudoptics-react-as-esm', 'cloudoptics-selector-without-shim'])
    for (const p of resolvers) expect(p.resolveId.order, p.name).toBe('pre')
    const azure = config.build.rolldownOptions.output.codeSplitting.groups.find((g) => g.name === 'AzureConnect')
    expect(azure.includeDependenciesRecursively).toBe(false)
  })
})

describe('leanBuild', () => {
  it('is the three trims', () => {
    expect(leanBuild().map((p) => p.name)).toEqual(TRIMS)
  })
})
