/**
 * The demo's data-location map and region planner (PRD v2 LOC, ADR-035), shaped exactly as the API
 * answers (apps/api/src/cloudoptics/location/routes.py; captures in __fixtures__/location.*.json,
 * checked by location.test.ts). Words, rule texts and sources are the API's own. Prices are the
 * real list prices of the API's test fixture (read 25 Dec 2026); the usage is made up.
 */
import { addDec, decText, mulDec, parseDec } from '../lib/decimal'
import { demoShow } from './demoMoney'
import type { DataMap, LocationPlace, PlannerEstimate, PlannerLine, RegionPlanner, RuleText, ServiceStatus } from './types'

const CPT: LocationPlace = { code: 'af-south-1', name: 'Africa (Cape Town)', country: 'South Africa', kind: 'region', parent: null }
const LOS: LocationPlace = { code: 'af-south-1-los-1', name: 'Nigeria (Lagos)', country: 'Nigeria', kind: 'local_zone', parent: 'af-south-1' }
const EU: LocationPlace = { code: 'eu-west-1', name: 'Europe (Ireland)', country: 'Ireland', kind: 'region', parent: null }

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
    'Paragraph 2: payments transaction data generated within Nigeria are stored and managed in Nigeria; full compliance effective January 1, 2027.',
  ),
  rule(
    'cbn-faq-2026-11-04',
    'Frequently asked questions on the data localisation circular (updated 4 November 2026)',
    CBN,
    'https://www.cbn.gov.ng/Out/2026/CCD/FAQ%20Data%20Localisation%20Updated%2004-11-2026.pdf',
    'Question 7: backup environments, disaster recovery sites, archives and replicated databases should all be located within Nigeria. The FAQ says the circular prevails.',
  ),
  rule(
    'ndpa-2023',
    'Nigeria Data Protection Act, 2023 (Act No. 37), Part VIII, sections 41 to 43',
    NDPC,
    'https://ndpc.gov.ng/wp-content/uploads/2024/03/Nigeria_Data_Protection_Act_2023.pdf',
    'Section 41: personal data is transferred from Nigeria to another country only with an adequate level of protection or under section 43, and the basis is recorded.',
  ),
  rule(
    'ke-dpa-2019',
    'Data Protection Act, 2019 (No. 24 of 2019), Part VI, sections 48 to 50, as published in 2019 (later amendments not checked)',
    ODPC,
    'https://www.odpc.go.ke/wp-content/uploads/2024/02/TheDataProtectionAct__No24of2019.pdf',
    'Section 50: the Cabinet Secretary may prescribe processing that shall only be effected through a server or a data centre located in Kenya.',
  ),
  rule(
    'ke-regs-2021',
    'Data Protection (General) Regulations, 2021 (Legal Notice 263), regulation 26',
    ODPC,
    'https://www.odpc.go.ke/wp-content/uploads/2024/03/THE-DATA-PROTECTION-GENERAL-REGULATIONS-2021-1.pdf',
    'Regulation 26: processing for the listed strategic interests of the state is done through a server and data centre in Kenya, or keeps at least one serving copy there.',
  ),
  rule('ndpa-gaid-2025', 'Nigeria Data Protection Act General Application and Implementation Directive, 2025', NDPC, null, null),
]

export const DEMO_NOTICE =
  'Information only, not legal advice: where your AWS bill says your data is stored, and the rule texts we have read. Ask a lawyer how the rules apply to you.'

function window(today: string): [string, string] {
  const last = new Date(`${today}T00:00:00Z`)
  last.setUTCDate(last.getUTCDate() - 1)
  const first = new Date(last)
  first.setUTCDate(first.getUTCDate() - 29)
  return [first.toISOString().slice(0, 10), last.toISOString().slice(0, 10)]
}

