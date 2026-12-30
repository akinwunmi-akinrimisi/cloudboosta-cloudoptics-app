// Build-only trims: the same app in fewer bytes (BUNDLE-2). They run in `vite build` only: plugins in
// build.rolldownOptions.plugins work "the same as a Vite plugin with `enforce: 'post'` and
// `apply: 'build'`" (vite.dev/guide/api-plugin, read 30 Dec 2026), so dev, tests and what
// scripts/check-bundle-size.mjs counts are unchanged. Each one keeps behaviour, wording and markup as
// they are:
//
// 1. reactAsEsm: React ships as CommonJS, so the bundler reads each named import of the app's code
//    through the module object on every call: `(0,r.useState)(…)`, `(0,j.jsx)(…)`, some 4,600 times.
//    The app's own imports of `react` and `react/jsx-runtime` go to a small ES module instead that
//    reads each export once (`export const jsx = m.jsx`), so the calls are plain `jsx(…)`. They are the
//    same functions: React sets its exports once and never reassigns them. Libraries import React as
//    before (doing the same for them saves nothing measurable).
// 2. leanLucideIcons: each path of a lucide-react icon carries a hash-like `key` (about 300 in the app,
//    hard to compress). React uses a key to match list items that move between renders; an icon's
//    paths never move, and with no key React matches by position (react.dev/learn/rendering-lists).
//    Only React's development build warns about a missing key, and this runs in the production build
//    only. Also blanks `__iconData.node;`, a statement with no effect in every icon module. The text is
//    replaced by spaces of the same length, so nothing moves and the source map stays right: "If the
//    transformation does not move code, you can preserve existing sourcemaps by setting this to `null`"
//    (rolldown.rs/reference/Interface.SourceDescription, read 30 Dec 2026).
// 3. selectorWithoutShim: @tanstack/react-store imports `use-sync-external-store/shim/with-selector`.
//    The shim is for React before 18 and uses React's own useSyncExternalStore when there is one
//    (reactwg/react-18#86); `use-sync-external-store/with-selector` is the same selector code without
//    the shim, for React 18 and later. React is 19 here.
//
// Plugins from build.rolldownOptions.plugins run after Vite's own resolver, which would send `react`
// to React's CommonJS file and the shim import to the shim. Their resolveId hooks therefore use
// `order: 'pre'` to run first (rollupjs.org/plugin-development, "order"); lean-build.test.mjs checks it.
// Hook filters let Rolldown skip calling a hook for other modules (rolldown.rs/apis/plugin-api/hook-filters,
// read 30 Dec 2026); each handler repeats its check, as that page advises.
//
// Guards: a trim that stops applying (a library moves a file, a hook loses `order: 'pre'`, the wiring
// goes) changes nothing a user sees and only gives the bytes back, so each trim counts what it did and
// fails the build when it did nothing. loadedOnDemandOnly guards vite.config.ts's AzureConnect group.

import { createRequire } from 'node:module'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const require = createRequire(import.meta.url)

/** The web app's own source folder, apps/web/src (with a trailing separator). */
export const APP_SRC = join(dirname(fileURLToPath(import.meta.url)), '..', 'src', '/')

// Paths compared with forward slashes, and without case on Windows (a drive letter can be c: or C:).
const comparable = (p) => {
  const s = p.replaceAll('\\', '/')
  return process.platform === 'win32' ? s.toLowerCase() : s
}
const APP_SRC_PREFIX = comparable(APP_SRC).replace(/\/?$/, '/')

/** Whether a module is the web app's own code (under apps/web/src), not a library's or another package's. */
export function isAppCode(id) {
  return comparable(id).startsWith(APP_SRC_PREFIX)
}

const fail = (trim, what) =>
  `lean-build (scripts/lean-build.mjs): the ${trim} trim did not apply in this build: ${what}. It only ` +
  'saves bytes; update it for the change, or remove it and its line in this file.'

/** The React entries the app's code imports, and the production file that defines their exports. */
export const REACT_ENTRIES = {
  react: 'cjs/react.production.js',
  'react/jsx-runtime': 'cjs/react-jsx-runtime.production.js',
}

const PREFIX = '\0cloudoptics-react-esm:'

/** The names an entry exports, read from React's own production file so new exports need no change here. */
export function reactExportNames(entry) {
  const root = dirname(require.resolve('react/package.json'))
  return Object.keys(require(join(root, REACT_ENTRIES[entry]))).filter((n) => n !== 'default' && /^[A-Za-z_$][\w$]*$/.test(n))
}

/** The ES module that stands for a React entry in the app's code. */
export function reactEsmModule(entry, names = reactExportNames(entry)) {
  const spec = JSON.stringify(entry)
  return [
    `import * as m from ${spec}`,
    `export { default } from ${spec}`,
    ...names.map((n) => `export const ${n} = m.${n}`),
    '',
  ].join('\n')
}

