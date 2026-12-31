// Reading the API's wait for a database connection and its "busy" answer in k6 (PRD v2 3a-2d;
// ADR-028 §5, ADR-029 §4 and §9). Plain functions with no k6 module, so node runs the same file
// in the API's tests (apps/api/tests/test_perf_k6_server_timing.py).
//
// Since PR #203 every response of a request that took a database connection carries
// `Server-Timing: db-wait;dur=<ms>` (apps/api/src/cloudoptics/main.py, ServerTiming), and a
// request that waited 5 s for one, found the job queue full, or met a database with no
// connection slot left is answered 503 with an RFC 9457 problem whose `code` is "busy".
//
// W3C Server Timing, Working Draft 2 November 2026, §2 (read 25 Dec 2026):
//   Server-Timing             = #server-timing-metric
//   server-timing-metric      = metric-name *( OWS ";" OWS server-timing-param )
//   server-timing-param       = server-timing-param-name OWS "=" OWS server-timing-param-value
//   server-timing-param-value = token / quoted-string
// and of a repeated parameter "only the first instance is to be considered". `#` is a
// comma-separated list, so a CDN's own metrics may come first, and a response that carries the
// header twice reaches k6 as one value joined with ", ": the same list.

/** The metric the API sends. */
export const DB_WAIT_METRIC = 'db-wait'
/** The busy problem's `code` (main.py; ADR-029 §4). */
export const BUSY_CODE = 'busy'

const DECIMAL = /^[0-9]+(\.[0-9]+)?$/

/** `text` split at `sep`, except inside a quoted string (which may hold `,` and `;`). */
function split(text, sep) {
  const parts = []
  let current = ''
  let quoted = false
  for (let i = 0; i < text.length; i++) {
    const ch = text[i]
    if (quoted && ch === '\\' && i + 1 < text.length) {
      current += ch + text[++i]
      continue
    }
    if (ch === '"') quoted = !quoted
    if (ch === sep && !quoted) {
      parts.push(current.trim())
      current = ''
    } else {
      current += ch
    }
  }
  parts.push(current.trim())
  return parts
}

/** A header's value from k6's `res.headers`, whatever the letter case of its name, or ''. */
export function header(headers, name) {
  const wanted = name.toLowerCase()
  for (const [key, value] of Object.entries(headers || {})) {
    if (key.toLowerCase() === wanted) return String(value)
  }
  return ''
}

/**
 * Milliseconds the request waited for its database connection: the first `db-wait` metric's
 * first `dur`. null when there is none, or when that dur is not a plain decimal (the spec's
 * user agent would read it as 0, which would flatter the p95).
 */
export function dbWaitMs(value) {
  if (typeof value !== 'string' || value === '') return null
  for (const metric of split(value, ',')) {
    const [name, ...params] = split(metric, ';')
    if (name !== DB_WAIT_METRIC) continue
    for (const param of params) {
      const eq = param.indexOf('=')
      if (eq < 0 || param.slice(0, eq).trim() !== 'dur') continue
      let raw = param.slice(eq + 1).trim()
      if (raw.length >= 2 && raw.startsWith('"') && raw.endsWith('"')) raw = raw.slice(1, -1)
      return DECIMAL.test(raw) ? Number(raw) : null
    }
    return null
  }
  return null
}

/**
 * True for a successful (2xx) answer without a readable `db-wait`: the header was lost on the way
 * (a proxy, a CDN, a middleware change), and an empty `db_wait_ms` Trend would pass its p95
 * threshold on no data (the #217 review). Any other status is not counted: a busy 503 never got
 * a connection (`busy_answers` counts it; since 3a-HOLD-2 its `db-wait` holds the failed wait,
 * ADR-028 §5), and a 304 or an error may have been answered before one was taken.
 */
export function lacksDbWait(status, value) {
  return status >= 200 && status < 300 && dbWaitMs(value) === null
}

/**
 * True for the API's busy answer: a 503 whose body is a problem with `code` "busy". `/readyz`'s
 * own 503 ("Database unavailable"), a proxy's 503 page and any other status are not.
 */
export function isBusy(status, body) {
  if (status !== 503 || typeof body !== 'string') return false
  try {
    const problem = JSON.parse(body)
    return problem !== null && typeof problem === 'object' && problem.code === BUSY_CODE
  } catch {
    return false
  }
}
