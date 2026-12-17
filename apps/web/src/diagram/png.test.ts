// PNG text chunks (W3C PNG 3rd edition §11.3.3.3 tEXt, §5.5 CRC): how the PNG export carries the
// draw.io file, so diagrams.net opens the picture as an editable diagram.
import { addTextChunk, crc32, readChunks } from './png'

// A 1×1 PNG (signature, IHDR, IDAT, IEND).
const ONE_PIXEL = Uint8Array.from(
  atob('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=='),
  (c) => c.charCodeAt(0),
)

const ascii = (s: string) => Uint8Array.from(s, (c) => c.charCodeAt(0))

describe('png', () => {
  it('crc32 matches known vectors', () => {
    expect(crc32(ascii('123456789'))).toBe(0xcbf43926)
    expect(crc32(new Uint8Array())).toBe(0)
    // The IEND chunk's CRC, over its type alone, is fixed by the format.
    expect(crc32(ascii('IEND'))).toBe(0xae426082)
  })

  it('text chunk inserted before first IDAT with valid crc', () => {
    const out = addTextChunk(ONE_PIXEL, 'mxfile', 'a%20b')
    expect(Array.from(out.slice(0, 8))).toEqual(Array.from(ONE_PIXEL.slice(0, 8)))
    const chunks = readChunks(out)
    expect(chunks.map((c) => c.type)).toEqual(['IHDR', 'tEXt', 'IDAT', 'IEND'])
    const text = chunks[1]!
    expect(new TextDecoder('latin1').decode(text.data)).toBe('mxfile\0a%20b')
    // Every chunk's stored CRC covers its type and data.
    for (const c of chunks) {
      const typed = new Uint8Array(4 + c.data.length)
      typed.set(ascii(c.type))
      typed.set(c.data, 4)
      expect(c.crc).toBe(crc32(typed))
    }
    // The original bytes are untouched around the new chunk.
    expect(out.length).toBe(ONE_PIXEL.length + 12 + 'mxfile\0a%20b'.length)
  })

  it('refuses text the chunk cannot carry', () => {
    expect(() => addTextChunk(ONE_PIXEL, 'mxfile', 'é')).toThrow(/Latin-1|ASCII/)
    expect(() => addTextChunk(ascii('not a png'), 'mxfile', 'x')).toThrow(/PNG/)
  })
})
