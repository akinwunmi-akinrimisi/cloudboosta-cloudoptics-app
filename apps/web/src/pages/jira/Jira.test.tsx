import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ReactNode } from 'react'
import { afterEach, beforeEach, describe, expect, it, type Mock, vi } from 'vitest'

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

type Answer = (body?: unknown) => Promise<unknown>

/** An Api whose one Jira call answers the given routes: "METHOD path", the path after
 *  /v1/tenants/t. Any other route fails the test. */
function jira(routes: Record<string, Answer>): { jiraCall: Mock<(method: string, path: string, body?: unknown) => Promise<unknown>> } {
  return {
    jiraCall: vi.fn(async (method: string, path: string, body?: unknown) => {
      const key = `${method} ${path.replace(/^\/v1\/tenants\/t/, '')}`
      const answer = routes[key]
      if (!answer) throw new Error(`unexpected ${key}`)
      return answer(body)
    }),
  }
}

const STATUS = 'GET /integrations/jira'
const ISSUES = 'GET /recommendations/r/jira-issue'
const CREATE = 'POST /recommendations/r/jira-issue'
const SITE = encodeURIComponent(READY.site!.id)

function wrap(api: object, children: ReactNode) {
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
    let answer: (link: JiraIssueLink) => void = () => {}
    const api = jira({
      [STATUS]: async () => READY,
      [ISSUES]: async () => ({ items }),
      [CREATE]: () =>
        new Promise((resolve) => {
          answer = (link) => {
            items = [link]
            resolve(link)
          }
        }),
    })
    wrap(api, <JiraIssue tenantId="t" recommendationId="r" canCreate />)
    await userEvent.click(await screen.findByRole('button', { name: 'Create Jira issue' }))
    expect(api.jiraCall).toHaveBeenCalledWith('POST', '/v1/tenants/t/recommendations/r/jira-issue', { checkedJira: false })
    // The button goes; focus moves to the result line, which says what is happening (WCAG 2.4.3, 4.1.3).
    const result = screen.getByRole('status')
    expect(document.activeElement).toBe(result)
    expect(await within(result).findByText('Creating the Jira issue…')).toBeTruthy()
    expect(screen.queryByRole('button')).toBeNull()
    answer(CREATED)
    const link = await within(result).findByRole('link', { name: 'Jira issue EX-21' })
    expect(link.getAttribute('href')).toBe(CREATED.issueUrl)
    expect(link.getAttribute('rel')).toBe('noreferrer')
    expect(screen.queryByRole('button')).toBeNull()
  })

  it('a viewer sees the issue but no button; an unconfirmed try asks the person to check Jira first', async () => {
    const failed = { ...CREATED, status: 'failed', issueKey: null, issueUrl: null, errorCode: 'unconfirmed' } as JiraIssueLink
    const api = jira({ [STATUS]: async () => READY, [ISSUES]: async () => ({ items: [failed] }), [CREATE]: async () => CREATED })
    const { unmount } = wrap(api, <JiraIssue tenantId="t" recommendationId="r" canCreate={false} />)
    expect(await screen.findByText(/Look for it in the Jira project first/)).toBeTruthy()
    expect(screen.queryByRole('button')).toBeNull()
    unmount()
    wrap(api, <JiraIssue tenantId="t" recommendationId="r" canCreate />)
    await userEvent.click(await screen.findByRole('button', { name: 'There is no issue in Jira: try again' }))
    expect(api.jiraCall).toHaveBeenCalledWith('POST', '/v1/tenants/t/recommendations/r/jira-issue', { checkedJira: true })
  })

  it.each([
    ['not_prepared', /could not put this recommendation into an issue\. Nothing was sent to Jira/],
    ['bad_description', /in a form Jira accepts\. Nothing was sent to Jira/],
    ['site_changed', /moved to another site/],
    ['not_connected', /Jira was disconnected/],
    ['unavailable', /could not be reached\. Nothing was created/],
  ])('a link that failed with %s says why, in the result line', async (code, words) => {
    const failed = { ...CREATED, status: 'failed', issueKey: null, issueUrl: null, errorCode: code } as JiraIssueLink
    wrap(jira({ [STATUS]: async () => READY, [ISSUES]: async () => ({ items: [failed] }) }), <JiraIssue tenantId="t" recommendationId="r" canCreate />)
    expect(await within(await screen.findByRole('status')).findByText(words)).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy()
  })

  it("the API's refusal is said in the result line", async () => {
    const api = jira({
      [STATUS]: async () => READY,
      [ISSUES]: async () => ({ items: [] }),
      [CREATE]: async () => Promise.reject(new ApiError(503, 'Jira is busy. Try again in 30 seconds.')),
    })
    wrap(api, <JiraIssue tenantId="t" recommendationId="r" canCreate />)
    await userEvent.click(await screen.findByRole('button', { name: 'Create Jira issue' }))
    expect(await within(screen.getByRole('status')).findByText('Jira is busy. Try again in 30 seconds.')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Create Jira issue' })).toBeTruthy()
  })

  it('not set up yet: says an admin can connect Jira', async () => {
    const api = jira({ [STATUS]: async () => ({ ...READY, ready: false }), [ISSUES]: async () => ({ items: [] }) })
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
    const api = jira({
      [STATUS]: async () => ({ ...READY, status: 'not_connected', site: null, sites: [], ready: false }) as JiraStatus,
      'POST /integrations/jira/oauth/start': async () => ({ authorizeUrl: url }),
    })
    wrap(api, <JiraCard tenantId="t" />)
    await userEvent.click(await screen.findByRole('button', { name: 'Connect Jira' }))
    await waitFor(() => expect(go).toHaveBeenCalledWith(url))
    expect(JSON.parse(sessionStorage.getItem(JIRA_SIGN_IN_KEY)!)).toEqual({ tenantId: 't', state: 'abc123' })
  })

  it('connected: chooses the project and the kind of issue, and says where Atlassian keeps the app', async () => {
    const api = jira({
      [STATUS]: async () => ({ ...READY, project: null, issueType: null, ready: false }),
      [`GET /integrations/jira/projects?site=${SITE}`]: async () => [{ id: '10000', key: 'EX', name: 'Example' }],
      [`GET /integrations/jira/projects/10000/issue-types?site=${SITE}`]: async () => [{ id: '10002', name: 'Task' }],
      'PUT /integrations/jira/target': async () => READY,
    })
    wrap(api, <JiraCard tenantId="t" />)
    await screen.findByRole('option', { name: 'Example (EX)' })
    await userEvent.selectOptions(screen.getByRole('combobox', { name: /^Project/ }), '10000')
    await screen.findByRole('option', { name: 'Task' })
    await userEvent.selectOptions(screen.getByRole('combobox', { name: /^Kind of issue/ }), '10002')
    await userEvent.click(screen.getByRole('button', { name: 'Save' }))
    expect(api.jiraCall).toHaveBeenCalledWith('PUT', '/v1/tenants/t/integrations/jira/target', {
      siteId: READY.site!.id,
      projectId: '10000',
      issueTypeId: '10002',
    })
    expect(await screen.findByText(/New issues go to/)).toBeTruthy()
    expect(screen.getByText(/Connected apps in your Atlassian account/)).toBeTruthy()
  })

  it('says who connected Jira, when it was last used, and that Atlassian ends an unused grant after 90 days', async () => {
    wrap(jira({ [STATUS]: async () => READY }), <JiraCard tenantId="t" />)
    const line = await screen.findByText(/Connected by Test User\./)
    expect(line.textContent).toMatch(/Last used 25 Dec 2026, \d\d:\d\d .+\. Atlassian ends the access if it goes unused for 90 days\./)
  })

  it('a sign-in that needs connecting again says why it can be', async () => {
    wrap(jira({ [STATUS]: async () => ({ ...READY, status: 'reconnect', ready: false }) as JiraStatus }), <JiraCard tenantId="t" />)
    expect(await screen.findByText(/the admin who connected Jira left the workspace or is no longer an admin/)).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Connect Jira' })).toBeTruthy()
  })

  it('access Atlassian refuses: says so and offers Connect Jira without disconnecting first', async () => {
    const go = vi.spyOn(browser, 'go').mockImplementation(() => {})
    const url = 'https://auth.atlassian.com/authorize?audience=api.atlassian.com&state=again1'
    const api = jira({
      [STATUS]: async () => ({ ...READY, accessRefused: true }),
      'POST /integrations/jira/oauth/start': async () => ({ authorizeUrl: url }),
    })
    wrap(api, <JiraCard tenantId="t" />)
    expect(await screen.findByText(/Jira is refusing Cloudoptics’ access/)).toBeTruthy()
    // Still connected: the target and Disconnect stay.
    expect(screen.getByRole('button', { name: 'Disconnect Jira' })).toBeTruthy()
    await userEvent.click(screen.getByRole('button', { name: 'Connect Jira' }))
    await waitFor(() => expect(go).toHaveBeenCalledWith(url))
  })

  it('a connection Atlassian accepts offers no second Connect Jira', async () => {
    wrap(jira({ [STATUS]: async () => READY }), <JiraCard tenantId="t" />)
    await screen.findByRole('button', { name: 'Disconnect Jira' })
    expect(screen.queryByRole('button', { name: 'Connect Jira' })).toBeNull()
    expect(screen.queryByText(/refusing/)).toBeNull()
  })

  it('Disconnect asks first; Cancel puts focus back; Yes disconnects', async () => {
    let now: JiraStatus = READY
    const api = jira({
      [STATUS]: async () => now,
      'DELETE /integrations/jira': async () => {
        now = { ...READY, status: 'not_connected', site: null, sites: [], project: null, issueType: null, ready: false }
      },
    })
    wrap(api, <JiraCard tenantId="t" />)
    await userEvent.click(await screen.findByRole('button', { name: 'Disconnect Jira' }))
    const question = screen.getByText(/^Disconnect Jira\? Nobody can create Jira issues/)
    expect(document.activeElement).toBe(question)
    await userEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Disconnect Jira' }))
    expect(api.jiraCall.mock.calls.some(([method]) => method === 'DELETE')).toBe(false)
    await userEvent.click(screen.getByRole('button', { name: 'Disconnect Jira' }))
    await userEvent.click(screen.getByRole('button', { name: 'Yes, disconnect' }))
    await waitFor(() => expect(api.jiraCall).toHaveBeenCalledWith('DELETE', '/v1/tenants/t/integrations/jira'))
    // Its section is gone: focus goes to the card's heading, and Connect Jira is offered.
    expect(await screen.findByRole('button', { name: 'Connect Jira' })).toBeTruthy()
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('heading', { name: 'Jira' })))
  })
})

