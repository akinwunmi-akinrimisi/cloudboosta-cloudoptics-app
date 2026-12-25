/**
 * Amounts the API has converted for the reader (POST /fx/show; PRD v2 CUR AC4, AC7, review B1).
 *
 * A page asks for an amount while it renders; the store gathers what was asked in that turn,
 * sends it in one call, keeps the answers and tells the page to render again. Until an answer
 * arrives the page shows "…" (never a figure in the wrong currency). Nothing here multiplies or
 * rounds money: the API does, once.
 */

import type { Shown } from './money'

/**
 * One amount to show: `usd` at the rate of `day` (a past cost) or of today (no `day`:
 * forecasts, budgets, monthly savings); `move`: today's rate moved by that many percent (a
 * forecast's currency scenario); `usdOnly`: in USD whatever the reader's currency; `days`: a
 * sum over days, each `[date, usd]` at its own day's rate. USD as decimal strings.
 */
export type ShowItem = { usd: string; day?: string; usdOnly?: boolean; move?: number } | { days: [string, string][] }

/** The API's answer: the amounts in the order asked, and the rates' data version they come from. */
export interface ShowAnswer {
  amounts: Shown[]
  version?: string
}

export type ShowFn = (items: ShowItem[]) => Promise<ShowAnswer>

export const FAILED = 'failed' as const
const CHUNK = 500
/** The most conversions the API makes in one call (fx/routes.py MAX_SHOW_WORK): each day of a sum counts one. */
export const MAX_WORK = 20_000

const work = (item: ShowItem): number => ('days' in item ? Math.max(item.days.length, 1) : 1)

/** Calls of at most CHUNK amounts and MAX_WORK conversions each, in the order asked. */
export function chunks(batch: [string, ShowItem][]): [string, ShowItem][][] {
  const out: [string, ShowItem][][] = []
  let part: [string, ShowItem][] = []
  let weight = 0
  for (const entry of batch) {
    const w = work(entry[1])
    if (part.length > 0 && (part.length >= CHUNK || weight + w > MAX_WORK)) {
      out.push(part)
      part = []
      weight = 0
    }
    part.push(entry)
    weight += w
  }
  if (part.length > 0) out.push(part)
  return out
}
/**
 * A store is replaced after this long at the most. Sooner, an answer from newer rates or
 * settings (its `version`) drops every amount kept, so the page asks again (review r2 item 10).
 */
export const STORE_MS = 10 * 60_000

export function keyOf(item: ShowItem): string {
  if ('days' in item) return `days|${item.days.map(([d, v]) => `${d}=${v}`).join(',')}`
  const at = item.usdOnly ? 'usd' : (item.day ?? (item.move ? `move${item.move}` : 'latest'))
  return `${at}|${item.usd}`
}

export class ShownStore {
  private readonly got = new Map<string, Shown | typeof FAILED>()
  private readonly pending = new Map<string, ShowItem>()
  private readonly asked = new Set<string>()
  private readonly listeners = new Set<() => void>()
  private version = 0
  /** The rates' data version the kept answers come from (the API's `version`). */
  private rates: string | undefined
  private scheduled = false
  readonly created: number
  private readonly send: ShowFn

  constructor(send: ShowFn, created = Date.now()) {
    this.send = send
    this.created = created
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener)
    return () => {
      this.listeners.delete(listener)
    }
  }

  snapshot = (): number => this.version

  /** The answer for `item`, or undefined while it is on its way (asked for on first sight). */
  get(item: ShowItem): Shown | typeof FAILED | undefined {
    const key = keyOf(item)
    const found = this.got.get(key)
    if (found !== undefined) return found
    if (!this.asked.has(key)) {
      this.asked.add(key)
      this.pending.set(key, item)
      this.schedule()
    }
    return undefined
  }

  private schedule(): void {
    if (this.scheduled) return
    this.scheduled = true
    setTimeout(() => void this.flush(), 0)
  }

  private async flush(): Promise<void> {
    this.scheduled = false
    const batch = [...this.pending.entries()]
    this.pending.clear()
    for (const part of chunks(batch)) {
      try {
        const answer = await this.send(part.map(([, item]) => item))
        if (answer.version !== undefined && answer.version !== this.rates) {
          // Rates or settings changed since the kept answers: drop them, so the page asks again.
          if (this.rates !== undefined) {
            this.got.clear()
            this.asked.clear()
          }
          this.rates = answer.version
        }
        part.forEach(([key], n) => {
          this.asked.add(key)
          this.got.set(key, answer.amounts[n] ?? FAILED)
        })
      } catch {
        for (const [key] of part) this.got.set(key, FAILED)
      }
    }
    this.version += 1
    for (const listener of this.listeners) listener()
  }
}

const stores = new WeakMap<object, Map<string, ShownStore>>()

/**
 * Forget every amount shown for this API client: after the person picks another basis or an
 * admin enters a rate paid, the same USD amount reads differently (FXT AC3).
 */
export function forgetShown(owner: object): void {
  stores.delete(owner)
}

/** The store for one API client, workspace, currency and basis. */
export function storeFor(owner: object, key: string, send: ShowFn, now = Date.now()): ShownStore {
  let byKey = stores.get(owner)
  if (!byKey) {
    byKey = new Map()
    stores.set(owner, byKey)
  }
  let store = byKey.get(key)
  if (!store || now - store.created > STORE_MS) {
    store = new ShownStore(send, now)
    byKey.set(key, store)
  }
  return store
}
