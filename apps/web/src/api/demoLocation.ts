/**
 * The demo's data-location map and region planner (PRD v2 LOC, ADR-035), shaped exactly as the API
 * answers (apps/api/src/cloudoptics/location/routes.py; captures in __fixtures__/location.*.json,
 * checked by location.test.ts). Words, rule texts and sources are the API's own. Prices are the
 * real list prices of the API's test fixture (read 25 Dec 2026); the usage is made up. Every USD
 * figure is written out here (the totals are checked against the lines in location.test.ts); only
 * demoShow converts, and the difference is taken from the two shown figures, as the API does.
 */
import { addDec, decText, parseDec } from '../lib/decimal'
import type { Shown } from '../lib/money'
import { demoShow } from './demoMoney'
import type {
  DataLocationRow,
  DataMap,
  LinesCost,
  LocationPlace,
  PlannerEstimate,
  PlannerLine,
  PlannerLocation,
  RegionPlanner,
  RuleText,
  ServiceStatus,
  SourceRef,
} from './types'

const CPT: LocationPlace = { code: 'af-south-1', name: 'Africa (Cape Town)', country: 'South Africa', kind: 'region', parent: null, parentName: null }
const LOS: LocationPlace = {
  code: 'af-south-1-los-1',
  name: 'Nigeria (Lagos)',
  country: 'Nigeria',
  kind: 'local_zone',
  parent: 'af-south-1',
  parentName: 'Africa (Cape Town)',
}
const EU: LocationPlace = { code: 'eu-west-1', name: 'Europe (Ireland)', country: 'Ireland', kind: 'region', parent: null, parentName: null }

const READ = '2026-12-25'
const rule = (key: string, title: string, publisher: string, url: string | null, says: string | null): RuleText => ({
  key,
  title,
  publisher,
  reviewed: url !== null,
  url,
  readOn: url === null ? null : READ,
  says,
})
const CBN = 'Central Bank of Nigeria'
const NDPC = 'Nigeria Data Protection Commission'
const ODPC = 'Office of the Data Protection Commissioner, Kenya'

/** catalog.RULES, as the API sends them. */
export const DEMO_RULES: RuleText[] = [
  rule(
    'cbn-2026-06-15',
    'Circular PSS/DIR/PUB/CIR/001/004 (15 June 2026): market structure, data localisation, beneficial ownership and oversight in the Nigeria payments system',
    CBN,
    'https://www.cbn.gov.ng/Out/2026/CCD/CIRCULAR%20ON%20INTRODUCTION%20OF%20MARKET%20STRUCTURE%20REQUIREMENTS,%20DATA%20LOCALISATION,%20ULTIMATE%20BENEFICIAL%20OWNERSHIP%20DISCLOSURE,%20AND%20SYSTEMIC%20OVERSIGHT%20MEASURES%20IN%20THE%20NIGERIA%20PAYMENTS%20SYSTEM.pdf',
    "Paragraph 2: 'All Financial Institutions and participants facilitating payments within Nigeria shall ensure that payments transaction data generated within Nigeria are stored and managed in Nigeria'; affected financial institutions must fully comply from 1 January 2027. Addressed to banks, payment service providers and other licensed operators in the Nigerian payments system.",
  ),
  rule(
    'cbn-faq',
    'Frequently asked questions and answers on the data localisation circular issued on June 15, 2026',
    CBN,
    'https://www.cbn.gov.ng/Out/2026/CCD/FAQ%20Data%20Localisation%20Updated%2004-11-2026.pdf',
    "Question 7: 'Backup environments, disaster recovery sites, archives, business continuity repositories, and replicated databases should all be located within Nigeria.' The FAQ says it does not override the circular or any applicable law.",
  ),
  rule(
    'ndpa-2023',
    'Nigeria Data Protection Act, 2023 (Act No. 37), Part VIII, sections 41 to 43',
    NDPC,
    'https://ndpc.gov.ng/wp-content/uploads/2024/03/Nigeria_Data_Protection_Act_2023.pdf',
    'Section 41: a data controller or processor shall not transfer personal data from Nigeria to another country unless the recipient is subject to a law, binding corporate rules, contractual clauses, code of conduct or certification giving an adequate level of protection, or a section 43 condition applies; the basis and the adequacy must be recorded.',
  ),
  rule(
    'ke-dpa-2019',
    'Data Protection Act, 2019 (No. 24 of 2019), Part VI, sections 48 to 50, as published in 2019 (later amendments not checked)',
    ODPC,
    'https://www.odpc.go.ke/wp-content/uploads/2024/02/TheDataProtectionAct__No24of2019.pdf',
    "Sections 48-49: personal data may leave Kenya only with proof to the Data Commissioner of appropriate safeguards or where necessary for a listed purpose; sensitive personal data only with the data subject's consent and confirmed safeguards. Section 50: the Cabinet Secretary may prescribe, for strategic interests of the state or protection of revenue, processing done only through a server or data centre in Kenya.",
  ),
  rule(
    'ke-regs-2021',
    'Data Protection (General) Regulations, 2021 (Legal Notice 263), regulation 26',
    ODPC,
    'https://www.odpc.go.ke/wp-content/uploads/2024/03/THE-DATA-PROTECTION-GENERAL-REGULATIONS-2021-1.pdf',
    'Regulation 26: personal data processed for strategic interests of the state, which include civil registration, elections, public finance systems, protected computer systems, basic education and primary or secondary health care, shall be processed through a server and data centre in Kenya, or at least one serving copy stored in a data centre in Kenya.',
  ),
  rule('ndpa-gaid-2025', 'Nigeria Data Protection Act General Application and Implementation Directive, 2025', NDPC, null, null),
]

