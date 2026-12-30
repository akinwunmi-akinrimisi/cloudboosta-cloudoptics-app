import type { Rolldown } from 'vite'

export const APP_SRC: string
export function isAppCode(id: string): boolean
export const REACT_ENTRIES: Record<'react' | 'react/jsx-runtime', string>
export function reactExportNames(entry: keyof typeof REACT_ENTRIES): string[]
export function reactEsmModule(entry: keyof typeof REACT_ENTRIES, names?: string[]): string
export function reactAsEsm(): Rolldown.Plugin
export const LUCIDE_ICON: RegExp
export function stripIconKeys(code: string): string
export function leanLucideIcons(): Rolldown.Plugin
export const SELECTOR_SHIM: string
export function selectorWithoutShim(): Rolldown.Plugin
export function leanBuild(): Rolldown.Plugin[]
export function loadedOnDemandOnly(chunkName: string): Rolldown.Plugin
