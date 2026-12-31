// SITE-08 acceptance: the plain-language permission entries and the template must agree both ways.
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { REPO_ROOT, buildAppExport, buildExport, compare, loadData, loadPublished, loadTemplate, publishedData, templateFacts, templateRoles } from '../scripts/permissions-lib.mjs'

const data = loadData()
const fresh = () => loadTemplate(data.template)
const member = () => ({ 'infra/cloudformation/resource-role.yaml': loadTemplate('infra/cloudformation/resource-role.yaml') })
const statement = (template, roleId, sid) =>
  template.Resources[roleId].Properties.Policies[0].PolicyDocument.Statement.find((s) => s.Sid === sid)

test('the template and permissions.yaml agree today', () => {
  assert.deepEqual(compare(templateRoles(fresh()), data, member()), [])
})

test('an action added to the template without an entry fails', () => {
  const t = fresh()
  statement(t, 'ResourceRole', 'Metrics').Action.push('cloudwatch:GetMetricStatistics')
  const problems = compare(templateRoles(t), data, member())
  assert.ok(problems.some((p) => p.includes('cloudwatch:GetMetricStatistics') && p.includes('no plain-language entry')), problems.join('\n'))
})

test('an action removed from the template while still listed fails', () => {
  const t = fresh()
  const st = statement(t, 'BillingRole', 'CostExplorerAndCommitments')
  st.Action = st.Action.filter((a) => a !== 'budgets:ViewBudget')
  const problems = compare(templateRoles(t), data, member())
  assert.ok(problems.some((p) => p.includes('budgets:ViewBudget') && p.includes('no longer grants')), problems.join('\n'))
})

test('a write action in a read-only role fails even with an entry', () => {
  const t = fresh()
  statement(t, 'BillingRole', 'ReadExportBucketOnly').Action.push('s3:PutObject')
  const withEntry = structuredClone(data)
  withEntry.roles[0].groups.push({ actions: ['s3:PutObject'], plain: 'x', usedFor: 'y' })
  const problems = compare(templateRoles(t), withEntry, member())
  assert.ok(problems.some((p) => p.includes('readOnly') && p.includes('s3:PutObject')), problems.join('\n'))
})

test('a new role in the template fails until it is described', () => {
  const t = fresh()
  t.Resources.ExtraRole = structuredClone(t.Resources.ResourceRole)
  const problems = compare(templateRoles(t), data, member())
  assert.ok(problems.some((p) => p.includes('ExtraRole')), problems.join('\n'))
})

test('the member-account role must match the main resource role', () => {
  const m = member()
  const doc = m['infra/cloudformation/resource-role.yaml']
  doc.Resources.ResourceRole.Properties.Policies[0].PolicyDocument.Statement[0].Action.push('ec2:DescribeLaunchTemplateVersions')
  const problems = compare(templateRoles(fresh()), data, m)
  assert.ok(problems.some((p) => p.includes('resource-role.yaml') && p.includes('ec2:DescribeLaunchTemplateVersions')), problems.join('\n'))
})

test('a read role without the ExternalId condition fails', () => {
  const t = fresh()
  delete t.Resources.BillingRole.Properties.AssumeRolePolicyDocument.Statement[0].Condition
  const problems = compare(templateRoles(t), data, member())
  assert.ok(problems.some((p) => p.includes('ExternalId')), problems.join('\n'))
})

test('facts quoted on the pages come from the template', () => {
  const facts = templateFacts(fresh())
  assert.equal(facts.region, 'us-east-1')
  assert.equal(facts.bucketName, 'cloudoptics-cur-<your account id>')
  assert.equal(facts.exportName, 'cloudoptics-cur2')
  assert.equal(facts.stackSetName, 'cloudoptics-resource-access')
  assert.equal(facts.exportExpiryDays, 400)
  assert.equal(facts.bucketKeptOnDelete, true)
  const out = buildExport(fresh(), data)
  const read = out.roles.filter((r) => r.readOnly && !r.optional)
  assert.deepEqual(read.map((r) => r.roleName), ['CloudopticsBillingReader', 'CloudopticsResourceReader'])
  // The application map role is read only too, but optional: off unless the customer turns it on.
  const optional = out.roles.filter((r) => r.optional)
  assert.deepEqual(optional.map((r) => [r.logicalId, r.roleName, r.readOnly]), [['MapRole', 'CloudopticsMapReader', true]])
  read.push(...optional)
  for (const r of read) assert.equal(r.maxSessionSeconds, 3600)
})

