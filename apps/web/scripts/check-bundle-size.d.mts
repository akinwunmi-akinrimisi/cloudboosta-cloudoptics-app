export const APP_BUDGET_KB: number
export const WORKER_BUDGET_KB: number
export const FIRST_LOAD_BUDGET_KB: number
export const DEMO_MARKERS: string[]
export const WORKER_SOURCE: string
export const BANNED: { name: string; pattern: RegExp }[]
export function bannedIn(text: string): { name: string; pattern: RegExp }[]
export function classify(file: string): 'worker' | 'app' | 'other'
export function demoMarkersIn(text: string): string[]
export function measure(
  dist: string,
  workerSource?: string,
  options?: { demo?: boolean },
): { appKb: number; initialKb: number; initialCount: number; appCount: number; workerKb: number; workers: string[]; errors: string[] }
