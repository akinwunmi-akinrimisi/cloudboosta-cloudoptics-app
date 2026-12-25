// The Jira routes (PRD v2 4b-JIRA, ADR-033), in the lazy Jira chunk: the main bundle carries only
// Api.jiraCall, which reaches nothing but these routes.
import type { Api, JiraIssueLink, JiraStatus } from '../../api/types'

export interface JiraProjectOption {
  id: string
  key: string
  name: string
}

export interface JiraIssueTypeOption {
  id: string
  name: string
}

export interface JiraTargetBody {
  siteId: string
  projectId: string
  issueTypeId: string
}

const seg = encodeURIComponent
const base = (t: string) => `/v1/tenants/${seg(t)}/integrations/jira`
const issue = (t: string, rec: string) => `/v1/tenants/${seg(t)}/recommendations/${seg(rec)}/jira-issue`

export function jiraApi(api: Pick<Api, 'jiraCall'>) {
  return {
    status: (t: string) => api.jiraCall<JiraStatus>('GET', base(t)),
    startConnect: (t: string) => api.jiraCall<{ authorizeUrl: string }>('POST', `${base(t)}/oauth/start`),
    finishConnect: (t: string, code: string, state: string) =>
      api.jiraCall<JiraStatus>('POST', `${base(t)}/oauth/callback`, { code, state }),
    projects: (t: string, site: string) => api.jiraCall<JiraProjectOption[]>('GET', `${base(t)}/projects?site=${seg(site)}`),
    issueTypes: (t: string, site: string, projectId: string) =>
      api.jiraCall<JiraIssueTypeOption[]>('GET', `${base(t)}/projects/${seg(projectId)}/issue-types?site=${seg(site)}`),
    setTarget: (t: string, target: JiraTargetBody) => api.jiraCall<JiraStatus>('PUT', `${base(t)}/target`, target),
    disconnect: (t: string) => api.jiraCall<void>('DELETE', base(t)),
    issues: (t: string, rec: string) => api.jiraCall<{ items: JiraIssueLink[] }>('GET', issue(t, rec)),
    /** 202 queued (or 200: the existing issue). `checkedJira` after an unconfirmed try. */
    createIssue: (t: string, rec: string, checkedJira = false) => api.jiraCall<JiraIssueLink>('POST', issue(t, rec), { checkedJira }),
  }
}

export type JiraCalls = ReturnType<typeof jiraApi>
