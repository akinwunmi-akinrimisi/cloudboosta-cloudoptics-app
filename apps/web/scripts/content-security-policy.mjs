// The app's Content-Security-Policy (OWASP ASVS 4.0.3 14.4.3; MDN CSP) is the <meta> in index.html,
// so it ships with the page wherever the page is served: App Platform's static sites cannot send
// response headers. A <meta> policy cannot carry frame-ancestors; the API's own responses send
// `frame-ancestors 'none'` (apps/api main.py SecurityHeaders).
//
// The build keeps the policy as written, adds the API's origin to connect-src when VITE_API_URL is
// absolute (E2E and local builds call the API on another origin; staging calls /api on its own), and
// fails if the page it writes has an inline script, which the policy would block. The dev server
// drops the policy: its React refresh preamble is an inline script.
const META = /<meta http-equiv="Content-Security-Policy" content="([^"]*)"\s*\/?>\s*/

export function policyOf(html) {
  return META.exec(html)?.[1] ?? null
}

function apiOrigin(apiUrl) {
  if (!apiUrl || !/^https?:\/\//.test(apiUrl)) return null
  return new URL(apiUrl).origin
}

export function contentSecurityPolicy(apiUrl = process.env.VITE_API_URL) {
  return {
    name: 'cloudoptics-content-security-policy',
    transformIndexHtml: {
      order: 'post',
      handler(html, ctx) {
        if (ctx.server) return html.replace(META, '')
        const policy = policyOf(html)
        if (policy === null) {
          this.error('index.html has no Content-Security-Policy <meta>')
          return html
        }
        const inline = [...html.matchAll(/<script\b([^>]*)>/g)].filter(([, attrs]) => !/\bsrc=/.test(attrs))
        if (inline.length) {
          this.error(`the page has an inline script, which its Content-Security-Policy blocks: ${inline[0][0]}`)
          return html
        }
        const origin = apiOrigin(apiUrl)
        if (!origin) return html
        const widened = policy.replace(/(^|; )connect-src ([^;]*)/, (_, lead, sources) => `${lead}connect-src ${sources} ${origin}`)
        return html.replace(policy, widened)
      },
    },
  }
}
