// Build-only trims: the same app in fewer bytes (BUNDLE-2). They run in `vite build` only, from
// build.rolldownOptions.plugins in vite.config.ts; dev, tests and what scripts/check-bundle-size.mjs
// counts are unchanged. Each one keeps behaviour, wording and markup as they are:
//
// 1. reactAsEsm: React ships as CommonJS, so the bundler reads each named import of the app's code
//    through the module object on every call: `(0,r.useState)(…)`, `(0,j.jsx)(…)`, some 4,600 times.
//    The app's own imports of `react` and `react/jsx-runtime` go to a small ES module instead that
//    reads each export once (`export const jsx = m.jsx`), so the calls are plain `jsx(…)`. They are the
//    same functions: React sets its exports once and never reassigns them. Libraries import React as
//    before (doing the same for them saves nothing measurable).
// 2. leanLucideIcons: each path of a lucide-react icon carries a random `key` (about 330 in the app,
//    hard to compress). React uses a key to match list items that move between renders; an icon's
//    paths never move, and with no key React matches by position (react.dev/learn/rendering-lists).
//    Only React's development build warns about a missing key, and this runs in the production build
//    only. Also blanks `__iconData.node;`, a statement with no effect in every icon module. The text is
//    replaced by spaces of the same length, so nothing moves and source maps stay right.
// 3. selectorWithoutShim: @tanstack/react-store imports `use-sync-external-store/shim/with-selector`.
//    The shim is for React before 18 and uses React's own useSyncExternalStore when there is one
//    (reactwg/react-18#86); `use-sync-external-store/with-selector` is the same selector code without
//    the shim, for React 18 and later. React is 19 here.

import { createRequire } from 'node:module'
import { dirname, join } from 'node:path'

const require = createRequire(import.meta.url)

/** The web app's own modules (apps/web/src), not a library's. */
export const APP_CODE = /^(?!.*[\\/]node_modules[\\/]).*[\\/]src[\\/]/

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
  return {
    name: 'cloudoptics-react-as-esm',
    resolveId: {
      // Before Vite's resolver, which would send the import to React's CommonJS file.
      order: 'pre',
      handler(source, importer) {
        if (!Object.hasOwn(REACT_ENTRIES, source) || !importer || !APP_CODE.test(importer)) return null
        return PREFIX + source
      },
    },
    load(id) {
      if (!id.startsWith(PREFIX)) return null
      return reactEsmModule(id.slice(PREFIX.length))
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
  return {
    name: 'cloudoptics-lean-lucide-icons',
    transform(code, id) {
      if (!LUCIDE_ICON.test(id)) return null
      const out = stripIconKeys(code)
      // Nothing moved (same length, same lines): the existing source map still holds.
      return out === code ? null : { code: out, map: null }
    },
  }
}

export const SELECTOR_SHIM = 'use-sync-external-store/shim/with-selector'

export function selectorWithoutShim() {
  return {
    name: 'cloudoptics-selector-without-shim',
    resolveId: {
      order: 'pre',
      handler(source, importer) {
        if (source !== SELECTOR_SHIM || !importer) return null
        return this.resolve('use-sync-external-store/with-selector', importer, { skipSelf: true })
      },
    },
  }
}

/** The three trims, for build.rolldownOptions.plugins. */
export function leanBuild() {
  return [reactAsEsm(), leanLucideIcons(), selectorWithoutShim()]
}