export const DEMO_NOTICE =
  'Information only, not legal advice. This shows where your AWS bills say your storage, databases, logs and backups are, and extracts from rule texts we have read. It does not say whether a rule applies to you or whether you comply. Ask a lawyer.'

/** places.flag: neutral words, never "inside" (read as "compliant"). */
function flag(place: LocationPlace | null): string {
  if (place === null) return "Couldn't tell"
  return place.country === 'Nigeria' || place.country === 'Kenya' ? `In ${place.country}` : 'Outside Nigeria and Kenya'
}

function window(today: string): [string, string] {
  const last = new Date(`${today}T00:00:00Z`)
  last.setUTCDate(last.getUTCDate() - 1)
  const first = new Date(last)
  first.setUTCDate(first.getUTCDate() - 29)
  return [first.toISOString().slice(0, 10), last.toISOString().slice(0, 10)]
}

export function demoDataMap(accountId: string, today: string): DataMap {
  const [firstDay, lastDay] = window(today)
  const row = (service: string, kind: DataLocationRow['kind'], place: LocationPlace | null, usageTypes: string[], resourceIds: string[]): DataLocationRow => ({
    accountId,
    service,
    kind,
    regionId: place?.code ?? null,
    place,
    where: place === null ? 'couldnt_tell' : place.country === 'Nigeria' ? 'inside' : 'outside',
    flag: flag(place),
    firstDay,
    lastDay,
    billRows: usageTypes.length * 30,
    usageTypes,
    resources: resourceIds.length || null,
    resourceIds,
  })
  return {
    notice: DEMO_NOTICE,
    firstDay,
    lastDay,
    inside: 1,
    outside: 3,
    couldntTell: 1,
    groups: [
      {
        key: 'stores',
        label: 'Storage and databases',
        rows: [
          row('Amazon RDS', 'database', EU, ['EU-InstanceUsage:db.t3.medium', 'EU-RDS:GP2-Storage'], [`arn:aws:rds:eu-west-1:${accountId}:db:payments`]),
          row('Amazon S3', 'storage', CPT, ['AFS1-Requests-Tier1', 'AFS1-TimedStorage-ByteHrs'], ['receipts-archive', 'statements']),
          row('Amazon S3', 'storage', null, ['Requests-Tier1'], []),
          row('Amazon EBS', 'storage', LOS, ['LOS1-EBS:VolumeUsage.gp2'], ['vol-0a1b2c3d4e5f60718']),
        ],
      },
      {
        key: 'logs_streams_recovery',
        label: 'Logs, streams and recovery',
        rows: [row('Amazon CloudWatch Logs', 'logs', CPT, ['AFS1-DataProcessing-Bytes', 'AFS1-TimedStorage-ByteHrs'], [])],
      },
    ],
    rules: DEMO_RULES,
  }
}

