// 3a-HOLD-3b: what the web says after "Check again" when the check could not run.
//   - src/api/__fixtures__/connection.check_unavailable.json is the API's 503 answer to "Check
//     again" with inline jobs (checked against the live answer by apps/api/tests/
//     test_our_side_faults.py::test_3a_3_the_web_says_check_unavailable_in_the_apis_words).
import { describe, expect, it } from 'vitest'

import problem from '../api/__fixtures__/connection.check_unavailable.json'
import type { Connection } from '../api/types'
import { CHECK_UNAVAILABLE, couldntCheck } from './checkAgain'

const CHECKED = '2026-12-31T09:00:00.123456Z'

function conn(status: Connection['status'], lastValidatedAt: string | null): Connection {
  return {
    id: 'c1',
    provider: 'aws',
    awsAccountId: '210987654321',
    accountType: 'standalone',
    roleArn: '',
    status,
    createCurExport: true,
    curBucket: null,
    curPrefix: null,
    curExportArn: null,
    permissionChecks: [],
    lastError: null,
    lastValidatedAt,
    createdAt: CHECKED,
    stackName: 'cloudoptics-access',
    stackVersion: '2.4.0',
  }
}

describe('3a-3 a queued check that could not run', () => {
  it('3a-3 the words are the API check_unavailable title, from one place', () => {
    expect(problem.code).toBe('check_unavailable')
    expect(CHECK_UNAVAILABLE).toBe(problem.title)
  })

  it('3a-3 the status left validating with the last check time unchanged: could not check', () => {
    expect(couldntCheck(CHECKED, conn('healthy', CHECKED))).toBe(true)
    expect(couldntCheck(CHECKED, conn('failed', CHECKED))).toBe(true)
    // A new connection never checked: back to pending, still no time.
    expect(couldntCheck(null, conn('pending', null))).toBe(true)
  })

  it('3a-3 a check that stored a result (a new time) or is still validating says nothing', () => {
    expect(couldntCheck(CHECKED, conn('healthy', '2026-12-31T09:05:00Z'))).toBe(false)
    expect(couldntCheck(null, conn('failed', '2026-12-31T09:05:00Z'))).toBe(false)
    expect(couldntCheck(CHECKED, conn('validating', CHECKED))).toBe(false)
    // Nothing noted (no connection on the page yet): never a message.
    expect(couldntCheck(undefined, conn('pending', null))).toBe(false)
  })
})