describe('The sign-in callback page', () => {
  beforeEach(() => sessionStorage.clear())

  it('finishes the sign-in only for the state this browser started', async () => {
    const api = jira({ 'POST /integrations/jira/oauth/callback': async () => READY })
    sessionStorage.setItem(JIRA_SIGN_IN_KEY, JSON.stringify({ tenantId: 't', state: 'mine' }))
    wrap(api, <JiraCallback code="c" state="mine" />)
    expect(await screen.findByText(/Jira is connected/)).toBeTruthy()
    expect(api.jiraCall).toHaveBeenCalledWith('POST', '/v1/tenants/t/integrations/jira/oauth/callback', { code: 'c', state: 'mine' })
    expect(sessionStorage.getItem(JIRA_SIGN_IN_KEY)).toBeNull()
  })

  it('refuses a state it did not start, without asking the API', async () => {
    const api = jira({ 'POST /integrations/jira/oauth/callback': async () => READY })
    sessionStorage.setItem(JIRA_SIGN_IN_KEY, JSON.stringify({ tenantId: 't', state: 'mine' }))
    wrap(api, <JiraCallback code="c" state="someone-elses" />)
    expect(await screen.findByText(/did not start here/)).toBeTruthy()
    expect(api.jiraCall).not.toHaveBeenCalled()
  })

  it("shows the API's refusal", async () => {
    const api = jira({
      'POST /integrations/jira/oauth/callback': async () => Promise.reject(new ApiError(400, 'This sign-in has expired or was already used.')),
    })
    sessionStorage.setItem(JIRA_SIGN_IN_KEY, JSON.stringify({ tenantId: 't', state: 'mine' }))
    wrap(api, <JiraCallback code="c" state="mine" />)
    expect(await screen.findByText(/expired or was already used/)).toBeTruthy()
  })
})
