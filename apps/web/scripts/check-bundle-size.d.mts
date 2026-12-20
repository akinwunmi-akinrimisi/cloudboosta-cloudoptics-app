export const APP_BUDGET_KB: number
export const WORKER_BUDGET_KB: number
export const WORKER_SOURCE: string
export const BANNED: { name: string; pattern: RegExp }[]
export function bannedIn(text: string): { name: string; pattern: RegExp }[]
export function classify(file: string): 'worker' | 'app' | 'other'
