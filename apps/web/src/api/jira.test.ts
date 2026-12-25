// 4b-JIRA (ADR-033): the captures written by the API's own tests parse as the declared types,
// field for field, and the HTTP client sends the routes and bodies the API takes.
//   - src/api/__fixtures__/jira.status.json and jira.issues.json, written by
//     apps/api/tests/test_jira_issues.py::test_a_member_creates_the_issue_and_the_recommendation_shows_it
import { afterEach, describe, expect, it, vi } from 'vitest'

import issues from './__fixtures__/jira.issues.json'
import status from './__fixtures__/jira.status.json'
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
    const api = new HttpApi('/api')
    const target = { siteId: 'c1', projectId: '10000', issueTypeId: '10002' }
    await api.jiraStatus('t')
    await api.startJiraConnect('t')
    await api.finishJiraConnect('t', 'code', 'state')
    await api.jiraProjects('t', 'c1')
    await api.jiraIssueTypes('t', 'c1', '10000')
    await api.setJiraTarget('t', target)
    await api.disconnectJira('t')
    await api.jiraIssues('t', 'r')
    await api.createJiraIssue('t', 'r', true)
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
})
