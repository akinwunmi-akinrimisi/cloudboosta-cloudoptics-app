// Build guard: the demo API (src/api/demo*.ts and its sample data, built only with
// VITE_API_MODE=demo) must not be rendered into any chunk of the real app. Tree-shaking drops it
// today because `import.meta.env.VITE_API_MODE === 'demo'` is replaced by a constant; this fails the
// build the day an import of it escapes that condition. It looks at what is rendered, not at what is
// parsed: the module is always parsed, and a removed one renders 0 bytes.
export const DEMO_MODULE = /[\\/]src[\\/]api[\\/]demo[^\\/]*\.ts$/

// `isDemo` reads process.env only. A VITE_API_MODE=demo set in a .env file does not count here, so
// that demo build fails loudly (its demo modules are "found in the app build"): the safe direction,
// since a real build can never skip the check by accident. Set it in the environment, as CI does.
export function forbidDemoApi(isDemo = process.env.VITE_API_MODE === 'demo') {
  return {
    name: 'cloudoptics-forbid-demo-api',
    apply: 'build',
    // The demo modules build tables with calls at the top level (`.toFixed`, `Array.from`, `new Set`),
    // which tree-shaking must keep as possible side effects even when nothing uses the table: about 7 KB
    // of demo code stayed in the app. They have no side effects that matter, so say so.
    transform(code, id) {
      if (isDemo || !DEMO_MODULE.test(id)) return null
      return { code, map: null, moduleSideEffects: false }
    },
    generateBundle(_options, bundle) {
      if (isDemo) return
      const found = []
      for (const item of Object.values(bundle)) {
        if (item.type !== 'chunk') continue
        for (const [id, rendered] of Object.entries(item.modules ?? {})) {
          const bytes = typeof rendered === 'number' ? rendered : rendered.renderedLength
          if (DEMO_MODULE.test(id) && bytes > 0) found.push(`${id.replace(/^.*[\\/]src[\\/]/, 'src/')} in ${item.fileName}`)
        }
      }
      if (found.length) {
        this.error(`Demo-only code is in the app build (it belongs to VITE_API_MODE=demo only):\n  ${found.join('\n  ')}`)
      }
    },
  }
}
