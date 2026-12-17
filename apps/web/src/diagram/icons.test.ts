/// <reference types="node" />
// The AWS icons we draw (ADR-023 §7, standard S32): bundled byte for byte, mapped for every
// kind the server can send, never a logo, and switchable to neutral glyphs (Q6).
import { createHash } from 'node:crypto'
import { existsSync, readdirSync, readFileSync } from 'node:fs'
import { join } from 'node:path'

import kinds from '../api/__fixtures__/costmap-diagram-kinds.json'
import type { BoxKind } from '../api/costmap'
import { AWS_GROUP } from './awsColours'
import {
  ATTRIBUTION,
  BOX_ICON,
  ICON_SET,
  KIND_ICON,
  NEUTRAL_BOX_ICON,
  NEUTRAL_ICON,
  boxIconFile,
  iconUrl,
  kindIconFile,
} from './icons'

const PUBLIC = join(import.meta.dirname, '..', '..', 'public')
const ICON_DIR = join(PUBLIC, 'aws-icons', ICON_SET)
const manifest = JSON.parse(readFileSync(join(ICON_DIR, 'MANIFEST.json'), 'utf8')) as {
  package: string
  zipSha256: string
  iconSet: string
  files: { file: string; zipPath: string; sha256: string }[]
}
const svg = (file: string) => readFileSync(join(ICON_DIR, file), 'utf8')

// WCAG 2.x relative luminance and contrast ratio.
function luminance(hex: string): number {
  const c = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255)
  const [r, g, b] = c.map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4)) as [number, number, number]
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}
function contrast(a: string, b: string): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x) as [number, number]
  return (hi + 0.05) / (lo + 0.05)
}
const LIGHT_CARD = '#ffffff'
const DARK_CARD = '#0f1628'

