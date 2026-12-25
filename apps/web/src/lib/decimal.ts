/**
 * Exact decimal arithmetic on decimal strings (BigInt units and a scale): no binary floats.
 * For the demo, which plays the API, and for the demo's CSV cells; pages never convert or round
 * money (lib/money.ts only lays out what the API sent).
 */

/** units / 10^scale */
export interface Dec {
  units: bigint
  scale: number
}

const TEN = 10n

function pow10(n: number): bigint {
  return TEN ** BigInt(n)
}

export function parseDec(text: string): Dec {
  const m = /^(-?)(\d*)(?:\.(\d*))?(?:e([+-]?\d+))?$/i.exec(text.trim())
  if (!m || `${m[2]}${m[3] ?? ''}` === '') throw new RangeError(`Not a decimal: ${text}`)
  const digits = `${m[2]}${m[3] ?? ''}` || '0'
  let scale = (m[3] ?? '').length - Number(m[4] ?? 0)
  let units = BigInt(digits)
  if (scale < 0) {
    units *= pow10(-scale)
    scale = 0
  }
  return { units: m[1] === '-' ? -units : units, scale }
}

function align(a: Dec, scale: number): bigint {
  return a.units * pow10(scale - a.scale)
}

export function addDec(a: Dec, b: Dec): Dec {
  const scale = Math.max(a.scale, b.scale)
  return { units: align(a, scale) + align(b, scale), scale }
}

export function mulDec(a: Dec, b: Dec): Dec {
  return { units: a.units * b.units, scale: a.scale + b.scale }
}

export function roundHalfEven(d: Dec, places: number): Dec {
  if (d.scale <= places) return { units: align(d, places), scale: places }
  const factor = pow10(d.scale - places)
  const sign = d.units < 0n ? -1n : 1n
  let q = d.units / factor
  const r = (d.units % factor) * sign * 2n
  if (r > factor || (r === factor && q % 2n !== 0n)) q += sign
  return { units: q, scale: places }
}

export function decText(d: Dec): string {
  const neg = d.units < 0n
  let digits = (neg ? -d.units : d.units).toString().padStart(d.scale + 1, '0')
  if (d.scale > 0) digits = `${digits.slice(0, -d.scale)}.${digits.slice(-d.scale)}`
  return neg && d.units !== 0n ? `-${digits}` : digits
}


/** a / b to `places` decimal places (truncated; round the result with roundHalfEven). */
export function divDec(a: Dec, b: Dec, places = 20): Dec {
  if (b.units === 0n) throw new RangeError('Division by zero')
  const num = a.units * pow10(b.scale + places)
  const den = b.units * pow10(a.scale)
  return { units: num / den, scale: places }
}
