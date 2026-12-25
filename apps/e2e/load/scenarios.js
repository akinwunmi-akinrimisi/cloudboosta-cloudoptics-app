// k6 scenarios for PRD v2 3a-2 and the §8 performance bar (ADR-028, docs/11g RB-24):
// "Overview loads in under 2 seconds for 13 months of data at 3 times expected volume".
//
//   SCENARIO=load-3x   the model's 3x peak minute (workload.json), ramped up, held, ramped down;
//                      no busy answer and the wait for a database connection p95 < 250 ms
//   SCENARIO=soak-24h  the expected peak-hour rate for 24 hours, with drift and pool probes
//   SCENARIO=spike     twice the 3x peak minute, all Overview, from nothing in 10 seconds
//   SCENARIO=smoke     one minute at the 3x rate: checks the script and the stack (CI, local)
//   SCENARIO=signin    signs every user in once (GET /v1/me creates their user row) and stops
//
// The rates and the pages come from workload.json, which the workload model writes
// (`uv run python -m cloudoptics.perf.workload --write`; a test keeps the two the same).
// One iteration is one page view: the page's requests in the waves the web app sends them.
//
// Environment:
//   BASE_URL         API address (default http://127.0.0.1:8000)
//   WORKSPACES_FILE  the seeder's manifest: [{ "tenantId", "tier", "emails": [...] }]
//   AUTH             dev (default): /v1/dev/token, local and CI only
//                    workos: staging; WORKOS_CLIENT_ID, WORKOS_API_KEY and LOAD_TEST_PASSWORD
//                    (the test users' password) sign each email in with the password grant;
//                    tokens are refreshed before they expire
//   DURATION         how long the plateau lasts (load-3x 10m, soak-24h 24h, spike 3m, smoke 1m)
//   RATE_FACTOR      multiplies every page-view rate (default 1)
//
// Never prints a token, a password or a response body.

import { check, fail } from 'k6'
import encoding from 'k6/encoding'
import exec from 'k6/execution'
import http from 'k6/http'
import { Counter, Rate, Trend } from 'k6/metrics'
import { dbWaitMs, header, isBusy, lacksDbWait } from './server-timing.js'

const BASE = (__ENV.BASE_URL || 'http://127.0.0.1:8000').replace(/\/$/, '')
const SCENARIO = __ENV.SCENARIO || 'smoke'
const AUTH = __ENV.AUTH || 'dev'
const FACTOR = Number(__ENV.RATE_FACTOR || 1)
const MODEL = JSON.parse(open('./workload.json'))
if (!__ENV.WORKSPACES_FILE) throw new Error('WORKSPACES_FILE (the seeder manifest) is required')
const WORKSPACES = JSON.parse(open(__ENV.WORKSPACES_FILE))
if (!WORKSPACES.length) throw new Error('WORKSPACES_FILE lists no workspaces')
const XL = WORKSPACES.filter((w) => w.tier === 'xl')
const EMAILS = [...new Set(WORKSPACES.flatMap((w) => w.emails))]

const overviewMs = new Trend('overview_ms', true)
// The XL workspace's Overview loaded twice in setup(), before any load (RB-24 step 9).
const xlSetupMs = new Trend('xl_setup_overview_ms', true)
const pageMs = new Trend('page_ms', true)
const probeMs = new Trend('probe_ms', true)
const probeFailed = new Rate('probe_failed')
const authFailed = new Rate('auth_failed')
// PR #203 (ADR-029 §9): every response of a request that took a database connection says how
// long it waited for one (Server-Timing: db-wait;dur=<ms>), and a request that waited 5 s gets a
// 503 "busy" problem (ADR-029 §4). Both are read from every response the API sends.
const dbWait = new Trend('db_wait_ms', true)
const busyAnswers = new Counter('busy_answers')
// The 2xx answers that came without their db-wait (the #217 review): an empty db_wait_ms would
// pass its p95 threshold on no data. A busy 503 is not counted: it never got a connection
// (busy_answers counts it). Since 3a-HOLD-2 (PR #221) its failed wait is in its db-wait, so
// db_wait_ms has it; a job queue's busy shows only the request connection's wait (ADR-028 §5).
const dbWaitMissing = new Rate('db_wait_missing')