describe('AWS icons', () => {
  it('every drawable kind has an icon', () => {
    expect(kinds.iconSet).toBe(ICON_SET)
    for (const kind of kinds.nodeKinds) expect(KIND_ICON[kind], kind).toBeTruthy()
    // Boxes without an AWS group icon (AZ, the two service bands) are labels only (ADR §7).
    const labelOnly = new Set(['az', 'region_services', 'global_services'])
    for (const kind of kinds.boxKinds as BoxKind[]) {
      for (const theme of ['light', 'dark'] as const) {
        const file = boxIconFile({ kind, subnetType: kind === 'subnet' ? 'public' : null }, theme)
        if (labelOnly.has(kind)) expect(file, kind).toBeNull()
        else expect(file, kind).toBeTruthy()
      }
    }
    // Isolated subnets use the private icon; a subnet we couldn't check has none (A7).
    expect(boxIconFile({ kind: 'subnet', subnetType: 'isolated' }, 'light')).toBe('Private-subnet_32.svg')
    expect(boxIconFile({ kind: 'subnet', subnetType: null }, 'light')).toBeNull()
    // Dark variants exist only for the cloud and the general icons.
    expect(boxIconFile({ kind: 'aws_cloud', subnetType: null }, 'dark')).toBe('AWS-Cloud_32_Dark.svg')
    expect(kindIconFile('other', 'dark')).toBe('Res_Generic-Application_48_Dark.svg')
    expect(kindIconFile('ec2_instance', 'dark')).toBe('Res_Amazon-EC2_Instance_48.svg')
  })

  it('every mapped file exists and matches the manifest sha256', () => {
    expect(manifest.iconSet).toBe(ICON_SET)
    expect(manifest.package).toBe('Icon-package_07312026')
    expect(manifest.zipSha256).toBe('d2d166c453526471749d520e0db022c459abef759d2946cf2dd1d1c992dc6526')
    const mapped = new Set<string>([
      ...Object.values(KIND_ICON),
      ...Object.values(BOX_ICON).flatMap((v) => [v.light, v.dark]),
      ...Object.keys(KIND_ICON).map((kind) => kindIconFile(kind, 'dark')),
    ])
    const listed = new Map(manifest.files.map((f) => [f.file, f]))
    for (const file of mapped) expect(listed.has(file), file).toBe(true)
    // Exactly the manifest's files are bundled, each byte for byte.
    const onDisk = readdirSync(ICON_DIR).filter((f) => f !== 'MANIFEST.json').sort()
    expect(onDisk).toEqual([...listed.keys()].sort())
    for (const f of manifest.files) {
      const sha = createHash('sha256').update(readFileSync(join(ICON_DIR, f.file))).digest('hex')
      expect(sha, f.file).toBe(f.sha256)
      expect(f.zipPath.endsWith(`/${f.file}`)).toBe(true)
    }
  })

  it('no aws logo file is bundled', () => {
    const all = readdirSync(ICON_DIR)
    expect(all.filter((f) => /logo/i.test(f))).toEqual([])
    expect(JSON.stringify({ KIND_ICON, BOX_ICON })).not.toMatch(/logo/i)
  })

  it('group colours equal the package svg tile fills', () => {
    const tile = (file: string) => /<rect[^>]*fill="(#[0-9A-Fa-f]{6})"/.exec(svg(file))![1]!.toUpperCase()
    expect(AWS_GROUP.aws_cloud.stroke).toBe(tile('AWS-Cloud_32.svg'))
    expect(AWS_GROUP.account.stroke).toBe(tile('AWS-Account_32.svg'))
    expect(AWS_GROUP.region.stroke).toBe(tile('Region_32.svg'))
    expect(AWS_GROUP.vpc.stroke).toBe(tile('Virtual-private-cloud-VPC_32.svg'))
    expect(AWS_GROUP.subnet_public.stroke).toBe(tile('Public-subnet_32.svg'))
    expect(AWS_GROUP.subnet_private.stroke).toBe(tile('Private-subnet_32.svg'))
    expect(AWS_GROUP.asg.stroke).toBe(tile('Auto-Scaling-group_32.svg'))
    // Region, AZ and ASG are dashed in AWS's reference diagrams; the AZ colour is the library's.
    expect(AWS_GROUP.region.dashed).toBe(true)
    expect(AWS_GROUP.az).toEqual({ stroke: '#147EBA', fill: null, dashed: true })
    expect(AWS_GROUP.asg.dashed).toBe(true)
  })

  it('resource icon colours reach 3 to 1 on light and dark cards', () => {
    for (const f of manifest.files) {
      const text = svg(f.file)
      const colours = [...new Set([...text.matchAll(/#[0-9A-Fa-f]{6}/g)].map((m) => m[0].toUpperCase()))]
      if (f.file.startsWith('Arch_') || f.file.endsWith('_32.svg') || f.file.endsWith('_32_Dark.svg')) {
        // A tile with a white glyph on it: the tile is the graphic that meets the background.
        const tileColour = /fill="(#[0-9A-Fa-f]{6})"/.exec(text)![1]!
        const bg = f.file.endsWith('_Dark.svg') ? DARK_CARD : LIGHT_CARD
        if (f.file === 'AWS-Cloud_32.svg') continue // light only; dark mode uses the _Dark file
        if (f.file === 'AWS-Cloud_32_Dark.svg') continue // white tile, drawn on the dark card only
        expect(contrast(tileColour, bg), f.file).toBeGreaterThanOrEqual(3)
        if (!f.file.endsWith('_Dark.svg') && f.file.startsWith('Arch_')) {
          expect(contrast(tileColour, DARK_CARD), f.file).toBeGreaterThanOrEqual(3)
        }
        continue
      }
      const bgs = f.file.endsWith('_Light.svg') ? [LIGHT_CARD] : f.file.endsWith('_Dark.svg') ? [DARK_CARD] : [LIGHT_CARD, DARK_CARD]
      for (const colour of colours) for (const bg of bgs) {
        expect(contrast(colour, bg), `${f.file} ${colour} on ${bg}`).toBeGreaterThanOrEqual(3)
      }
    }
  })

  it('icon urls use the base path', () => {
    vi.stubEnv('BASE_URL', '/demo/')
    try {
      expect(iconUrl('Region_32.svg')).toBe('/demo/aws-icons/2026-07-31/Region_32.svg')
    } finally {
      vi.unstubAllEnvs()
    }
    expect(iconUrl('Region_32.svg')).toBe('/aws-icons/2026-07-31/Region_32.svg')
  })

  it('neutral map covers every kind', () => {
    for (const kind of kinds.nodeKinds) expect(NEUTRAL_ICON[kind], kind).toBeTruthy()
    for (const kind of kinds.boxKinds as BoxKind[]) expect(NEUTRAL_BOX_ICON[kind], kind).toBeTruthy()
  })

  it('attribution text is exact', () => {
    expect(ATTRIBUTION).toBe(
      'AWS Architecture Icons © Amazon Web Services. Amazon Web Services and AWS are trademarks of Amazon.com, Inc. ' +
        'or its affiliates. Cloudoptics is not affiliated with or endorsed by AWS.',
    )
  })

  it('notices name elkjs epl source location', () => {
    const path = join(PUBLIC, 'THIRD-PARTY-NOTICES.txt')
    expect(existsSync(path)).toBe(true)
    const notices = readFileSync(path, 'utf8')
    expect(notices).toContain('elkjs 0.12.2')
    expect(notices).toContain('Copyright (c) 2017 Kiel University and others.')
    expect(notices).toContain('Eclipse Public License - v 2.0')
    expect(notices).toContain(
      'The Source Code for elkjs is available under the EPL-2.0 at https://github.com/kieler/elkjs/tree/0.12.2',
    )
    expect(notices).toContain('Icon-package_07312026')
    expect(notices).toContain(ATTRIBUTION)
  })
})
