import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ReactNode } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import issues from '../../api/__fixtures__/jira.issues.json'
import status from '../../api/__fixtures__/jira.status.json'
import type { Api, JiraIssueLink, JiraStatus } from '../../api/types'
import { ApiError } from '../../api/types'
import { ApiProvider } from '../../app/context'
import { JIRA_SIGN_IN_KEY, JiraCallback, JiraCard, JiraIssue, browser } from './Jira'

vi.mock('@tanstack/react-router', () => ({
  Link: ({ children }: { children: ReactNode }) => <a href="/settings">{children}</a>,
}))

const READY = status as JiraStatus
const CREATED = issues.items[0] as JiraIssueLink

function wrap(api: Partial<Api>, children: ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <ApiProvider api={api as Api}>
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    </ApiProvider>,
  )
}

describe('Create Jira issue (a recommendation)', () => {
  it('a member creates the issue; the recommendation then shows its key and link', async () => {
    let items: JiraIssueLink[] = []
    const api = {
      jiraStatus: vi.fn(async () => READY),
      jiraIssues: vi.fn(async () => ({ items })),
      createJiraIssue: vi.fn(async () => {
        items = [CREATED]
        return CREATED
      }),
    }
    wrap(api, <JiraIssue tenantId="t" recommendationId="r" canCreate />)
    await userEvent.click(await screen.findByRole('button', { name: 'Create Jira issue' }))
    expect(api.createJiraIssue).toHaveBeenCalledWith('t', 'r', false)
    const link = await screen.findByRole('link', { name: 'Jira issue EX-21' })
    expect(link.getAttribute('href')).toBe(CREATED.issueUrl)
    expect(link.getAttribute('rel')).toBe('noreferrer')
    expect(screen.queryByRole('button')).toBeNull()
  })

  it('a viewer sees the issue but no button; an unconfirmed try asks the person to check Jira first', async () => {
    const failed = { ...CREATED, status: 'failed', issueKey: null, issueUrl: null, errorCode: 'unconfirmed' } as JiraIssueLink
    const api = { jiraStatus: vi.fn(async () => READY), jiraIssues: vi.fn(async () => ({ items: [failed] })), createJiraIssue: vi.fn(async () => CREATED) }
    const { unmount } = wrap(api, <JiraIssue tenantId="t" recommendationId="r" canCreate={false} />)
    expect(await screen.findByText(/Look for it in the Jira project first/)).toBeTruthy()
    expect(screen.queryByRole('button')).toBeNull()
    unmount()
    wrap(api, <JiraIssue tenantId="t" recommendationId="r" canCreate />)
    await userEvent.click(await screen.findByRole('button', { name: 'There is no issue in Jira: try again' }))
    expect(api.createJiraIssue).toHaveBeenCalledWith('t', 'r', true)
  })

  it('not set up yet: says an admin can connect Jira', async () => {
    const api = { jiraStatus: vi.fn(async () => ({ ...READY, ready: false })), jiraIssues: vi.fn(async () => ({ items: [] })) }
    wrap(api, <JiraIssue tenantId="t" recommendationId="r" canCreate />)
    expect(await screen.findByText(/An admin can connect Jira in Settings/)).toBeTruthy()
    expect(screen.queryByRole('button')).toBeNull()
  })
})

describe('Jira in Settings', () => {
  afterEach(() => {
    vi.restoreAllMocks()
    sessionStorage.clear()
  })

  it('Connect Jira remembers the workspace and the state, then opens Atlassian', async () => {
    const go = vi.spyOn(browser, 'go').mockImplementation(() => {})
    const url = 'https://auth.atlassian.com/authorize?audience=api.atlassian.com&state=abc123'
    const api = {
      jiraStatus: vi.fn(async () => ({ ...READY, status: 'not_connected', site: null, sites: [], ready: false }) as JiraStatus),
      startJiraConnect: vi.fn(async () => ({ authorizeUrl: url })),
    }
    wrap(api, <JiraCard tenantId="t" />)
    await userEvent.click(await screen.findByRole('button', { name: 'Connect Jira' }))
    await waitFor(() => expect(go).toHaveBeenCalledWith(url))
    expect(JSON.parse(sessionStorage.getItem(JIRA_SIGN_IN_KEY)!)).toEqual({ tenantId: 't', state: 'abc123' })
  })

  it('connected: chooses the project and the kind of issue, and says where Atlassian keeps the app', async () => {
    const api = {
      jiraStatus: vi.fn(async () => ({ ...READY, project: null, issueType: null, ready: false })),
      jiraProjects: vi.fn(async () => [{ id: '10000', key: 'EX', name: 'Example' }]),
      jiraIssueTypes: vi.fn(async () => [{ id: '10002', name: 'Task' }]),
      setJiraTarget: vi.fn(async () => READY),
    }
    wrap(api, <JiraCard tenantId="t" />)
    await screen.findByRole('option', { name: 'Example (EX)' })
    await userEvent.selectOptions(screen.getByRole('combobox', { name: /^Project/ }), '10000')
    await screen.findByRole('option', { name: 'Task' })
    await userEvent.selectOptions(screen.getByRole('combobox', { name: /^Kind of issue/ }), '10002')
    await userEvent.click(screen.getByRole('button', { name: 'Save' }))
    expect(api.setJiraTarget).toHaveBeenCalledWith('t', { siteId: READY.site!.id, projectId: '10000', issueTypeId: '10002' })
    expect(await screen.findByText(/New issues go to/)).toBeTruthy()
    expect(screen.getByText(/Connected apps in your Atlassian account/)).toBeTruthy()
  })
})

describe('The sign-in callback page', () => {
  beforeEach(() => sessionStorage.clear())

  it('finishes the sign-in only for the state this browser started', async () => {
    const api = { finishJiraConnect: vi.fn(async () => READY) }
    sessionStorage.setItem(JIRA_SIGN_IN_KEY, JSON.stringify({ tenantId: 't', state: 'mine' }))
    wrap(api, <JiraCallback code="c" state="mine" />)
    expect(await screen.findByText(/Jira is connected/)).toBeTruthy()
    expect(api.finishJiraConnect).toHaveBeenCalledWith('t', 'c', 'mine')
    expect(sessionStorage.getItem(JIRA_SIGN_IN_KEY)).toBeNull()
  })

  it('refuses a state it did not start, without asking the API', async () => {
    const api = { finishJiraConnect: vi.fn(async () => READY) }
    sessionStorage.setItem(JIRA_SIGN_IN_KEY, JSON.stringify({ tenantId: 't', state: 'mine' }))
    wrap(api, <JiraCallback code="c" state="someone-elses" />)
    expect(await screen.findByText(/did not start here/)).toBeTruthy()
    expect(api.finishJiraConnect).not.toHaveBeenCalled()
  })

  it("shows the API's refusal", async () => {
    const api = { finishJiraConnect: vi.fn(async () => Promise.reject(new ApiError(400, 'This sign-in has expired or was already used.'))) }
    sessionStorage.setItem(JIRA_SIGN_IN_KEY, JSON.stringify({ tenantId: 't', state: 'mine' }))
    wrap(api, <JiraCallback code="c" state="mine" />)
    expect(await screen.findByText(/expired or was already used/)).toBeTruthy()
  })
})
