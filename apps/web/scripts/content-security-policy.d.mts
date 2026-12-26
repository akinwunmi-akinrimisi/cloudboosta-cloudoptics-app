import type { Plugin } from 'vite'

export function policyOf(html: string): string | null
export function contentSecurityPolicy(apiUrl?: string): Plugin
