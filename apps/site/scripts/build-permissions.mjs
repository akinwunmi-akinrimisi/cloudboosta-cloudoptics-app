// Checks the plain-language permission entries against the CloudFormation template, both ways,
// and writes src/generated/permissions.json (docs/14 §5.5, SITE-08). Runs before every build and
// typecheck, so CI fails when the template gains or loses an action without a matching entry.
import { cpSync, existsSync, mkdirSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { REPO_ROOT, buildAppExport, buildExport, compare, loadData, loadPublished, loadTemplate, publishedData, publishedPath, templateFacts, templateRoles } from './permissions-lib.mjs'

const data = loadData()
const template = loadTemplate(data.template)
const extra = Object.fromEntries(
  data.roles.filter((r) => r.sameAs).map((r) => [r.sameAs, loadTemplate(r.sameAs)]),
)
const problems = compare(templateRoles(template), data, extra)
if (problems.length) {
  console.error(`permissions.yaml and ${data.template} disagree:`)
  for (const p of problems) console.error(`  - ${p}`)
  console.error('Add, change or remove the entry in apps/site/src/data/permissions.yaml (reviewed by the Tech Lead).')
  process.exit(1)
}
// The pages describe the published copy (owner action O1 publishes a newer one), checked the same
// way against the entries as of its version.
const published = loadPublished(data)
const shownData = publishedData(data, templateFacts(published.template).templateVersion)
const publishedProblems = compare(templateRoles(published.template), shownData, published.extra)
if (publishedProblems.length) {
  console.error(`permissions.yaml (as of the published template) and ${publishedPath(data, data.template)} disagree:`)
  for (const p of publishedProblems) console.error(`  - ${p}`)
  console.error('Give the entries a newer template adds "since: <version>" (infra/cloudformation/published/README.md).')
  process.exit(1)
}
const out = buildExport(published.template, shownData)
for (const [key, value] of Object.entries(out.facts)) {
  if (value === null || value === false) {
    console.error(`Could not read "${key}" from ${data.template}; update templateFacts() in permissions-lib.mjs.`)
    process.exit(1)
  }
}
const dir = join(import.meta.dirname, '..', 'src', 'generated')
mkdirSync(dir, { recursive: true })
writeFileSync(join(dir, 'permissions.json'), JSON.stringify(out, null, 2) + '\n')
// The app's onboarding panel bundles a compact copy (SITE-16); committed, checked by the tests.
// Skipped where apps/web is absent: the site's Docker image copies only apps/site.
const appDir = join(REPO_ROOT, 'apps', 'web', 'src', 'data')
const appCopy = JSON.stringify(buildAppExport(published.template, shownData), null, 2) + '\n'
if (existsSync(appDir)) writeFileSync(join(appDir, 'permissions.json'), appCopy)
const counts = out.roles.map((r) => `${r.roleName ?? r.logicalId} ${r.actionCount}`).join(', ')
console.log(`Permissions: template v${templateFacts(template).templateVersion} matches permissions.yaml; the pages show published v${out.facts.templateVersion} (${counts} actions).`)

// The security page links to the exact template file (docs/14 §5.6). The site serves it at
// /cfn/cloudoptics-access.yaml, the path the app's downloads use (SITE-13 moves /cfn here).
const cfn = join(import.meta.dirname, '..', 'public', 'cfn')
mkdirSync(cfn, { recursive: true })
cpSync(join(REPO_ROOT, publishedPath(data, data.template)), join(cfn, 'cloudoptics-access.yaml'))
