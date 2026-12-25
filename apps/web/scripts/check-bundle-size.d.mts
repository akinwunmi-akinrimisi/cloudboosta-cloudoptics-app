export const APP_BUDGET_KB: number
export const WORKER_BUDGET_KB: number
export const FIRST_LOAD_BUDGET_KB: number
export const AREA_CHUNK: RegExp
export const LAZY_ONLY_CHUNK: RegExp

export const WORKER_SOURCE: string
export const BANNED: { name: string; pattern: RegExp }[]
export function bannedIn(text: string): { name: string; pattern: RegExp }[]
export function classify(file: string): 'worker' | 'app' | 'other'
export function staticImports(code: string): string[]
export function dynamicImports(code: string): string[]
export function areaImportErrors(
  graph: Map<string, { imports: string[]; lazy: string[] }>,
  entries: string[],
): string[]
export function measure(
  dist: string,
  workerSource?: string,
): { appKb: number; initialKb: number; initialCount: number; appCount: number; workerKb: number; workers: string[]; errors: string[] }