const SOURCE_REGIONS = 'AWS Price List, read 25 Dec 2026'
const SOURCE_LAGOS = 'AWS Local Zones features page, read 25 Dec 2026'
const STATUS_TEXT: Record<ServiceStatus, string> = {
  here: 'Offered here',
  parent: 'Runs in Africa (Cape Town)',
  no: 'Not offered',
  couldnt_check: "Couldn't check",
}
const NOT_CACHED = 'Price not fetched yet'
const SEVERAL = "AWS lists several prices for this and your bill doesn't say which"

/** [service, usage type, quantity, now, Cape Town, Lagos, Europe]: a USD string, or why there is none. */
type DemoLine = [string, string, string, string, string, string, string]
export const DEMO_LINES: DemoLine[] = [
  ['Amazon RDS', 'AFS1-InstanceUsage:db.t3.medium', '720', '100.00', '100.00', '100.00', SEVERAL],
  ['EC2 servers', 'AFS1-BoxUsage:t3.medium', '1440', '78.048', '78.048', '89.856', NOT_CACHED],
  ['EBS disks', 'AFS1-EBS:VolumeUsage.gp2', '500', '65.45', '65.45', '98.50', NOT_CACHED],
  ['Amazon S3', 'AFS1-TimedStorage-ByteHrs', '2000', '54.80', '54.80', '54.80', '46.00'],
]
/** Each demo line's unit, as the AWS Price List names it. */
const UNIT: Record<string, string> = { 'Amazon RDS': 'Hrs', 'EC2 servers': 'Hrs', 'EBS disks': 'GB-Mo', 'Amazon S3': 'GB-Mo' }
/** The API's sentence when it queued a fetch for the prices it didn't hold (location.jobs.ASK_TEXT). */
export const DEMO_ASKED = "Some prices weren't fetched yet. We've asked for them: look again in a few minutes."
/** Lagos runs these in Africa (Cape Town): its zone doesn't offer them. */
const PARENT = new Set(['Amazon RDS', 'Amazon S3'])

/**
 * Each location's totals over DEMO_LINES, in USD, written out (location.test.ts adds the lines up
 * and checks them): the priced lines now and there, how many were priced in Cape Town, and the
 * lines it couldn't price.
 */
export const DEMO_TOTALS: Record<string, { now: string; there: string; elsewhere: number; couldnt: string | null }> = {
  'af-south-1': { now: '298.298', there: '298.298', elsewhere: 0, couldnt: null },
  'af-south-1-los-1': { now: '298.298', there: '343.156', elsewhere: 2, couldnt: null },
  'eu-west-1': { now: '54.80', there: '46.00', elsewhere: 0, couldnt: '243.498' },
}

/** The API's rule (routes._location): the difference of the two shown figures, so they add up. */
function minus(a: Shown, b: Shown): Shown {
  const negated = b.amount.startsWith('-') ? b.amount.slice(1) : `-${b.amount}`
  return { ...a, amount: decText(addDec(parseDec(a.amount), parseDec(negated))) }
}

