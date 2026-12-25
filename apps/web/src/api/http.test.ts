import { afterEach, describe, expect, it, vi } from 'vitest'

import { HttpApi, parseRetryAfter } from './http'
import { adviceOff, groupGone, reportNotYet } from './deploy'
import { API_ERROR, httpError } from './deployShapes'
import { DETAIL, REPORT, askProblem, missing } from '../pages/applications/screenWords'
import { staffProblem } from '../pages/staff/StaffLayout'
import { ApiError, MFA_REQUIRED_MESSAGE, isRateLimited, rateLimitedMessage } from './types'

describe('HttpApi with an identity provider', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('sends the provider token and delegates sign-in and sign-out', async () => {
    const fetch = vi.fn(async () => new Response(JSON.stringify({ id: 'u1', memberships: [] }), { status: 200 }))
    vi.stubGlobal('fetch', fetch)
    const signIn = vi.fn(async () => {})
    const signOut = vi.fn()
    const api = new HttpApi('/api')
    api.attachProvider({ signedIn: true, getToken: async () => 'workos-token', signIn, signOut })

    expect(api.isSignedIn()).toBe(true)
    await api.me()
    expect(fetch).toHaveBeenCalledWith(
      '/api/v1/me',
      expect.objectContaining({ headers: expect.objectContaining({ authorization: 'Bearer workos-token' }) }),
    )
    await api.signIn('ignored@example.com')
    expect(signIn).toHaveBeenCalled()
    api.signOut()
    expect(signOut).toHaveBeenCalled()
  })

  it('keeps the session on a 401 when a provider owns it', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{"title":"Invalid or expired token"}', { status: 401 })))
    const signOut = vi.fn()
    const api = new HttpApi('/api')
    api.attachProvider({ signedIn: true, getToken: async () => 't', signIn: async () => {}, signOut })
    await expect(api.me()).rejects.toThrow('Invalid or expired token')
    expect(signOut).not.toHaveBeenCalled()
  })

  it('ends the provider session too when the account was deleted elsewhere', async () => {
    const problem = { title: 'This account has been deleted.', status: 401, code: 'account_deleted' }
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(problem), { status: 401 })))
    const signOut = vi.fn()
    const api = new HttpApi('/api')
    api.attachProvider({ signedIn: true, getToken: async () => 't', signIn: async () => {}, signOut })
    await expect(api.me()).rejects.toThrow('This account has been deleted.')
    expect(signOut).toHaveBeenCalledOnce()
  })
})

describe('HttpApi when a workspace requires MFA', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
    sessionStorage.clear()
  })

  it('reports mfa_required with a clear message and keeps the dev session', async () => {
    const problem = { title: 'This workspace requires multi-factor authentication.', status: 401, code: 'mfa_required' }
    const fetch = vi.fn(async (url: string) =>
      url.endsWith('/v1/dev/token')
        ? new Response(JSON.stringify({ accessToken: 'dev-token' }), { status: 200 })
        : new Response(JSON.stringify(problem), { status: 401 }),
    )
    vi.stubGlobal('fetch', fetch)
    const api = new HttpApi('/api')
    await api.signIn('ada@example.com')

    const error = await api.getTenant('t1').catch((e: unknown) => e)
    expect(error).toBeInstanceOf(ApiError)
    expect((error as ApiError).code).toBe('mfa_required')
    expect((error as ApiError).message).toBe(MFA_REQUIRED_MESSAGE)
    expect(api.isSignedIn()).toBe(true)
  })

  it('still signs out a dev session on other 401s', async () => {
    const fetch = vi.fn(async (url: string) =>
      url.endsWith('/v1/dev/token')
        ? new Response(JSON.stringify({ accessToken: 'dev-token' }), { status: 200 })
        : new Response(JSON.stringify({ title: 'Invalid or expired token' }), { status: 401 }),
    )
    vi.stubGlobal('fetch', fetch)
    const api = new HttpApi('/api')
    await api.signIn('ada@example.com')
    await expect(api.me()).rejects.toThrow('Invalid or expired token')
    expect(api.isSignedIn()).toBe(false)
  })
})

describe('HttpApi and the API rate limits and caching headers', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('turns a 429 into a clear rate-limited error with the wait', async () => {
    const problem = { title: 'Too many requests. Try again in 12 seconds.', status: 429, code: 'rate_limited' }
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(problem), { status: 429, headers: { 'retry-after': '12' } })))
    const api = new HttpApi('/api')
    api.attachProvider({ signedIn: true, getToken: async () => 't', signIn: async () => {}, signOut: () => {} })
    const error = await api.me().catch((e: unknown) => e)
    expect(isRateLimited(error)).toBe(true)
    expect((error as ApiError).retryAfter).toBe(12)
    expect((error as ApiError).code).toBe('rate_limited')
    expect((error as ApiError).message).toBe(rateLimitedMessage(12))
    expect(api.isSignedIn()).toBe(true)
  })

  it('keeps the Retry-After of a 503 busy', async () => {
    const problem = { title: 'The service is busy. Try again in a few seconds.', status: 503, code: 'busy' }
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(problem), { status: 503, headers: { 'retry-after': '5' } })))
    const api = new HttpApi('/api')
    api.attachProvider({ signedIn: true, getToken: async () => 't', signIn: async () => {}, signOut: () => {} })
    const error = (await api.me().catch((e: unknown) => e)) as ApiError
    expect(error.status).toBe(503)
    expect(error.code).toBe('busy')
    expect(error.retryAfter).toBe(5)
    expect(error.message).toBe(problem.title)
  })

  it('leaves conditional requests to the browser cache (default cache mode, no manual validators)', async () => {
    const fetch = vi.fn(async (_url: string, _init?: RequestInit) => new Response(JSON.stringify({ id: 'u1', memberships: [] }), { status: 200 }))
    vi.stubGlobal('fetch', fetch)
    const api = new HttpApi('/api')
    api.attachProvider({ signedIn: true, getToken: async () => 't', signIn: async () => {}, signOut: () => {} })
    await expect(api.me()).resolves.toEqual({ id: 'u1', memberships: [] })
    const init = fetch.mock.calls[0]?.[1]
    expect(init?.cache).toBeUndefined()
    expect(Object.keys(init?.headers ?? {})).not.toContain('if-none-match')
  })

  it('reads Retry-After as seconds or an HTTP date', () => {
    expect(parseRetryAfter('7')).toBe(7)
    expect(parseRetryAfter(null)).toBeUndefined()
    expect(parseRetryAfter('soon')).toBeUndefined()
    const now = Date.parse('2026-11-19T10:00:00Z')
    expect(parseRetryAfter('Thu, 19 Nov 2026 10:00:30 GMT', now)).toBe(30)
  })
})