/** Records one API response's wait for its connection, whether it was a busy answer (0 or 1, so
 * the counter is in every summary, at 0 when there was none) and, for a request that takes a
 * database connection (`connects`), whether a 2xx answer lacked its db-wait. */
function observe(res, tags, connects = true) {
  const timing = header(res.headers, 'Server-Timing')
  const waited = dbWaitMs(timing)
  if (waited !== null) dbWait.add(waited, tags)
  busyAnswers.add(isBusy(res.status, res.body) ? 1 : 0, tags)
  if (connects) dbWaitMissing.add(lacksDbWait(res.status, timing), tags)
}

// --- the plan ---------------------------------------------------------------------------------

function seconds(text) {
  const units = { s: 1, m: 60, h: 3600 }
  let total = 0
  for (const [, n, u] of String(text).matchAll(/(\d+)([smh])/g)) total += Number(n) * units[u]
  if (!total) throw new Error(`cannot read the duration ${text}`)
  return total
}

const RATES = MODEL.rates // page views a minute
const DEFAULTS = { 'load-3x': '10m', 'soak-24h': '24h', spike: '3m', smoke: '1m', signin: '1s' }
if (!(SCENARIO in DEFAULTS)) throw new Error(`unknown SCENARIO ${SCENARIO}`)
const PLATEAU = __ENV.DURATION || DEFAULTS[SCENARIO]
const RAMP_UP = { 'load-3x': 120, 'soak-24h': 300, spike: 10, smoke: 0, signin: 0 }[SCENARIO]
const RAMP_DOWN = { 'load-3x': 60, 'soak-24h': 0, spike: 10, smoke: 0, signin: 0 }[SCENARIO]
const TOTAL = RAMP_UP + seconds(PLATEAU) + RAMP_DOWN
// Soak windows (cloudoptics.perf.soak): the first hour after warm-up against the last hour.
const WARMUP = SCENARIO === 'soak-24h' ? Math.min(600, TOTAL / 4) : 0
const WINDOW = Math.min(3600, (TOTAL - WARMUP) / 2)

function rate(perMinute) {
  return Math.max(1, Math.round(perMinute * FACTOR))
}

const views = {
  'load-3x': {
    executor: 'ramping-arrival-rate',
    startRate: 0,
    timeUnit: '1m',
    stages: [
      { duration: `${RAMP_UP}s`, target: rate(RATES.load3xPeakMinute) },
      { duration: PLATEAU, target: rate(RATES.load3xPeakMinute) },
      { duration: `${RAMP_DOWN}s`, target: 0 },
    ],
  },
  'soak-24h': {
    executor: 'ramping-arrival-rate',
    startRate: 0,
    timeUnit: '1m',
    stages: [
      { duration: `${RAMP_UP}s`, target: rate(RATES.expectedPeakHour) },
      { duration: PLATEAU, target: rate(RATES.expectedPeakHour) },
    ],
  },
  spike: {
    executor: 'ramping-arrival-rate',
    startRate: 0,
    timeUnit: '1m',
    stages: [
      { duration: `${RAMP_UP}s`, target: rate(2 * RATES.load3xPeakMinute) },
      { duration: PLATEAU, target: rate(2 * RATES.load3xPeakMinute) },
      { duration: `${RAMP_DOWN}s`, target: 0 },
    ],
  },
  smoke: {
    executor: 'constant-arrival-rate',
    rate: rate(RATES.load3xPeakMinute),
    timeUnit: '1m',
    duration: PLATEAU,
  },
}

const scenarios = {}
if (SCENARIO === 'signin') {
  scenarios.signin = { executor: 'shared-iterations', vus: 1, iterations: 1, exec: 'signedIn' }
} else {
  scenarios.views = {
    ...views[SCENARIO],
    preAllocatedVUs: 10,
    maxVUs: 100,
    exec: SCENARIO === 'spike' ? 'overview' : 'pageView',
    gracefulStop: '30s',
  }
  // The largest workspace is one of 241: at the model's mix it would get a handful of page
  // views, too few for a p95. It gets its own steady Overview stream (2 a minute).
  if (XL.length && SCENARIO !== 'spike') {
    scenarios.xl = {
      executor: 'constant-arrival-rate',
      rate: 2,
      timeUnit: '1m',
      duration: `${TOTAL}s`,
      preAllocatedVUs: 2,
      maxVUs: 10,
      exec: 'overviewXl',
      gracefulStop: '30s',
    }
  }
  // /readyz checks a connection out of the API's pool: a leaking or saturated pool shows here
  // first (the pool timeout is 30 s).
  scenarios.probe = {
    executor: 'constant-arrival-rate',
    rate: 6,
    timeUnit: '1m',
    duration: `${TOTAL}s`,
    preAllocatedVUs: 1,
    maxVUs: 3,
    exec: 'probe',
  }
}