function checkPublished(template, extra) {
  // The version comes from the published copy itself, so O1 step 2 (copying a newer template
  // into infra/cloudformation/published) keeps CI green (review N2 of #164).
  const version = templateFacts(template).templateVersion
  assert.deepEqual(compare(templateRoles(template), publishedData(data, version), extra), [])
  const shown = buildExport(template, publishedData(data, version))
  assert.equal(shown.facts.templateVersion, version)
  const groups = data.roles.flatMap((r) => r.groups.filter((g) => g.since))
  for (const g of groups) {
    const visible = shown.roles.some((r) => r.groups.some((s) => s.actions.includes(g.actions[0])))
    const due = !versionBelow(version, g.since)
    assert.equal(visible, due, `${g.actions[0]} (since ${g.since}) on the ${version} pages`)
  }
}

function versionBelow(a, b) {
  const [x, y] = [a, b].map((v) => v.split('.').map(Number))
  for (let i = 0; i < 3; i++) if (x[i] !== y[i]) return x[i] < y[i]
  return false
}

test('the published template and the entries for its version agree', () => {
  // Review I3 of #164: the site and the app describe the template customers can get today
  // (infra/cloudformation/published), not one merged but not yet published (owner action O1).
  const published = loadPublished(data)
  checkPublished(published.template, published.extra)
  const later = data.roles.flatMap((r) => r.groups.filter((g) => g.since).flatMap((g) => g.actions))
  assert.ok(later.includes('lambda:GetFunctionScalingConfig'), 'the 2.3.0 scaling reads carry since: 2.3.0')
})

test('O1 step 2 (the newer template copied into published/) still passes', () => {
  checkPublished(fresh(), member())
})

test("the app's copy (apps/web/src/data/permissions.json) is up to date with the published template", () => {
  const committed = JSON.parse(readFileSync(join(REPO_ROOT, 'apps/web/src/data/permissions.json'), 'utf8'))
  const published = loadPublished(data)
  const version = templateFacts(published.template).templateVersion
  assert.deepEqual(committed, buildAppExport(published.template, publishedData(data, version)), 'Run: pnpm --filter @cloudoptics/site permissions, and commit apps/web/src/data/permissions.json')
  const inTemplate = new Set(Object.values(templateRoles(published.template)).flatMap((r) => r.statements.flatMap((s) => s.actions)))
  const inApp = new Set(committed.roles.flatMap((r) => r.groups.flatMap((g) => g.actions)))
  assert.deepEqual([...inApp].sort(), [...inTemplate].sort())
})

// The ExternalId is made per connection (apps/api connectors/routes.py, aws.new_external_id(),
// stored on cloud_connection.external_id_enc), so a workspace with two connections has two. The
// pages, the FAQ, the legal pages and the templates' parameter text say so, never "per workspace".
// The published template copy keeps its words until the owner publishes the next version (O1).
test('the ExternalId is described per connection, never per workspace', () => {
  const assumed = data.roles.filter((r) => r.usedBy.includes('ExternalId'))
  assert.deepEqual(assumed.map((r) => r.logicalId), ['BillingRole', 'ResourceRole', 'MapRole'])
  for (const role of assumed) assert.match(role.usedBy, /ExternalId unique to this connection/, role.logicalId)
  const files = [
    'apps/site/src/data/faq.ts',
    'apps/site/src/data/permissions.yaml',
    'apps/site/src/pages/security.astro',
    'apps/site/src/legal/dpa.astro',
    'apps/site/src/legal/terms.astro',
    'infra/cloudformation/cloudoptics-access.yaml',
    'infra/cloudformation/billing-role.yaml',
  ]
  // Any wording that ties the ExternalId to a workspace or tenant: "ExternalId ... per workspace",
  // "unique to your workspace", "your tenant's ExternalId", "tenant-specific ExternalId".
  const perWorkspace = /externalid[^.]{0,40}\b(?:workspace|tenant)\b|\b(?:workspace|tenant)(?:'s|-specific)?\s+(?:unique\s+)?externalid/i
  const perConnection = /ExternalId unique to (?:this|each|that) connection|Unique to this Cloudoptics connection/
  for (const file of files) {
    const text = readFileSync(join(REPO_ROOT, file), 'utf8').replace(/\s+/g, ' ')
    assert.doesNotMatch(text, perWorkspace, file)
    assert.match(text, perConnection, file)
  }
})
