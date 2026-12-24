// Astro integration (ADR-025): adds the four legal pages only when SITE_LEGAL_PAGES=on. They
// live in src/legal, outside src/pages, so a build with the switch off never compiles them and
// nothing can link to them. With SITE_LEGAL_APPROVED=on as well, the build refuses to run while
// any decision in src/data/legal.json is blank (docs/legal/decisions-for-pm.md).
//
// This is the only place the two switches are read. The result goes to src/config.ts as a Vite
// define, so the footer, the banner, noindex and the sitemap all see the same answer as the
// routes. Vite would also load .env files into import.meta.env; a .env file in the site's folder
// that sets a switch fails the build, because it would look as if it worked.
import { readdirSync, readFileSync, statSync } from 'node:fs'
import { DEFINE, LEGAL_PAGES, legalSwitches, unresolved } from '../src/legal/switch.mjs'

const SETS_SWITCH = /^\s*(?:export\s+)?SITE_LEGAL_\w*\s*=/m

/**
 * The .env files Vite reads from `root` (.env, .env.local, .env.production, ...) that set a
 * legal switch. `.env.example` is never loaded, so it is left alone.
 * @param {URL} root
 * @returns {string[]}
 */
export function envFilesSettingSwitches(root) {
  return readdirSync(root)
    .filter((name) => /^\.env(\..+)?$/.test(name) && name !== '.env.example')
    .filter((name) => statSync(new URL(name, root)).isFile())
    .filter((name) => SETS_SWITCH.test(readFileSync(new URL(name, root), 'utf8')))
    .sort()
}

/** @param {Record<string, string | undefined>} env */
export default function legalPages(env = process.env) {
  return {
    name: 'cloudoptics-legal-pages',
    hooks: {
      /**
       * @param {{
       *   config: { root: URL },
       *   injectRoute: (route: object) => void,
       *   updateConfig: (config: object) => void,
       *   logger: { info: (m: string) => void },
       * }} options
       */
      'astro:config:setup': ({ config, injectRoute, updateConfig, logger }) => {
        const stray = envFilesSettingSwitches(config.root)
        if (stray.length > 0) {
          throw new Error(
            `${stray.join(', ')} in apps/site sets SITE_LEGAL_*. The legal switches are read only from the build's ` +
              'environment (the Dockerfile ARG or the App Platform BUILD_TIME setting); remove the line.',
          )
        }
        const switches = legalSwitches(env)
        updateConfig({ vite: { define: { [DEFINE]: JSON.stringify(switches) } } })
        if (!switches.pages) {
          logger.info('legal pages left out (SITE_LEGAL_PAGES is not "on")')
          return
        }
        if (switches.approved) {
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
        logger.info(`legal pages built (${switches.approved ? 'approved' : 'draft, with the banner'})`)
      },
    },
  }
}