// Each scenario's page views, for the 1% dropped-iterations allowance.
function planned() {
  if (SCENARIO === 'signin') return 1
  const minutes = TOTAL / 60
  const peak = { 'load-3x': RATES.load3xPeakMinute, 'soak-24h': RATES.expectedPeakHour, spike: 2 * RATES.load3xPeakMinute, smoke: RATES.load3xPeakMinute }[SCENARIO]
  return Math.ceil(rate(peak) * minutes + 2 * minutes + 6 * minutes)
}

// PRD v2 §8: the whole Overview (three waves of requests) in under 2 seconds, for a user in
// Lagos. k6 runs on a GitHub-hosted runner about 70 ms from London instead of 150 ms, so a
// Lagos user waits about 240 ms more over the three waves: k6 checks 1,750 ms (workload.json
// runnerBarMs; ADR-028 §5, A9 and A12).
const RUNNER_BAR = MODEL.runnerBarMs
if (!RUNNER_BAR) throw new Error('workload.json has no runnerBarMs: regenerate it')
if (!MODEL.xlFirstBarMs) throw new Error('workload.json has no xlFirstBarMs: regenerate it')
if (!MODEL.dbWaitP95Ms) throw new Error('workload.json has no dbWaitP95Ms: regenerate it')

const thresholds = {
  overview_ms: [`p(95)<${RUNNER_BAR}`],
  // docs/06 NFR-PERF-01 and NFR-PERF-02.
  'http_req_duration{kind:cost}': ['p(95)<2000', 'p(99)<4000'],
  'http_req_duration{kind:api}': ['p(95)<500'],
  'http_req_failed{kind:cost}': ['rate<0.01'],
  'http_req_failed{kind:api}': ['rate<0.01'],
  checks: ['rate>0.99'],
  auth_failed: ['rate<0.01'],
  dropped_iterations: [`count<${Math.max(1, Math.ceil(planned() / 100))}`],
  // Stop early rather than keep loading a struggling environment.
  http_req_failed: [{ threshold: 'rate<0.05', abortOnFail: true, delayAbortEval: '1m' }],
  // The runner's round trip to the app in London (A12, RB-24 step 9). Staging is served through
  // App Platform's built-in Cloudflare CDN, so a TCP connect ends at the nearest Cloudflare edge,
  // a few ms away, and says nothing about London. Time to first byte does: runner, edge, the app
  // in London and back, plus the request's own time in the app (a small over-estimate). The min
  // over setup()'s requests (/readyz, then /v1/me per test user, all before any load) is the
  // least inflated. Sub-metrics only appear in the summary when a threshold names them; 1 s is
  // a sanity bound, not the check.
  'http_req_waiting{kind:setup}': ['min<1000'],
}
if (SCENARIO !== 'signin') {
  thresholds.probe_ms = ['p(99)<1000']
  thresholds.probe_failed = ['rate<0.001']
}
if (XL.length && SCENARIO !== 'spike' && SCENARIO !== 'signin') thresholds['overview_ms{tier:xl}'] = [`p(95)<${RUNNER_BAR}`]
if (XL.length && SCENARIO !== 'signin') {
  // The XL workspace's cold first load (founder decision 24 Dec 2026: up to about 2.4 s of
  // database time; ADR-028 §7.3, RB-24 step 9). setup() loads its Overview before any load:
  // the first view is the first read of its data in this run, the second the same data warm.
  // Each is end to end from the runner, so the first is held to the accepted 2.4 s plus the
  // Overview's three waves of round trip and app time (workload.json xlFirstBarMs). Only
  // load-3x judges it; elsewhere 60 s only puts the line in the summary.
  thresholds['xl_setup_overview_ms{view:first}'] = [SCENARIO === 'load-3x' ? `max<${MODEL.xlFirstBarMs}` : 'max<60000']
  thresholds['xl_setup_overview_ms{view:second}'] = ['max<60000']
}
if (SCENARIO === 'load-3x') {
  // ADR-029 §9 and ADR-028 §5: at three times the expected volume no request gives up waiting
  // for a database connection, and the wait's p95 stays under the API's own warning (250 ms,
  // DB_WAIT_WARN_MS in platform/db.py; workload.json dbWaitP95Ms). The soak and the spike
  // record both (the soak verdict lists them) without failing on them.
  thresholds.busy_answers = ['count<1']
  thresholds.db_wait_ms = [`p(95)<${MODEL.dbWaitP95Ms}`]
  // The wait's p95 is judged on data: under 1% of 2xx answers may come without their db-wait.
  thresholds.db_wait_missing = ['rate<0.01']
}
if (SCENARIO === 'soak-24h') {
  // Sub-metrics only appear in the summary when a threshold names them; the soak verdict
  // (python -m cloudoptics.perf.soak) compares the two windows.
  thresholds['overview_ms{window:first}'] = [`p(95)<${RUNNER_BAR}`]
  thresholds['overview_ms{window:last}'] = [`p(95)<${RUNNER_BAR}`]
}

