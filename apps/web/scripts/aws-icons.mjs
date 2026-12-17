// Copies the AWS Architecture Icons the diagram draws out of the official package, byte for
// byte, and writes MANIFEST.json (ADR-023 §7, standard S32). Never recolours, crops or merges.
//
//   node scripts/aws-icons.mjs <path to Icon-package_07312026.zip>
//
// Download the zip from https://aws.amazon.com/architecture/icons/ to a scratch folder (not the
// repository). The script refuses any other package than the one the ADR names (SHA-256 below).
// AWS-Cloud-logo_32*.svg is never copied: no AWS logo is bundled anywhere.
import { createHash } from 'node:crypto'
import { mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { basename, join } from 'node:path'
import { inflateRawSync } from 'node:zlib'

export const PACKAGE = 'Icon-package_07312026'
export const ZIP_SHA256 = 'd2d166c453526471749d520e0db022c459abef759d2946cf2dd1d1c992dc6526'
export const ICON_SET = '2026-07-31'

const RES = 'Resource-Icons_07312026'
const ARCH = 'Architecture-Service-Icons_07312026'
const GROUP = 'Architecture-Group-Icons_07312026'

/** Paths inside the zip, as the package names them. */
export const ICON_FILES = [
  `${RES}/Res_Compute/Res_Amazon-EC2_Instance_48.svg`,
  `${RES}/Res_Compute/Res_Amazon-EC2_Instances_48.svg`,
  `${RES}/Res_Compute/Res_Amazon-EC2_Elastic-IP-Address_48.svg`,
  `${RES}/Res_Compute/Res_AWS-Lambda_Lambda-Function_48.svg`,
  `${RES}/Res_Storage/Res_Amazon-Elastic-Block-Store_Volume_48.svg`,
  `${RES}/Res_Storage/Res_Amazon-Simple-Storage-Service_Bucket_48.svg`,
  `${RES}/Res_Networking-Content-Delivery/Res_Elastic-Load-Balancing_Application-Load-Balancer_48.svg`,
  `${RES}/Res_Networking-Content-Delivery/Res_Elastic-Load-Balancing_Network-Load-Balancer_48.svg`,
  `${RES}/Res_Networking-Content-Delivery/Res_Amazon-VPC_NAT-Gateway_48.svg`,
  `${RES}/Res_Networking-Content-Delivery/Res_Amazon-VPC_Internet-Gateway_48.svg`,
  `${RES}/Res_Networking-Content-Delivery/Res_Amazon-VPC_Endpoints_48.svg`,
  `${RES}/Res_Networking-Content-Delivery/Res_AWS-Transit-Gateway_Attachment_48.svg`,
  `${RES}/Res_Networking-Content-Delivery/Res_Amazon-VPC_Peering-Connection_48.svg`,
  `${RES}/Res_Networking-Content-Delivery/Res_Amazon-Route-53-Hosted-Zone_48.svg`,
  `${RES}/Res_Databases/Res_Amazon-Aurora_Amazon-RDS-Instance_48.svg`,
  `${RES}/Res_Databases/Res_Amazon-ElastiCache_Cache-Node_48.svg`,
  `${RES}/Res_Databases/Res_Amazon-DynamoDB_Table_48.svg`,
  `${RES}/Res_Containers/Res_Amazon-Elastic-Container-Service_Service_48.svg`,
  `${RES}/Res_Application-Integration/Res_Amazon-Simple-Queue-Service_Queue_48.svg`,
  `${RES}/Res_Application-Integration/Res_Amazon-Simple-Notification-Service_Topic_48.svg`,
  `${RES}/Res_General-Icons/Res_48_Light/Res_Generic-Application_48_Light.svg`,
  `${RES}/Res_General-Icons/Res_48_Dark/Res_Generic-Application_48_Dark.svg`,
  `${RES}/Res_General-Icons/Res_48_Light/Res_Internet_48_Light.svg`,
  `${RES}/Res_General-Icons/Res_48_Dark/Res_Internet_48_Dark.svg`,
  `${ARCH}/Arch_Databases/48/Arch_Amazon-RDS_48.svg`,
  `${ARCH}/Arch_Containers/48/Arch_Amazon-Elastic-Kubernetes-Service_48.svg`,
  `${ARCH}/Arch_Networking-Content-Delivery/48/Arch_Amazon-API-Gateway_48.svg`,
  `${ARCH}/Arch_Networking-Content-Delivery/48/Arch_Amazon-CloudFront_48.svg`,
  `${GROUP}/AWS-Cloud_32.svg`,
  `${GROUP}/AWS-Cloud_32_Dark.svg`,
  `${GROUP}/AWS-Account_32.svg`,
  `${GROUP}/Region_32.svg`,
  `${GROUP}/Virtual-private-cloud-VPC_32.svg`,
  `${GROUP}/Public-subnet_32.svg`,
  `${GROUP}/Private-subnet_32.svg`,
  `${GROUP}/Auto-Scaling-group_32.svg`,
]

/** Reads the zip's central directory (APPNOTE.TXT 4.3.12, 4.3.16); stored or deflated only. */
export function readZip(buf) {
  let eocd = -1
  for (let i = buf.length - 22; i >= Math.max(0, buf.length - 65_557); i--) {
    if (buf.readUInt32LE(i) === 0x06054b50) {
      eocd = i
      break
    }
  }
  if (eocd < 0) throw new Error('Not a zip file (no end of central directory)')
  const count = buf.readUInt16LE(eocd + 10)
  let p = buf.readUInt32LE(eocd + 16)
  const entries = new Map()
  for (let n = 0; n < count; n++) {
    if (buf.readUInt32LE(p) !== 0x02014b50) throw new Error('Bad central directory entry')
    const method = buf.readUInt16LE(p + 10)
    const compressed = buf.readUInt32LE(p + 20)
    const nameLen = buf.readUInt16LE(p + 28)
    const extraLen = buf.readUInt16LE(p + 30)
    const commentLen = buf.readUInt16LE(p + 32)
    const local = buf.readUInt32LE(p + 42)
    const name = buf.subarray(p + 46, p + 46 + nameLen).toString('utf8')
    entries.set(name, { method, compressed, local })
    p += 46 + nameLen + extraLen + commentLen
  }
  return {
    names: [...entries.keys()],
    read(name) {
      const e = entries.get(name)
      if (!e) throw new Error(`Not in the package: ${name}`)
      if (buf.readUInt32LE(e.local) !== 0x04034b50) throw new Error(`Bad local header: ${name}`)
      const start = e.local + 30 + buf.readUInt16LE(e.local + 26) + buf.readUInt16LE(e.local + 28)
      const data = buf.subarray(start, start + e.compressed)
      if (e.method === 0) return Buffer.from(data)
      if (e.method === 8) return inflateRawSync(data)
      throw new Error(`Unsupported compression ${e.method}: ${name}`)
    },
  }
}

const sha256 = (b) => createHash('sha256').update(b).digest('hex')

function main(zipPath) {
  const buf = readFileSync(zipPath)
  const got = sha256(buf)
  if (got !== ZIP_SHA256) {
    console.error(`Refusing: the zip's SHA-256 is ${got}, not ${PACKAGE} (${ZIP_SHA256}).`)
    process.exit(1)
  }
  const zip = readZip(buf)
  const out = join(import.meta.dirname, '..', 'public', 'aws-icons', ICON_SET)
  rmSync(out, { recursive: true, force: true })
  mkdirSync(out, { recursive: true })
  const files = []
  for (const zipPath of ICON_FILES) {
    const file = basename(zipPath)
    if (/logo/i.test(file)) throw new Error(`Logo files are never bundled: ${file}`)
    const bytes = zip.read(zipPath)
    writeFileSync(join(out, file), bytes)
    files.push({ file, zipPath, sha256: sha256(bytes) })
  }
  files.sort((a, b) => a.file.localeCompare(b.file))
  const manifest = { package: PACKAGE, zipSha256: ZIP_SHA256, iconSet: ICON_SET, files }
  writeFileSync(join(out, 'MANIFEST.json'), `${JSON.stringify(manifest, null, 2)}\n`)
  console.log(`Copied ${files.length} icons to ${out}`)
}

if (process.argv[1] && import.meta.filename === process.argv[1]) {
  if (!process.argv[2]) {
    console.error('Usage: node scripts/aws-icons.mjs <path to Icon-package_07312026.zip>')
    process.exit(2)
  }
  main(process.argv[2])
}
