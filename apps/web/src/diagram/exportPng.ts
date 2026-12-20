// PNG export: the SVG export drawn at 2× on a white canvas, with the draw.io file in a tEXt chunk
// (keyword "mxfile", URI-encoded), the form diagrams.net reads as an editable diagram. The canvas
// stays within 16,777,216 pixels (the smallest common browser limit) and 32,767 px a side.
import { exportDrawio } from './exportDrawio'
import { exportSize, type ExportInput } from './exportHeader'
import { exportSvgText } from './exportSvg'
import { addTextChunk } from './png'

export const MAX_CANVAS_AREA = 16_777_216
const MAX_SIDE = 32_767

/** 2, or the largest scale that keeps the canvas within the browser limits. */
export function pngScale(width: number, height: number): number {
  let s = Math.min(2, Math.sqrt(MAX_CANVAS_AREA / (width * height)), MAX_SIDE / width, MAX_SIDE / height)
  while (Math.floor(width * s) * Math.floor(height * s) > MAX_CANVAS_AREA) s *= 0.999
  return s
}

export interface PngDeps {
  canvas?: () => HTMLCanvasElement
  loadImage?: (url: string) => Promise<CanvasImageSource>
}

function loadImage(url: string): Promise<CanvasImageSource> {
  return new Promise((resolve, reject) => {
    const img = new Image()
    img.onload = () => resolve(img)
    img.onerror = () => reject(new Error("Couldn't draw the picture."))
    img.src = url
  })
}

function bytesOf(b: Blob): Promise<Uint8Array> {
  return new Promise((resolve, reject) => {
    const r = new FileReader()
    r.onload = () => resolve(new Uint8Array(r.result as ArrayBuffer))
    r.onerror = () => reject(r.error ?? new Error("Couldn't read the picture."))
    r.readAsArrayBuffer(b)
  })
}

export async function exportPng(i: ExportInput, deps: PngDeps = {}): Promise<Blob> {
  const svg = await exportSvgText(i)
  const { width, height } = exportSize(i)
  const s = pngScale(width, height)
  // A data: URL of our own SVG text: nothing is fetched, and nothing needs revoking.
  const img = await (deps.loadImage ?? loadImage)(`data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`)
  const canvas = (deps.canvas ?? (() => document.createElement('canvas')))()
  canvas.width = Math.floor(width * s)
  canvas.height = Math.floor(height * s)
  const ctx = canvas.getContext('2d')
  if (!ctx) throw new Error("Couldn't draw the picture.")
  ctx.fillStyle = '#ffffff'
  ctx.fillRect(0, 0, canvas.width, canvas.height)
  ctx.drawImage(img, 0, 0, canvas.width, canvas.height)
  const png = await new Promise<Blob>((resolve, reject) =>
    canvas.toBlob((b) => (b ? resolve(b) : reject(new Error("Couldn't draw the picture."))), 'image/png'),
  )
  const withFile = addTextChunk(await bytesOf(png), 'mxfile', encodeURIComponent(exportDrawio(i)))
  return new Blob([withFile], { type: 'image/png' })
}