describe('HttpApi application map calls', () => {
  afterEach(() => vi.unstubAllGlobals())

  function api(fetch: ReturnType<typeof vi.fn>) {
    vi.stubGlobal('fetch', fetch)
    const http = new HttpApi('/api')
    http.attachProvider({ signedIn: true, getToken: async () => 't', signIn: async () => {}, signOut: () => {} })
    return http
  }

  it('sends a body on a new link only when the map is wanted', async () => {
    const fetch = vi.fn(async (..._args: unknown[]) => new Response('{}', { status: 201 }))
    const http = api(fetch)
    await http.createIntent('t1')
    await http.createIntent('t1', { enableMap: true })
    const [plain, mapped] = fetch.mock.calls.map((c) => c[1] as RequestInit)
    expect(plain!.body).toBeUndefined()
    expect(mapped!.body).toBe('{"enableMap":true}')
  })

  it('uses the map routes', async () => {
    const fetch = vi.fn(async (..._args: unknown[]) => new Response('[]', { status: 200 }))
    const http = api(fetch)
    await http.mapCoverage('t1')
    await http.enableMap('t1', 'c1')
    await http.refreshMap('t1')
    expect(fetch.mock.calls.map((c) => [(c[1] as RequestInit).method, c[0]])).toEqual([
      ['GET', '/api/v1/tenants/t1/map/coverage'],
      ['POST', '/api/v1/tenants/t1/connections/c1/map/enable'],
      ['POST', '/api/v1/tenants/t1/map/refresh'],
    ])
  })
})

describe("HttpApi reads the API's own error bodies (PR #196 nits S1)", () => {
  afterEach(() => vi.unstubAllGlobals())

  it('the S5b-off 404 has only a detail; problem details have a title: each reads as what is missing', async () => {
    const off = await httpError(API_ERROR.adviceOff)
    expect(off).toBeInstanceOf(ApiError)
    expect((off as ApiError).message).toBe('Not available for this workspace.')
    expect(adviceOff(off)).toBe(true)
    // The staff pages show the API's words, not "Request failed (404)".
    expect(staffProblem(off)).toBe('Not available for this workspace.')
    const notYet = await httpError(API_ERROR.reportNotYet)
    expect(reportNotYet(notYet)).toBe(true)
    expect(adviceOff(notYet) || groupGone(notYet)).toBe(false)
    const gone = await httpError(API_ERROR.groupGone)
    expect(groupGone(gone)).toBe(true)
    expect(adviceOff(gone) || reportNotYet(gone)).toBe(false)
    // The screens' lines for them (OptionDetail and Report share missing()).
    expect(missing(off, DETAIL.notFound)).toBe(DETAIL.adviceOff)
    expect(missing(notYet, DETAIL.notFound)).toBe(REPORT.notYet)
    expect(missing(gone, DETAIL.notFound)).toBe(DETAIL.groupGone)
    expect(missing(await httpError(API_ERROR.optionGone), DETAIL.notFound)).toBe(DETAIL.notFound)
  })

  it('a title wins over a detail; a detail that is not text (a validation list) is not a message', async () => {
    expect(((await httpError([404, { title: 'Group not found', detail: 'other' }])) as ApiError).message).toBe('Group not found')
    expect(((await httpError([422, { detail: [{ loc: ['body'], msg: 'x' }] }])) as ApiError).message).toBe('Request failed (422)')
  })
})

describe("an ask #199 refuses (askProblem): the API's title first, our line only without one", () => {
  it('both 409s show their titles; a 409 without a title reads by its code, else a general line', async () => {
    const rejected = await httpError(API_ERROR.buildRejected)
    expect((rejected as ApiError).code).toBeUndefined()
    expect(askProblem(rejected)).toBe("Cloudboosta reviewed this and doesn't recommend it, so we won't build it.")
    const withdrawn = await httpError(API_ERROR.buildWithdrawn)
    expect((withdrawn as ApiError).code).toBe('build_withdrawn')
    expect(askProblem(withdrawn)).toBe(API_ERROR.buildWithdrawn[1].title)
    // Bodies without a title: the code picks our line, and with no code a general one.
    expect(askProblem(await httpError([409, { code: 'build_withdrawn' }]))).toBe(DETAIL.askWithdrawn)
    expect(askProblem(await httpError([409, {}]))).toBe(DETAIL.askRefused)
    expect(askProblem(await httpError(API_ERROR.itemGone))).toBe(DETAIL.askGone)
  })
})
