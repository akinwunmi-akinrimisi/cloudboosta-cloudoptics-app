// The app's Content-Security-Policy is a <meta> in index.html. The build keeps it, adds the API's
// origin to connect-src when the API is on another origin (E2E, local), and fails if the page it
// writes has an inline script (the policy allows none). The dev server drops it: its React refresh
// preamble is an inline script.
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

import { contentSecurityPolicy, policyOf } from './content-security-policy.mjs'

const INDEX = readFileSync(resolve(process.cwd(), 'index.html'), 'utf8') // vitest runs in apps/web
const BUILT = INDEX.replace(
  '<script type="module" src="/src/main.tsx"></script>',
  '<script type="module" crossorigin src="/app/assets/index-abc.js"></script>',
)
const build = (plugin, html) => {
  const errors = []
  const out = plugin.transformIndexHtml.handler.call({ error: (m) => errors.push(m) }, html, { filename: 'index.html' })
  if (errors.length) throw new Error(errors.join('\n'))
  return out
}

describe('contentSecurityPolicy', () => {
  it('index.html carries the policy: same origin only, no inline script, WorkOS for sign-in', () => {
    const policy = policyOf(INDEX)
    expect(policy).toMatch(/(^|; )default-src 'self'(;|$)/)
    expect(policy).toMatch(/(^|; )script-src 'self'(;|$)/)
    expect(policy).toMatch(/(^|; )object-src 'none'(;|$)/)
    expect(policy).toMatch(/(^|; )base-uri 'self'(;|$)/)
    expect(policy).toMatch(/(^|; )connect-src 'self' https:\/\/api\.workos\.com(;|$)/)
    expect(policy).not.toMatch(/unsafe-eval/)
    expect(policy).not.toMatch(/script-src[^;]*unsafe-inline/)
  })

  it('keeps the policy as written when the API is on the same origin (staging: /api)', () => {
    expect(policyOf(build(contentSecurityPolicy('/api'), BUILT))).toBe(policyOf(INDEX))
    expect(policyOf(build(contentSecurityPolicy(undefined), BUILT))).toBe(policyOf(INDEX))
  })

  it("adds another origin's API to connect-src, its origin only", () => {
    const policy = policyOf(build(contentSecurityPolicy('http://127.0.0.1:8000/v1/'), BUILT))
    expect(policy).toMatch(/(^|; )connect-src 'self' https:\/\/api\.workos\.com http:\/\/127\.0\.0\.1:8000(;|$)/)
    expect(policy.replace(' http://127.0.0.1:8000', '')).toBe(policyOf(INDEX))
  })

  it('fails the build on an inline script, or when the policy is missing', () => {
    const inline = BUILT.replace('</head>', '<script>window.x = 1</script></head>')
    expect(() => build(contentSecurityPolicy('/api'), inline)).toThrow(/inline script/)
    const none = BUILT.replace(/<meta http-equiv="Content-Security-Policy"[^>]*>/, '')
    expect(() => build(contentSecurityPolicy('/api'), none)).toThrow(/Content-Security-Policy/)
  })

  it('the dev server serves the page without it', () => {
    const plugin = contentSecurityPolicy('/api')
    const out = plugin.transformIndexHtml.handler.call({}, INDEX, { filename: 'index.html', server: {} })
    expect(out).not.toMatch(/http-equiv="Content-Security-Policy"/)
    expect(out).toMatch(/<div id="root">/)
  })
})
