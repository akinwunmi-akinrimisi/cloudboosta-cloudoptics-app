// SVG export (ADR-023 §7, standard S36): the same drawing as the screen, in light colours, with
// the header and key above it. Inert and self-contained: no script, no event attribute, no link;
// every icon is inlined as a data: URI fetched from our own origin; names are text nodes. The
// file is rendered off-screen and serialised with XMLSerializer, never built as a string.
import { createElement } from 'react'
import { flushSync } from 'react-dom'
import { createRoot } from 'react-dom/client'

import { DiagramSvg } from './DiagramSvg'
import { exportLines, exportTop, exportWidth, type ExportInput } from './exportHeader'
import { boxIconFile, iconUrl, kindIconFile } from './icons'

function base64(bytes: Uint8Array): string {
  let bin = ''
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000))
  return btoa(bin)
}

/** The icon files an export draws (light variants), each fetched once from our own origin. */
export async function iconDataUris(i: ExportInput): Promise<Map<string, string>> {
  const d = i.diagram
  const files = new Set<string>()
  if (d.icons === 'aws') {
    for (const b of d.boxes) {
      const f = boxIconFile(b, 'light')
      if (f) files.add(f)
    }
    for (const n of d.nodes) files.add(kindIconFile(n.kind, 'light'))
  }
  const out = new Map<string, string>()
  await Promise.all(
    [...files].sort().map(async (file) => {
      const res = await fetch(iconUrl(file), { credentials: 'same-origin' })
      if (!res.ok) throw new Error(`Couldn't load the icon ${file}.`)
      out.set(file, `data:image/svg+xml;base64,${base64(new Uint8Array(await res.arrayBuffer()))}`)
    }),
  )
  return out
}

/** The export as SVG text. */
export async function exportSvgText(i: ExportInput): Promise<string> {
  const icons = await iconDataUris(i)
  const host = document.createElement('div')
  const root = createRoot(host)
  try {
    flushSync(() =>
      root.render(
        createElement(DiagramSvg, {
          diagram: i.diagram,
          layout: i.layout,
          amounts: i.amounts,
          fx: i.fx,
          view: i.view,
          theme: 'light',
          mode: 'export',
          iconHref: (file: string) => icons.get(file) ?? '',
          top: exportTop(i),
          header: exportLines(i),
          minWidth: exportWidth(i),
        }),
      ),
    )
    const svg = host.querySelector('svg')
    if (!svg) throw new Error("Couldn't draw the export.")
    // React writes xmlns as a plain attribute; the serialiser declares the namespace itself, and
    // keeping both makes a duplicate attribute (not well-formed XML).
    svg.removeAttribute('xmlns')
    return `<?xml version="1.0" encoding="UTF-8"?>\n${new XMLSerializer().serializeToString(svg)}`
  } finally {
    root.unmount()
  }
}

export async function exportSvg(i: ExportInput): Promise<Blob> {
  return new Blob([await exportSvgText(i)], { type: 'image/svg+xml' })
}
