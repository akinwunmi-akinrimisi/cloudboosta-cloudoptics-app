// A download's file name from the application's name: letters, digits, dot, dash and
// underscore only, at most 80 characters before the extension, never empty or only dots.
export function exportFileName(name: string, ext: 'svg' | 'drawio.png' | 'drawio'): string {
  const base = name
    .replace(/[^A-Za-z0-9._-]/g, '-')
    .replace(/-{2,}/g, '-')
    .replace(/^[-.]+|[-.]+$/g, '')
    .slice(0, 80)
    .replace(/[-.]+$/g, '')
  return `${base || 'diagram'}.${ext}`
}
