// PNG chunks (W3C PNG Specification, 3rd edition): a tEXt chunk carries the draw.io file inside
// the PNG export, the way diagrams.net's own "editable PNG" does (keyword "mxfile", the file
// URI-encoded). Chunk layout §5.3: length (4 bytes, big-endian), type, data, CRC-32 over type
// and data (§5.5, the ISO 3309 polynomial).

const SIGNATURE = [137, 80, 78, 71, 13, 10, 26, 10]

let table: Uint32Array | null = null
function crcTable(): Uint32Array {
  if (table) return table
  table = new Uint32Array(256)
  for (let n = 0; n < 256; n++) {
    let c = n
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1
    table[n] = c >>> 0
  }
  return table
}

export function crc32(bytes: Uint8Array): number {
  const t = crcTable()
  let c = 0xffffffff
  for (const b of bytes) c = t[(c ^ b) & 0xff]! ^ (c >>> 8)
  return (c ^ 0xffffffff) >>> 0
}

export interface Chunk {
  type: string
  data: Uint8Array
  crc: number
  /** Byte offset of the chunk's length field. */
  at: number
}

function isPng(png: Uint8Array): boolean {
  return png.length >= 8 && SIGNATURE.every((b, i) => png[i] === b)
}

export function readChunks(png: Uint8Array): Chunk[] {
  if (!isPng(png)) throw new Error('Not a PNG file.')
  const view = new DataView(png.buffer, png.byteOffset, png.byteLength)
  const chunks: Chunk[] = []
  let at = 8
  while (at + 12 <= png.length) {
    const length = view.getUint32(at)
    const type = String.fromCharCode(...png.subarray(at + 4, at + 8))
    const data = png.subarray(at + 8, at + 8 + length)
    const crc = view.getUint32(at + 8 + length)
    chunks.push({ type, data, crc, at })
    at += 12 + length
    if (type === 'IEND') break
  }
  return chunks
}

const latin1 = (s: string, what: string) => {
  // Printable ASCII only: the export writes URI-encoded text, which never needs more.
  if (!/^[\x20-\x7e]*$/.test(s)) throw new Error(`${what} must be printable ASCII (a subset of Latin-1).`)
  return Uint8Array.from(s, (c) => c.charCodeAt(0))
}

/** A copy of `png` with a tEXt chunk inserted before its first IDAT. */
export function addTextChunk(png: Uint8Array, keyword: string, text: string): Uint8Array<ArrayBuffer> {
  const chunks = readChunks(png)
  const idat = chunks.find((c) => c.type === 'IDAT')
  if (!idat) throw new Error('Not a PNG file: no image data.')
  if (keyword.length < 1 || keyword.length > 79) throw new Error('A PNG keyword has 1 to 79 characters.')
  const key = latin1(keyword, 'The keyword')
  const body = latin1(text, 'The text')
  const typed = new Uint8Array(4 + key.length + 1 + body.length)
  typed.set(latin1('tEXt', 'type'))
  typed.set(key, 4)
  typed[4 + key.length] = 0
  typed.set(body, 5 + key.length)

  const chunk = new Uint8Array(4 + typed.length + 4)
  const view = new DataView(chunk.buffer)
  view.setUint32(0, typed.length - 4)
  chunk.set(typed, 4)
  view.setUint32(4 + typed.length, crc32(typed))

  const out = new Uint8Array(png.length + chunk.length)
  out.set(png.subarray(0, idat.at))
  out.set(chunk, idat.at)
  out.set(png.subarray(idat.at), idat.at + chunk.length)
  return out
}
