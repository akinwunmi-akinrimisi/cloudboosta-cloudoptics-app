// PNG export: the SVG drawn at 2× on a white canvas, with the draw.io file in a tEXt chunk so
// diagrams.net opens it as an editable diagram (draw.io's own "editable PNG" format).
import { exportPng, pngScale, MAX_CANVAS_AREA } from './exportPng'
import { readChunks } from './png'
import { blobBytes, exportInputFor, mockIconFetch } from './testing'

const ONE_PIXEL = Uint8Array.from(
  atob('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=='),
  (c) => c.charCodeAt(0),
)

function fakeCanvas() {
  const ops: string[] = []
  const ctx = {
    fillStyle: '',
    fillRect: (x: number, y: number, w: number, h: number) => ops.push(`fill ${ctx.fillStyle} ${x} ${y} ${w} ${h}`),
    drawImage: (_img: unknown, x: number, y: number, w: number, h: number) => ops.push(`draw ${x} ${y} ${w} ${h}`),
  }
  const canvas = {
    width: 0,
    height: 0,
    getContext: () => ctx,
    toBlob: (cb: (b: Blob | null) => void, type: string) => cb(new Blob([ONE_PIXEL], { type })),
  }
  return { canvas, ops }
}

afterEach(() => vi.restoreAllMocks())

describe('png export', () => {
  it('png export embeds the drawio file', async () => {
    mockIconFetch()
    const i = await exportInputFor()
    const { canvas, ops } = fakeCanvas()
    const loaded: string[] = []
    const blob = await exportPng(i, {
      canvas: () => canvas as unknown as HTMLCanvasElement,
      loadImage: async (url) => {
        loaded.push(url)
        return {} as CanvasImageSource
      },
    })
    expect(blob.type).toBe('image/png')
    // Drawn from the SVG export (a blob: URL, never a remote one), at 2×, on white.
    expect(loaded).toHaveLength(1)
    expect(loaded[0]).toMatch(/^(blob:|data:image\/svg\+xml)/)
    expect(canvas.width).toBeGreaterThanOrEqual(Math.floor(i.layout.width * 2))
    expect(canvas.height).toBeGreaterThan(Math.floor(i.layout.height * 2))
    expect(ops).toEqual([
      `fill #ffffff 0 0 ${canvas.width} ${canvas.height}`,
      `draw 0 0 ${canvas.width} ${canvas.height}`,
    ])

    const chunks = readChunks(await blobBytes(blob))
    const text = chunks.find((c) => c.type === 'tEXt')!
    const raw = new TextDecoder('latin1').decode(text.data)
    expect(raw.startsWith('mxfile\0')).toBe(true)
    const xml = decodeURIComponent(raw.slice('mxfile\0'.length))
    const doc = new DOMParser().parseFromString(xml, 'application/xml')
    expect(doc.querySelector('parsererror')).toBeNull()
    expect(doc.documentElement.tagName).toBe('mxfile')
    expect(doc.querySelector('diagram')!.getAttribute('name')).toBe('shop-prod')
  })

  it('png scale clamps to max canvas area', () => {
    expect(MAX_CANVAS_AREA).toBe(16_777_216)
    expect(pngScale(1000, 800)).toBe(2)
    for (const [w, h] of [
      [5000, 4000],
      [12000, 9000],
      [3000, 3000],
    ] as const) {
      const s = pngScale(w, h)
      expect(s).toBeLessThanOrEqual(2)
      expect(Math.floor(w * s) * Math.floor(h * s)).toBeLessThanOrEqual(MAX_CANVAS_AREA)
    }
    // No side longer than browsers draw (32,767 px).
    expect(Math.floor(40000 * pngScale(40000, 100))).toBeLessThanOrEqual(32767)
  })
})