export function demoDataMap(accountId: string, today: string): DataMap {
  const [firstDay, lastDay] = window(today)
  const row = (service: string, kind: 'storage' | 'database', place: LocationPlace | null, usageTypes: string[], resourceIds: string[]) => ({
    accountId,
    service,
    kind,
    regionId: place?.code ?? null,
    place,
    where: place === null ? ('couldnt_tell' as const) : place.country === 'Nigeria' ? ('inside' as const) : ('outside' as const),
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
    outside: 2,
    couldntTell: 1,
    rows: [
      row('Amazon RDS', 'database', EU, ['EU-InstanceUsage:db.t3.medium', 'EU-RDS:GP2-Storage'], [`arn:aws:rds:eu-west-1:${accountId}:db:payments`]),
      row('Amazon S3', 'storage', CPT, ['AFS1-Requests-Tier1', 'AFS1-TimedStorage-ByteHrs'], ['receipts-archive', 'statements']),
      row('Amazon S3', 'storage', null, ['Requests-Tier1'], []),
      row('Amazon EBS', 'storage', LOS, ['LOS1-EBS:VolumeUsage.gp2'], ['vol-0a1b2c3d4e5f60718']),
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
const NOT_CACHED = "Price not fetched yet; we've asked for it"
const SEVERAL = "AWS lists several prices for this and your bill doesn't say which"

/** [service, usage type, quantity, now, Cape Town, Lagos, Europe]: a USD string, or why there is none. */
type DemoLine = [string, string, string, string, string, string, string]
const LINES: DemoLine[] = [
  ['Amazon RDS', 'AFS1-InstanceUsage:db.t3.medium', '720', '100.00', '100.00', '100.00', SEVERAL],
  ['EC2 servers', 'AFS1-BoxUsage:t3.medium', '1440', '78.048', '78.048', '89.856', NOT_CACHED],
  ['EBS disks', 'AFS1-EBS:VolumeUsage.gp2', '500', '65.45', '65.45', '98.50', NOT_CACHED],
  ['Amazon S3', 'AFS1-TimedStorage-ByteHrs', '2000', '54.80', '54.80', '54.80', '46.00'],
]

export function demoPlanner(accountId: string, currency: string, rate: string | null, today: string): RegionPlanner {
  const [firstDay, lastDay] = window(today)
  const show = (usd: string) => demoShow([{ usd }], currency, rate, today)[0]!
  const isUsd = (v: string) => /^\d/.test(v)
  const places = [CPT, LOS, EU]
  const lines: PlannerLine[] = LINES.map(([service, usageType, quantity, now, ...at]) => ({
    accountId,
    service,
    usageType,
    regionId: 'af-south-1',
    quantity: `${quantity}.000000`,
    now: show(now),
    estimates: places.map((p, i): PlannerEstimate => {
      const v = at[i]!
      const parent = p === LOS && (service === 'Amazon S3' || service === 'Amazon RDS')
      return isUsd(v)
        ? { location: p.code, amount: show(v), reason: null, pricedIn: parent ? CPT.code : p.code }
        : { location: p.code, amount: null, reason: v, pricedIn: null }
    }),
  }))
  const sum = (values: string[]) => decText(values.reduce((t, v) => addDec(t, parseDec(v)), parseDec('0')))
  const minus = (a: string, b: string) => decText(addDec(parseDec(a), mulDec(parseDec(b), parseDec('-1'))))
  const locations = places.map((place, i) => {
    const priced = LINES.filter((l) => isUsd(l[3 + i]!))
    const left = LINES.filter((l) => !isUsd(l[3 + i]!))
    const now = sum(priced.map((l) => l[3]))
    const there = sum(priced.map((l) => l[3 + i]!))
    return {
      place,
      why: WHY[place.code]!,
      now: priced.length ? show(now) : null,
      estimated: priced.length ? show(there) : null,
      difference: priced.length ? show(minus(there, now)) : null,
      couldntPrice: left.length ? show(sum(left.map((l) => l[3]))) : null,
      pricedLines: priced.length,
      couldntPriceLines: left.length,
    }
  })
  const cell = (location: string, status: ServiceStatus, note: string) => ({ location, status, text: STATUS_TEXT[status], note })
  const service = (family: string, label: string, lagos: ServiceStatus, note: string) => ({
    family,
    label,
    cells: [cell(CPT.code, 'here', SOURCE_REGIONS), cell(LOS.code, lagos, note), cell(EU.code, 'here', SOURCE_REGIONS)],
  })
  return {
    basis:
      'List prices before discounts, credits and commitments, for your last 30 days of usage. No latency figures: we show none without an official source.',
    firstDay,
    lastDay,
    locations,
    services: [
      service('rds', 'Amazon RDS', 'parent', SOURCE_LAGOS),
      service('s3', 'Amazon S3', 'parent', SOURCE_LAGOS),
      service('ebs', 'EBS disks', 'here', 'gp2 disks only'),
      service('ec2', 'EC2 servers', 'here', 'T3, C5, R5, G4dn and M5 servers only'),
    ],
    lines,
    notCompared: null,
    notComparedLines: 0,
    globalCost: null,
    globalLines: 0,
    pricesAsked: true,
  }
}

const WHY: Record<string, string> = {
  'af-south-1': 'The AWS Region nearest Nigeria and Kenya.',
  'af-south-1-los-1': 'The only AWS location in Nigeria: a Local Zone of Africa (Cape Town).',
  'eu-west-1':
    'The Europe Region with the lowest AWS list prices of those we compared (Ireland, London, Frankfurt), on by default in every AWS account.',
}