export function demoPlanner(accountId: string, currency: string, rate: string | null, today: string): RegionPlanner {
  const [firstDay, lastDay] = window(today)
  const show = (usd: string) => demoShow([{ usd }], currency, rate, today)[0]!
  const isUsd = (v: string) => /^\d/.test(v)
  const places = [CPT, LOS, EU]
  const lines: PlannerLine[] = DEMO_LINES.map(([service, usageType, quantity, now, ...at]) => ({
    accountId,
    service,
    usageType,
    regionId: 'af-south-1',
    quantity,
    unit: UNIT[service] ?? null,
    now: show(now),
    estimates: places.map((p, i): PlannerEstimate => {
      const v = at[i]!
      const parent = p === LOS && PARENT.has(service)
      return isUsd(v)
        ? { location: p.code, amount: show(v), reason: null, pricedIn: parent ? CPT.code : p.code }
        : { location: p.code, amount: null, reason: v, pricedIn: null }
    }),
  }))
  const none: LinesCost = { amount: null, lines: 0, unlistedLines: 0 }
  const locations = places.map((place, i): PlannerLocation => {
    const priced = DEMO_LINES.filter((l) => isUsd(l[4 + i]!)).length
    const totals = DEMO_TOTALS[place.code]!
    const now = show(totals.now)
    const there = show(totals.there)
    return {
      place,
      why: WHY[place.code]!,
      whySources: WHY_SOURCES[place.code]!,
      now,
      estimated: there,
      difference: minus(there, now),
      pricedLines: priced,
      elsewhere: totals.elsewhere ? [{ place: CPT, lines: totals.elsewhere }] : [],
      couldntPrice: totals.couldnt === null ? none : { amount: show(totals.couldnt), lines: DEMO_LINES.length - priced, unlistedLines: 0 },
    }
  })
  const cell = (location: string, status: ServiceStatus, note: string) => ({ location, status, text: STATUS_TEXT[status], note })
  const service = (family: string, label: string, lagos: ServiceStatus, note: string) => ({
    family,
    label,
    cells: [cell(CPT.code, 'here', SOURCE_REGIONS), cell(LOS.code, lagos, note), cell(EU.code, 'here', SOURCE_REGIONS)],
  })
  return {
    notice: DEMO_NOTICE,
    basis:
      'List prices before discounts, credits and commitments, for your last 30 days of usage. No latency figures: we show none without an official source.',
    firstDay,
    lastDay,
    locations,
    services: [
      service('rds', 'Amazon RDS', 'parent', SOURCE_LAGOS),
      service('s3', 'Amazon S3', 'parent', SOURCE_LAGOS),
      service('ebs', 'EBS disks', 'here', 'gp2 disks only; snapshots are kept in Africa (Cape Town)'),
      service('ec2', 'EC2 servers', 'here', 'T3, C5, R5, G4dn and M5 servers only'),
    ],
    lines,
    notCompared: none,
    noRegion: { amount: show('1.50'), lines: 2, unlistedLines: 0 },
    prices: { status: 'asked', text: DEMO_ASKED },
  }
}

const REGIONS: SourceRef = {
  title: 'AWS Regions',
  url: 'https://docs.aws.amazon.com/global-infrastructure/latest/regions/aws-regions.html',
  readOn: READ,
}
const ENABLE: SourceRef = {
  title: 'Enable or disable AWS Regions in your account',
  url: 'https://docs.aws.amazon.com/accounts/latest/reference/manage-acct-regions.html',
  readOn: READ,
}
const ZONES: SourceRef = {
  title: 'AWS Local Zones locations',
  url: 'https://aws.amazon.com/about-aws/global-infrastructure/localzones/locations/',
  readOn: READ,
}
const OPT_IN: SourceRef = {
  title: 'Getting started with AWS Local Zones',
  url: 'https://docs.aws.amazon.com/local-zones/latest/ug/getting-started.html',
  readOn: READ,
}
const s3Offer = (region: string, name: string): SourceRef => ({
  title: `AWS Price List: Amazon S3 in ${name}`,
  url: `https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonS3/current/${region}/index.json`,
  readOn: READ,
})

/** The API's words and sources (catalog.WHY): location.test.ts checks them against the capture. */
const WHY: Record<string, string> = {
  'af-south-1':
    'The only AWS Region in Africa (AWS Regions list, read 25 Dec 2026). An opt-in Region: an account administrator must enable it before it can be used.',
  'af-south-1-los-1':
    'The only AWS Region or Local Zone in Nigeria (AWS lists, read 25 Dec 2026): a Local Zone of Africa (Cape Town). An account administrator must enable Africa (Cape Town), then opt in to the Lagos zone, before it can be used.',
  'eu-west-1':
    'Lowest S3 Standard list prices of those compared: Ireland, London and Frankfurt (AWS Price List of 14 Dec 2026, read 25 Dec 2026). On by default in every AWS account.',
}
const WHY_SOURCES: Record<string, SourceRef[]> = {
  'af-south-1': [REGIONS, ENABLE],
  'af-south-1-los-1': [REGIONS, ZONES, OPT_IN],
  'eu-west-1': [s3Offer('eu-west-1', 'Europe (Ireland)'), s3Offer('eu-west-2', 'Europe (London)'), s3Offer('eu-central-1', 'Europe (Frankfurt)'), REGIONS],
}