export function reactAsEsm() {
  const loaded = new Set()
  return {
    name: 'cloudoptics-react-as-esm',
    buildStart() {
      loaded.clear()
    },
    resolveId: {
      // Before Vite's resolver, which would send the import to React's CommonJS file.
      order: 'pre',
      filter: { id: /^react(\/jsx-runtime)?$/ },
      handler(source, importer) {
        if (!Object.hasOwn(REACT_ENTRIES, source) || !importer || !isAppCode(importer)) return null
        return PREFIX + source
      },
    },
    load: {
      filter: { id: /^\0cloudoptics-react-esm:/ },
      handler(id) {
        if (!id.startsWith(PREFIX)) return null
        const entry = id.slice(PREFIX.length)
        loaded.add(entry)
        return reactEsmModule(entry)
      },
    },
    buildEnd(error) {
      const missing = Object.keys(REACT_ENTRIES).filter((e) => !loaded.has(e))
      if (!error && missing.length) this.error(fail('React', `the app's imports of ${missing.join(' and ')} did not reach the stand-in`))
    },
  }
}

/** A lucide-react icon module (dist/esm/icons/<name>.mjs). */
export const LUCIDE_ICON = /[\\/]lucide-react[\\/]dist[\\/]esm[\\/]icons[\\/][\w-]+\.mjs$/

const blank = (s) => s.replace(/[^\n]/g, ' ')

/** An icon module without its paths' React keys or the `__iconData.node;` statement, same length. */
export function stripIconKeys(code) {
  return code.replace(/,\s*key: "[\w-]*"/g, blank).replace(/^__iconData\.node;$/m, blank)
}

export function leanLucideIcons() {
  let trimmed = 0
  return {
    name: 'cloudoptics-lean-lucide-icons',
    buildStart() {
      trimmed = 0
    },
    transform: {
      filter: { id: LUCIDE_ICON },
      handler(code, id) {
        if (!LUCIDE_ICON.test(id)) return null
        const out = stripIconKeys(code)
        if (out === code) {
          // An alias module re-exports another icon and has no data; an icon with data always has keys.
          if (code.includes('__iconData')) this.error(fail('lucide-react icon', `${id} has icon data the trim no longer recognises`))
          return null
        }
        trimmed += 1
        // Nothing moved (same length, same lines): the existing source map still holds.
        return { code: out, map: null }
      },
    },
    buildEnd(error) {
      if (!error && trimmed === 0) this.error(fail('lucide-react icon', 'no module matched dist/esm/icons/<name>.mjs'))
    },
  }
}

export const SELECTOR_SHIM = 'use-sync-external-store/shim/with-selector'

export function selectorWithoutShim() {
  let redirected = 0
  return {
    name: 'cloudoptics-selector-without-shim',
    buildStart() {
      redirected = 0
    },
    resolveId: {
      // Before Vite's resolver, which would resolve the shim itself.
      order: 'pre',
      filter: { id: /^use-sync-external-store\/shim\/with-selector$/ },
      async handler(source, importer) {
        if (source !== SELECTOR_SHIM || !importer) return null
        // skipSelf (default true) keeps this hook out of its own lookup
        // (rolldown.rs/reference/Interface.PluginContextResolveOptions, read 30 Dec 2026).
        const resolved = await this.resolve('use-sync-external-store/with-selector', importer, { skipSelf: true })
        if (resolved) redirected += 1
        return resolved
      },
    },
    buildEnd(error) {
      if (!error && redirected === 0) this.error(fail('use-sync-external-store selector', `no import of ${SELECTOR_SHIM} was sent to the React 18+ entry`))
    },
  }
}

/** The three trims, for build.rolldownOptions.plugins. */
export function leanBuild() {
  return [reactAsEsm(), leanLucideIcons(), selectorWithoutShim()]
}

/**
 * Fails the build if any chunk imports the named chunk statically, or if there is no such chunk. A
 * chunk made by a code-splitting group must stay loaded only with import(), when its page opens, so no
 * other page downloads it with its own code; a module a page shares with the group's pages could
 * otherwise pull the chunk into that page without any other check noticing.
 */
export function loadedOnDemandOnly(chunkName) {
  return {
    name: `cloudoptics-loaded-on-demand-only:${chunkName}`,
    generateBundle(_options, bundle) {
      const chunks = Object.values(bundle).filter((c) => c.type === 'chunk')
      const target = chunks.find((c) => c.name === chunkName)
      if (!target) {
        this.error(`loadedOnDemandOnly (scripts/lean-build.mjs): no "${chunkName}" chunk in this build; update or remove its code-splitting group and this check in vite.config.ts.`)
        return
      }
      const importers = chunks.filter((c) => c.imports.includes(target.fileName)).map((c) => c.name)
      if (importers.length) {
        this.error(
          `loadedOnDemandOnly (scripts/lean-build.mjs): ${importers.join(', ')} import(s) the "${chunkName}" chunk ` +
            'statically, so it downloads with them. Check its code-splitting group in vite.config.ts: its test must ' +
            'still match every page that belongs in the chunk (a page it no longer matches imports the chunk ' +
            'statically), and includeDependenciesRecursively must stay false.',
        )
      }
    },
  }
}