export const options = {
  scenarios,
  thresholds,
  // Requests a page sends at once (browsers send about 6 per host).
  batchPerHost: 6,
  summaryTrendStats: ['avg', 'min', 'med', 'p(90)', 'p(95)', 'p(99)', 'max'],
  setupTimeout: '10m',
}

// --- signing in --------------------------------------------------------------------------------

function json(res) {
  try {
    return res.json()
  } catch {
    return null
  }
}

function expiry(token) {
  try {
    const payload = JSON.parse(encoding.b64decode(token.split('.')[1], 'rawurl', 's'))
    return Number(payload.exp) || 0
  } catch {
    return 0
  }
}

const WORKOS = 'https://api.workos.com/user_management/authenticate'

function workosGrant(body) {
  const res = http.post(WORKOS, JSON.stringify({ client_id: __ENV.WORKOS_CLIENT_ID, client_secret: __ENV.WORKOS_API_KEY, ...body }), {
    headers: { 'content-type': 'application/json' },
    tags: { kind: 'auth', name: 'workos' },
  })
  const answer = res.status === 200 ? json(res) : null
  return answer && answer.access_token ? answer : null
}

function signIn(email) {
  if (AUTH === 'workos') {
    const answer = workosGrant({ grant_type: 'password', email, password: __ENV.LOAD_TEST_PASSWORD })
    authFailed.add(!answer)
    if (!answer) return null
    return { token: answer.access_token, refresh: answer.refresh_token, exp: expiry(answer.access_token) }
  }
  const res = http.post(`${BASE}/v1/dev/token`, JSON.stringify({ email, name: 'Load Test' }), {
    headers: { 'content-type': 'application/json' },
    tags: { kind: 'auth', name: 'dev-token' },
  })
  // /v1/dev/token takes no database connection (identity/dev.py), so it has no db-wait to miss.
  observe(res, { kind: 'auth', name: 'dev-token' }, false)
  const token = json(res)?.accessToken
  authFailed.add(!token)
  return token ? { token, exp: expiry(token) } : null
}

function refreshed(email, session) {
  if (AUTH === 'workos' && session.refresh) {
    // Exchanges authenticated with the client secret do not rotate the refresh token by
    // default (WorkOS), so every virtual user can keep using the one from setup.
    const answer = workosGrant({ grant_type: 'refresh_token', refresh_token: session.refresh })
    authFailed.add(!answer)
    if (answer) return { token: answer.access_token, refresh: answer.refresh_token || session.refresh, exp: expiry(answer.access_token) }
    return session
  }
  return signIn(email) || session
}

