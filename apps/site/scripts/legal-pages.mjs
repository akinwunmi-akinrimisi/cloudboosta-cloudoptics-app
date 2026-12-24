// Astro integration (ADR-025): adds the four legal pages only when SITE_LEGAL_PAGES=on. They
// live in src/legal, outside src/pages, so a build with the switch off never compiles them and
// nothing can link to them. With SITE_LEGAL_APPROVED=on as well, the build refuses to run while
// any decision in src/data/legal.json is blank (docs/legal/decisions-for-pm.md).
import { readFileSync } from 'node:fs'
import { LEGAL_PAGES, legalSwitches, unresolved } from '../src/legal/switch.mjs'

/** @param {Record<string, string | undefined>} env */
export default function legalPages(env = process.env) {
  return {
    name: 'cloudoptics-legal-pages',
    hooks: {
      /** @param {{ config: { root: URL }, injectRoute: (route: object) => void, logger: { info: (m: string) => void } }} options */
      'astro:config:setup': ({ config, injectRoute, logger }) => {
        const { pages, approved } = legalSwitches(env)
        if (!pages) {
          logger.info('legal pages left out (SITE_LEGAL_PAGES is not "on")')
          return
        }
        if (approved) {
          const { decisions } = JSON.parse(readFileSync(new URL('src/data/legal.json', config.root), 'utf8'))
          const open = unresolved(decisions)
          if (open.length > 0) {
            throw new Error(
              `SITE_LEGAL_APPROVED=on but ${open.length} decision(s) are blank: ${open.join(', ')}. ` +
                'Fill them in apps/site/src/data/legal.json (docs/legal/decisions-for-pm.md).',
            )
          }
        }
        for (const p of LEGAL_PAGES) {
          injectRoute({ pattern: p.path, entrypoint: new URL(`src/legal/${p.file}`, config.root), prerender: true })
        }
        logger.info(`legal pages built (${approved ? 'approved' : 'draft, with the banner'})`)
      },
    },
  }
}
