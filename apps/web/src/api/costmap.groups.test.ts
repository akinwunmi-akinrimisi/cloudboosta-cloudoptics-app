import { describe, expect, it } from 'vitest'

import capturedDetail from './__fixtures__/costmap-application.json'
import capturedAnswersDeploy from './__fixtures__/costmap.answers.json'
import capturedList from './__fixtures__/costmap-applications.json'
import capturedSettings from './__fixtures__/costmap-settings.json'
import type {
  ConnectionGroups,
  GroupAnswers,
  GroupDetail,
  GroupEdge,
  GroupMember,
  GroupSummary,
  Leftover,
  MapSettings,
} from './costmap'
import type { GroupAnswersDeploy } from './deploy'

// The TypeScript types against JSON the real API routes returned (apps/api
// tests/test_costmap_group_routes.py writes these files). Each key list below must name every
// field of its type (the `satisfies` checks that at compile time), and every captured object
// must carry exactly those keys, so the types and the server cannot drift apart.

const keys = <T>(shape: Record<keyof T, true>) => Object.keys(shape).sort()

const SUMMARY = keys<GroupSummary>({
  id: true,
  connectionId: true,
  name: true,
  suggestedName: true,
  signal: true,
  status: true,
  shared: true,
  edited: true,
  memberCount: true,
  newSinceConfirmed: true,
  goneSinceConfirmed: true,
  answered: true,
  version: true,
  current: true,
  mergedInto: true,
})
const DETAIL = keys<GroupDetail>({
  ...Object.fromEntries(SUMMARY.map((k) => [k, true])),
  source: true,
  confirmedAt: true,
  confirmedWithoutEdit: true,
  include: true,
  exclude: true,
  members: true,
  truncated: true,
  edges: true,
  linked: true,
  answers: true,
  couldntSee: true,
  addable: true,
  addableTruncated: true,
} as Record<keyof GroupDetail, true>)
const ENTRY = keys<ConnectionGroups>({
  connectionId: true,
  snapshotId: true,
  build: true,
  groups: true,
  groupsTruncated: true,
  notInApplication: true,
})
const MEMBER = keys<GroupMember>({
  nodeId: true,
  kind: true,
  name: true,
  shortId: true,
  region: true,
  az: true,
  subnetType: true,
  role: true,
  reason: true,
  confidence: true,
  newSinceConfirmed: true,
  alsoMatches: true,
})
const EDGE = keys<GroupEdge>({ src: true, dst: true, kind: true, provenance: true, confidence: true, evidence: true })
const ANSWERS = keys<GroupAnswers>({
  live: true,
  downtime: true,
  sensitivity: true,
  busiest: true,
  busiestTz: true,
  complete: true,
  answeredAt: true,
})
const ANSWERS_DEPLOY = keys<Required<GroupAnswersDeploy>>({
  live: true,
  downtime: true,
  sensitivity: true,
  busiest: true,
  busiestTz: true,
  complete: true,
  answeredAt: true,
  replaceable: true,
  firstRequestDelay: true,
})
const LEFTOVER = keys<Leftover>({ accountId: true, region: true, count: true })
const SETTINGS = keys<MapSettings>({ appTagKeys: true, envTagKeys: true })

const sorted = (o: object) => Object.keys(o).sort()

describe('costmap group types', () => {
  it('types match captured server JSON', () => {
    const list = capturedList as unknown as ConnectionGroups[]
    expect(list.length).toBeGreaterThan(0)
    for (const entry of list) {
      expect(sorted(entry)).toEqual(ENTRY)
      expect(sorted(entry.build)).toEqual(['builtAt', 'state'])
      for (const g of entry.groups) expect(sorted(g)).toEqual(SUMMARY)
      for (const l of entry.notInApplication) expect(sorted(l)).toEqual(LEFTOVER)
    }
    const statuses = new Set(list.flatMap((e) => e.groups.map((g) => g.status)))
    expect(statuses).toEqual(new Set(['suggested', 'confirmed', 'rejected']))

    const detail = capturedDetail as unknown as GroupDetail
    expect(sorted(detail)).toEqual(DETAIL)
    expect(detail.members.length).toBeGreaterThan(0)
    for (const m of detail.members) expect(sorted(m)).toEqual(MEMBER)
    expect(new Set(detail.members.map((m) => m.role))).toEqual(new Set(['member', 'shared_use']))
    for (const e of detail.edges) expect(sorted(e)).toEqual(EDGE)
    expect(detail.edges.some((e) => e.provenance === 'inferred')).toBe(true)
    expect(sorted(detail.answers!)).toEqual(ANSWERS)
    for (const a of detail.addable) expect(sorted(a)).toEqual(['kind', 'name', 'nodeId', 'region', 'shortId'])
    for (const c of detail.couldntSee)
      expect(sorted(c)).toEqual(['costShown', 'costUsd', 'detail', 'item', 'key', 'link'])

    expect(sorted(capturedSettings)).toEqual(SETTINGS)
  })

  it('answers with questions 5 and 6 match the captured server JSON (plan Task 22)', () => {
    // apps/api tests/test_costmap_answers_q5_q6.py writes this for a workspace with deployment
    // advice: both keys are always present there, so the form asks and sends them.
    const answers = capturedAnswersDeploy as unknown as GroupAnswersDeploy
    expect(sorted(answers)).toEqual(ANSWERS_DEPLOY)
    expect([answers.replaceable, answers.firstRequestDelay]).toEqual(['yes', 'no'])
  })
})