export function setup() {
  const ready = json(http.get(`${BASE}/readyz`, { tags: { kind: 'setup', name: 'readyz' } }))
  if (!ready || ready.status !== 'ready') fail(`${BASE} is not ready`)
  if (AUTH === 'dev' && !['local', 'test'].includes(ready.environment)) {
    fail('AUTH=dev only runs against a local or CI stack')
  }
  if (AUTH === 'workos' && !(__ENV.WORKOS_CLIENT_ID && __ENV.WORKOS_API_KEY && __ENV.LOAD_TEST_PASSWORD)) {
    fail('AUTH=workos needs WORKOS_CLIENT_ID, WORKOS_API_KEY and LOAD_TEST_PASSWORD')
  }
  const sessions = {}
  for (const email of EMAILS) {
    const session = signIn(email)
    if (!session) fail('a test user could not sign in (see auth_failed)')
    // The first request creates the user's row (just-in-time sign-in).
    const me = http.get(`${BASE}/v1/me`, { headers: { authorization: `Bearer ${session.token}` }, tags: { kind: 'setup', name: 'me' } })
    observe(me, { name: 'me' })
    if (me.status !== 200) fail(`GET /v1/me answered ${me.status} for a test user`)
    sessions[email] = session
  }
  // The XL workspace's Overview, twice, before any load starts and before anything else in this
  // run reads its data: the first view is as cold as the database has it, the second is warm.
  if (XL.length && SCENARIO !== 'signin') {
    const headers = { authorization: `Bearer ${sessions[XL[0].emails[0]].token}` }
    xlSetupMs.add(loadPage(headers, 'overview', XL[0]), { view: 'first' })
    xlSetupMs.add(loadPage(headers, 'overview', XL[0]), { view: 'second' })
  }
  return { sessions }
}

// Each virtual user keeps its own copy of the sessions and refreshes a token in its last two
// minutes.
let mine = null

function tokenFor(data, email) {
  if (!mine) mine = JSON.parse(JSON.stringify(data.sessions))
  const session = mine[email]
  if (session.exp && session.exp - Date.now() / 1000 < 120) mine[email] = refreshed(email, session)
  return mine[email].token
}

// --- page views --------------------------------------------------------------------------------

function pick(items) {
  return items[Math.floor(Math.random() * items.length)]
}

function pickPage() {
  let r = Math.random()
  for (const [page, share] of Object.entries(MODEL.pageMix)) {
    r -= share
    if (r < 0) return page
  }
  return 'overview'
}

function windowNow() {
  const t = exec.instance.currentTestRunDuration / 1000
  if (t >= WARMUP && t < WARMUP + WINDOW) return 'first'
  if (t >= TOTAL - WINDOW) return 'last'
  return 'mid'
}

/** One page of one workspace, its requests in the waves the web app sends them; the time from
 * the first request to the last answer. */
function loadPage(headers, page, ws) {
  const tenant = `${BASE}/v1/tenants/${ws.tenantId}`
  const started = Date.now()
  for (const wave of MODEL.pages[page]) {
    const responses = http.batch(
      wave.map((r) => ['GET', r.path.startsWith('/v1/') ? `${BASE}${r.path}` : `${tenant}${r.path}`, null, { headers, tags: { kind: r.kind, name: r.name, page } }]),
    )
    responses.forEach((res, i) => {
      observe(res, { kind: wave[i].kind, name: wave[i].name, page })
      check(res, { [`${page} ${wave[i].name} 200`]: (x) => x.status === 200 })
    })
  }
  return Date.now() - started
}

function view(data, page, ws) {
  const email = pick(ws.emails)
  const ms = loadPage({ authorization: `Bearer ${tokenFor(data, email)}` }, page, ws)
  pageMs.add(ms, { page, tier: ws.tier })
  if (page === 'overview') overviewMs.add(ms, { tier: ws.tier, window: windowNow() })
}

/** One page view by one member of a random workspace, pages in the model's mix. */
export function pageView(data) {
  view(data, pickPage(), pick(WORKSPACES))
}

/** The Overview of a random workspace (spike: the weekly review opened by many at once). */
export function overview(data) {
  view(data, 'overview', pick(WORKSPACES))
}

/** The Overview of the largest workspace. */
export function overviewXl(data) {
  view(data, 'overview', pick(XL))
}

export function probe() {
  const res = http.get(`${BASE}/readyz`, { tags: { kind: 'probe', name: 'readyz' }, timeout: '35s' })
  probeMs.add(res.timings.duration)
  probeFailed.add(res.status !== 200)
}

export function signedIn() {
  check(EMAILS, { 'every test user signed in': (e) => e.length > 0 })
}
