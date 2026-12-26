// 4b-JIRA (ADR-033): the captures written by the API's own tests parse as the declared types,
// field for field, and the Jira calls (the lazy chunk's pages/jira/api.ts over HttpApi.jiraCall)
// send the routes and bodies the API takes, and nothing else.
//   - src/api/__fixtures__/jira.status.json and jira.issues.json, written by
//     apps/api/tests/test_jira_issues.py::test_a_member_creates_the_issue_and_the_recommendation_shows_it
import { afterEach, describe, expect, it, vi } from 'vitest'

import issues from './__fixtures__/jira.issues.json'
import status from './__fixtures__/jira.status.json'
import { jiraApi } from '../pages/jira/api'
import { mismatch, type Shape } from './captureShape'
import { HttpApi } from './http'
import type { JiraIssueLink, JiraStatus } from './types'

const SITE: Shape = { id: 'string', name: 'string', url: 'string' }
const STATUS: Shape = {
  configured: 'boolean',
  status: { oneOf: ['not_connected', 'connected', 'reconnect'] },
  site: { either: [SITE, 'null'] },
  sites: [SITE],
  project: { either: [{ id: 'string', key: 'string', name: 'string' }, 'null'] },
  issueType: { either: [{ id: 'string', name: 'string' }, 'null'] },
  ready: 'boolean',
  connectedAt: 'string|null',
  connectedBy: 'string|null',
  lastUsedAt: 'string|null',
  accessRefused: 'boolean',
}
const LINK: Shape = {
  id: 'string',
  recommendationId: 'string',
  siteUrl: 'string',
  status: { oneOf: ['queued', 'sending', 'created', 'failed'] },
  issueKey: 'string|null',
  issueUrl: 'string|null',
  errorCode: 'string|null',
  requestedAt: 'string',
  createdAt: 'string|null',
}

describe('Jira captures', () => {
  it('parse as JiraStatus and the issue links', () => {
    expect(mismatch(status, STATUS)).toBeNull()
    expect(mismatch(issues, { items: [LINK] })).toBeNull()
    const typed: JiraStatus = status as JiraStatus
    const link: JiraIssueLink = issues.items[0] as JiraIssueLink
    expect(typed.ready && link.issueUrl?.endsWith(`/browse/${link.issueKey}`)).toBe(true)
    // A field the API does not send fails here, not on a screen.
    expect(mismatch({ ...status, tokens: 'x' }, STATUS)).toMatch(/tokens/)
  })
})

describe('HttpApi Jira routes', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('sends each request to its route with its body', async () => {
    const sent: [string, string, unknown][] = []
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init: RequestInit) => {
        sent.push([init.method ?? 'GET', url, init.body ? JSON.parse(init.body as string) : undefined])
        return new Response(init.method === 'DELETE' ? null : JSON.stringify(status), {
          status: init.method === 'DELETE' ? 204 : 200,
          headers: { 'content-type': 'application/json' },
        })
      }),
    )
    const jira = jiraApi(new HttpApi('/api'))
    const target = { siteId: 'c1', projectId: '10000', issueTypeId: '10002' }
    await jira.status('t')
    await jira.startConnect('t')
    await jira.finishConnect('t', 'code', 'state')
    await jira.projects('t', 'c1')
    await jira.issueTypes('t', 'c1', '10000')
    await jira.setTarget('t', target)
    await jira.disconnect('t')
    await jira.issues('t', 'r')
    await jira.createIssue('t', 'r', true)
    const base = '/api/v1/tenants/t/integrations/jira'
    expect(sent).toEqual([
      ['GET', base, undefined],
      ['POST', `${base}/oauth/start`, undefined],
      ['POST', `${base}/oauth/callback`, { code: 'code', state: 'state' }],
      ['GET', `${base}/projects?site=c1`, undefined],
      ['GET', `${base}/projects/10000/issue-types?site=c1`, undefined],
      ['PUT', `${base}/target`, target],
      ['DELETE', base, undefined],
      ['GET', '/api/v1/tenants/t/recommendations/r/jira-issue', undefined],
      ['POST', '/api/v1/tenants/t/recommendations/r/jira-issue', { checkedJira: true }],
    ])
  })

  it('reaches only the Jira routes', async () => {
    const fetch = vi.fn(async () => new Response('{}', { status: 200, headers: { 'content-type': 'application/json' } }))
    vi.stubGlobal('fetch', fetch)
    const api = new HttpApi('/api')
    for (const path of [
      '/v1/tenants/t',
      '/v1/tenants/t/connections',
      '/v1/tenants/t/integrations/jira-other',
      '/v1/tenants/t/integrations/jira/../../members',
      '/v1/tenants/t/integrations/jira/%2e%2e/%2E%2E/members',
      '/v1/tenants/../admin/integrations/jira',
      '/v1/tenants/t/recommendations/r/jira-issue/../../r2',
      '/v1/admin/integrations/jira',
      'https://evil.example/v1/tenants/t/integrations/jira',
      '//evil.example/v1/tenants/t/integrations/jira',
      // Paths that would leave the Jira routes are refused.
      '/v1/tenants/t/integrations/jira/a\\..\\..\\..\\..\\other\\route',
      '/v1/tenants/t/integrations/jira/\t../\t../\t../\t../other/route',
      '/v1/tenants/t/integrations/jira/\n../\n../\n../members',
      '/v1/tenants/t/integrations/jira/x\\%2e%2e\\%2E%2E\\members',
      '/v1/tenants/t\\..\\u2/integrations/jira',
      '/v1/tenants/t/integrations/jira/x/.%2e/.%2E/members',
      '/v1/tenants/t/integrations/jira/projects ',
      '/v1/tenants/t/integrations/jira/projects#x',
      '/v1/tenants/t/integrations/jira/projects?site=a b',
      '/v1/tenants/t/integrations/jira/pr\u00f6jects',
      '/v1/tenants/t?/integrations/jira',
      '/v1/tenants/t/recommendations/r?/jira-issue',
      '/v1/tenants/t/integrations/jira/projects/x%2Fy/issue-types',
    ]) {
      await expect(api.jiraCall('GET', path), path).rejects.toThrow('Not a Jira route.')
    }
    expect(fetch).not.toHaveBeenCalled()
    // No Jira id needs encoding, so a value that would be encoded is refused too.
    await expect(jiraApi(api).issueTypes('t', 'c1', '../../members')).rejects.toThrow('Not a Jira route.')
    await expect(jiraApi(api).issueTypes('t', 'c1', 'x/../../members')).rejects.toThrow('Not a Jira route.')
    expect(fetch).not.toHaveBeenCalled()
    await jiraApi(api).issueTypes('t', 'c1', '10000')
    expect(fetch).toHaveBeenCalledWith('/api/v1/tenants/t/integrations/jira/projects/10000/issue-types?site=c1', expect.anything())
  })
})
