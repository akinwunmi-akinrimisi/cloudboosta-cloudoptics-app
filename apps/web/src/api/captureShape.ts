// Test helper: does a captured API response have exactly the shape its declared type says? The
// captures are written by the API's own tests (apps/api/tests), so a shape the web guessed fails
// here, not on a customer's screen. Not imported by the app.

/**
 * A kind or kinds ("string|null"), a list of one item shape, an object of field shapes, one of
 * several shapes (`either`), or one of a few exact values (`oneOf`). An object with a `'*'` field
 * takes other fields too, each of that shape (a record such as `narrativeSource`). `'any'` is
 * anything (a part the screens don't read).
 */
export type Shape = string | Shape[] | { either: Shape[] } | { oneOf: (string | number | boolean | null)[] } | { [k: string]: Shape }

const kindOf = (value: unknown) => (value === null ? 'null' : Array.isArray(value) ? 'array' : typeof value)

/** Does `value` have exactly this shape (no field missing, none extra)? Returns the first problem. */
export function mismatch(value: unknown, shape: Shape, at = '$'): string | null {
  if (typeof shape === 'string') {
    if (shape === 'any') return null
    const kind = kindOf(value)
    return shape.split('|').includes(kind) ? null : `${at}: ${kind} is not ${shape}`
  }
  if (Array.isArray(shape)) {
    if (!Array.isArray(value)) return `${at}: not an array`
    for (const [i, v] of value.entries()) {
      const bad = mismatch(v, shape[0]!, `${at}[${i}]`)
      if (bad) return bad
    }
    return null
  }
  if ('either' in shape && Array.isArray(shape.either)) {
    return shape.either.some((s) => mismatch(value, s as Shape, at) === null) ? null : `${at}: matches none`
  }
  if ('oneOf' in shape && Array.isArray(shape.oneOf)) {
    return (shape.oneOf as unknown[]).includes(value) ? null : `${at}: ${JSON.stringify(value)} is not one of ${JSON.stringify(shape.oneOf)}`
  }
  if (typeof value !== 'object' || value === null || Array.isArray(value)) return `${at}: not an object`
  const obj = value as Record<string, unknown>
  const fields = shape as Record<string, Shape>
  const rest = fields['*']
  for (const k of Object.keys(obj)) {
    if (k in fields && k !== '*') continue
    if (rest === undefined) return `${at}.${k}: not in the declared type`
    const bad = mismatch(obj[k], rest, `${at}.${k}`)
    if (bad) return bad
  }
  for (const [k, s] of Object.entries(fields)) {
    if (k === '*') continue
    if (!(k in obj)) return `${at}.${k}: missing`
    const bad = mismatch(obj[k], s, `${at}.${k}`)
    if (bad) return bad
  }
  return null
}
