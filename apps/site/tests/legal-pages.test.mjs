// Stage 3a (PRD v2 §8, ADR-025): the privacy notice, terms, data processing agreement and
// sub-processor list are built only when SITE_LEGAL_PAGES=on, and carry a "Draft — not yet in
// force" banner until SITE_LEGAL_APPROVED=on. The unit tests check the switches, the integration
// and that every fact the pages quote still matches the code; the last block builds the whole
// site three ways (off, draft, approved) and checks what each one publishes.
import assert from 'node:assert/strict'
import { execFileSync, spawn } from 'node:child_process'
import { cpSync, existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, sep } from 'node:path'
import { after, before, describe, test } from 'node:test'
import { pathToFileURL } from 'node:url'
import { JSDOM } from 'jsdom'
import legalPages from '../scripts/legal-pages.mjs'
import { htmlFiles } from '../scripts/strip-html-comments.mjs'
import { LEGAL_PAGES, legalSwitches, unresolved } from '../src/legal/switch.mjs'

const SITE = join(import.meta.dirname, '..')
const REPO = join(SITE, '..', '..')
// Windows checkouts may have CRLF line ends; every pattern below is written for LF.
const read = (rel) => readFileSync(join(REPO, rel), 'utf8').replace(/\r\n/g, '\n')
const legal = JSON.parse(read('apps/site/src/data/legal.json'))
const BANNER = 'Draft — not yet in force'
const PATHS = ['/privacy', '/terms', '/dpa', '/subprocessors']

test('the switches are off unless set to "on", and approval alone publishes nothing', () => {
  assert.deepEqual(legalSwitches({}), { pages: false, approved: false, draft: false })
  for (const v of ['', 'off', 'true', '1', 'yes', 'onn', 'o n', 'enabled']) {
    assert.equal(legalSwitches({ SITE_LEGAL_PAGES: v }).pages, false, JSON.stringify(v))
  }
  for (const v of ['on', 'ON', ' on ']) assert.equal(legalSwitches({ SITE_LEGAL_PAGES: v }).pages, true, JSON.stringify(v))
  assert.deepEqual(legalSwitches({ SITE_LEGAL_PAGES: 'on' }), { pages: true, approved: false, draft: true })
  assert.deepEqual(legalSwitches({ SITE_LEGAL_PAGES: 'on', SITE_LEGAL_APPROVED: 'yes' }), { pages: true, approved: false, draft: true })
  assert.deepEqual(legalSwitches({ SITE_LEGAL_PAGES: 'on', SITE_LEGAL_APPROVED: 'on' }), { pages: true, approved: true, draft: false })
  assert.deepEqual(legalSwitches({ SITE_LEGAL_APPROVED: 'on' }), { pages: false, approved: false, draft: false })
})

test('unresolved names every decision that has no value yet', () => {
  assert.deepEqual(unresolved({ A: { value: null }, B: { value: 'x' }, C: { value: '' }, D: { value: '  ' } }), ['A', 'C', 'D'])
  assert.deepEqual(unresolved({ A: { value: 'x' } }), [])
  // In this draft every decision is still the PM's to make.
  const ids = Object.keys(legal.decisions)
  assert.ok(ids.length >= 20, `only ${ids.length} decisions`)
  assert.deepEqual(unresolved(legal.decisions), ids)
})

function runHook(env, decisions = legal.decisions) {
  const dir = mkdtempSync(join(tmpdir(), 'legal-hook-'))
  mkdirSync(join(dir, 'src', 'data'), { recursive: true })
  writeFileSync(join(dir, 'src', 'data', 'legal.json'), JSON.stringify({ ...legal, decisions }))
  const routes = []
  const logger = { info: () => {}, warn: () => {} }
  try {
    legalPages(env).hooks['astro:config:setup']({ config: { root: pathToFileURL(dir + sep) }, injectRoute: (r) => routes.push(r), logger })
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
  return routes
}
const filled = () => Object.fromEntries(Object.entries(legal.decisions).map(([id, d]) => [id, { ...d, value: `Test value ${id}` }]))

test('the integration adds no route when the switch is off', () => {
  assert.deepEqual(runHook({}), [])
  assert.deepEqual(runHook({ SITE_LEGAL_PAGES: 'true' }), [])
  assert.deepEqual(runHook({ SITE_LEGAL_APPROVED: 'on' }), [])
})

test('the integration adds the four pages, prerendered, when the switch is on', () => {
  const routes = runHook({ SITE_LEGAL_PAGES: 'on' })
  assert.deepEqual(routes.map((r) => r.pattern), PATHS)
  for (const r of routes) {
    assert.equal(r.prerender, true)
    assert.ok(r.entrypoint instanceof URL)
    assert.match(r.entrypoint.pathname, new RegExp(`/src/legal/${r.pattern.slice(1)}\\.astro$`))
  }
  assert.deepEqual(LEGAL_PAGES.map((p) => p.path), PATHS)
})

test('an approved build refuses to run while any decision is blank', () => {
  const env = { SITE_LEGAL_PAGES: 'on', SITE_LEGAL_APPROVED: 'on' }
  const some = { ...filled(), D1: { ...legal.decisions.D1, value: null }, R4: { ...legal.decisions.R4, value: ' ' } }
  assert.throws(() => runHook(env, some), (e) => /D1, R4/.test(e.message) && /decisions-for-pm\.md/.test(e.message))
  assert.throws(() => runHook(env), /blank/)
  // One blank is enough to stop it.
  assert.throws(() => runHook(env, { ...filled(), D21: { ...legal.decisions.D21, value: null } }), /1 decision\(s\) are blank: D21\./)
  assert.deepEqual(runHook(env, filled()).map((r) => r.pattern), PATHS)
})

test('every fact the pages quote matches the file it comes from', () => {
  const facts = Object.entries(legal.facts)
  assert.ok(facts.length >= 20, `only ${facts.length} facts`)
  for (const [id, f] of facts) {
    assert.ok(existsSync(join(REPO, f.file)), `${id}: ${f.file} does not exist`)
    const m = read(f.file).match(new RegExp(f.pattern, 'm'))
    assert.ok(m, `${id}: /${f.pattern}/ not found in ${f.file}`)
    assert.equal(m[1], String(f.value), `${id}: ${f.file} says ${m[1]}, legal.json says ${f.value}`)
  }
})

function pyFiles(dir) {
  return readdirSync(dir).flatMap((name) => {
    const p = join(dir, name)
    if (statSync(p).isDirectory()) return pyFiles(p)
    return name.endsWith('.py') ? [p] : []
  })
}

test('every outside service the code calls or ships an SDK for is classified', () => {
  const subprocessors = new Set(legal.subprocessors.map((s) => s.name))
  const others = new Set(legal.notSubprocessors.map((s) => s.name))
  const known = (v) => subprocessors.has(v) || others.has(v) || v === 'link' || v === 'placeholder'
  // URL constants in the API (NAME = "https://host..." or name: str = "https://host...").
  const hosts = new Set()
  for (const file of pyFiles(join(REPO, 'apps', 'api', 'src'))) {
    for (const line of readFileSync(file, 'utf8').split('\n')) {
      const m = line.match(/^\s*[A-Za-z_]\w*\s*(?::\s*[\w |[\]]+)?=\s*f?"https:\/\/([a-z0-9.-]+)/i)
      if (m) hosts.add(m[1])
    }
  }
  assert.ok(hosts.has('api.postmarkapp.com') && hosts.has('api.workos.com'), 'the host scan found nothing')
  for (const h of hosts) assert.ok(h in legal.hosts, `${h} is called by the API but not classified in legal.json "hosts"`)
  for (const [h, v] of Object.entries(legal.hosts)) assert.ok(known(v), `${h}: "${v}" is not a listed sub-processor or outside service`)
  // Runtime dependencies: a new vendor SDK must be reviewed before it ships.
  const py = read('apps/api/pyproject.toml').match(/^dependencies = \[\n([\s\S]*?)\n\]/m)[1]
  const deps = [...py.matchAll(/^\s*"([A-Za-z0-9_.-]+)/gm)].map((m) => m[1])
  for (const app of ['web', 'site']) deps.push(...Object.keys(JSON.parse(read(`apps/${app}/package.json`)).dependencies ?? {}))
  assert.ok(deps.includes('anthropic') && deps.includes('@workos-inc/authkit-react'), 'the dependency scan found nothing')
  for (const d of deps) assert.ok(d in legal.dependencies, `${d} is a runtime dependency but not classified in legal.json "dependencies"`)
  for (const [d, v] of Object.entries(legal.dependencies)) assert.ok(v === 'library' || known(v), `${d}: "${v}" is not a listed service`)
  // Each sub-processor is evidenced in the code or infrastructure, so the list cannot drift.
  for (const s of legal.subprocessors) {
    assert.ok(s.evidence.length > 0, `${s.name} has no evidence`)
    for (const e of s.evidence) assert.ok(read(e.file).includes(e.contains), `${s.name}: "${e.contains}" not in ${e.file}`)
    for (const k of ['entity', 'purpose', 'data', 'location', 'transfer', 'terms']) assert.ok(s[k], `${s.name} has no ${k}`)
  }
})

test('ARC-AC9 Anthropic is a listed sub-processor, off unless a workspace admin turns it on, as in the code', () => {
  const a = legal.subprocessors.find((s) => s.name === 'Anthropic')
  assert.ok(a, 'Anthropic is not on the sub-processor list')
  assert.equal(a.onByDefault, false)
  assert.match(a.status, /off/i)
  assert.equal(legal.facts.narrativeEnabled.value, 'False')
  assert.equal(legal.facts.workspaceNarrativeDefault.value, 'false')
  assert.equal(legal.facts.realNamesDefault.value, 'false')
  // Every other sub-processor is in use from the start.
  for (const s of legal.subprocessors.filter((x) => x.name !== 'Anthropic')) assert.equal(s.onByDefault, true, s.name)
})

test('every blank and retention period has a row in the decisions list for the PM', () => {
  const doc = read('docs/legal/decisions-for-pm.md')
  for (const [id, d] of Object.entries(legal.decisions)) {
    assert.match(doc, new RegExp(`^\\| ${id} \\|`, 'm'), `${id} has no row in docs/legal/decisions-for-pm.md`)
    for (const k of ['label', 'recommended', 'source']) assert.ok(d[k], `${id} has no ${k}`)
  }
})

test('production builds leave the legal pages out until someone turns them on', () => {
  const docker = read('apps/site/Dockerfile')
  assert.match(docker, /^ARG SITE_LEGAL_PAGES=off$/m)
  assert.match(docker, /^ARG SITE_LEGAL_APPROVED=off$/m)
  assert.match(docker, /^ENV SITE_LEGAL_PAGES=\$SITE_LEGAL_PAGES SITE_LEGAL_APPROVED=\$SITE_LEGAL_APPROVED$/m)
  const spec = read('infra/digitalocean/app.yaml')
  for (const key of ['SITE_LEGAL_PAGES', 'SITE_LEGAL_APPROVED']) {
    assert.match(spec, new RegExp(`- key: ${key}\\n\\s+value: "off"\\n\\s+scope: BUILD_TIME`), key)
  }
  // The GitHub Pages workflow publishes the app's demo, never this site; the image build passes
  // no switch, so it builds with them off.
  assert.doesNotMatch(read('.github/workflows/pages.yml'), /@cloudoptics\/site|apps\/site|SITE_LEGAL/)
  assert.doesNotMatch(read('.github/workflows/static-images.yml'), /SITE_LEGAL/)
})

function run(cmd, args, opts) {
  return new Promise((resolve, reject) => {
    const child = spawn(cmd, args, { ...opts, stdio: ['ignore', 'pipe', 'pipe'] })
    let out = ''
    child.stdout.on('data', (d) => (out += d))
    child.stderr.on('data', (d) => (out += d))
    child.on('error', reject)
    child.on('close', (code) => resolve({ code, out }))
  })
}

function load(dist) {
  const pages = new Map()
  for (const file of htmlFiles(dist)) {
    const url = file.slice(dist.length).replaceAll('\\', '/').replace(/index\.html$/, '').replace(/\/$/, '') || '/'
    pages.set(url, new JSDOM(readFileSync(file, 'utf8')).window.document)
  }
  return { dist, pages, sitemap: readFileSync(join(dist, 'sitemap.xml'), 'utf8') }
}

describe('the site built three ways', { timeout: 900_000 }, () => {
  const out = join(SITE, '.test-builds')
  const builds = {}
  const variants = {
    off: {},
    draft: { SITE_LEGAL_PAGES: 'on' },
    approved: { SITE_LEGAL_PAGES: 'on', SITE_LEGAL_APPROVED: 'on' },
  }

  before(async () => {
    rmSync(out, { recursive: true, force: true })
    // The generated permission data and the templates, as `pnpm build` makes them first.
    for (const s of ['build-permissions.mjs', 'copy-templates.mjs']) execFileSync(process.execPath, [join(SITE, 'scripts', s)], { cwd: SITE, stdio: 'ignore' })
    const astro = join(SITE, 'node_modules', 'astro', 'bin', 'astro.mjs')
    await Promise.all(
      Object.entries(variants).map(async ([name, vars]) => {
        const dir = join(out, name)
        for (const f of ['astro.config.mjs', 'package.json', 'tsconfig.json']) cpSync(join(SITE, f), join(dir, f))
        for (const d of ['src', 'public', 'scripts']) cpSync(join(SITE, d), join(dir, d), { recursive: true })
        if (name === 'approved') {
          const file = join(dir, 'src', 'data', 'legal.json')
          writeFileSync(file, JSON.stringify({ ...JSON.parse(readFileSync(file, 'utf8')), decisions: filled() }, null, 2))
        }
        const env = { ...process.env, ...vars }
        for (const k of ['SITE_LEGAL_PAGES', 'SITE_LEGAL_APPROVED']) if (!(k in vars)) delete env[k]
        const { code, out: log } = await run(process.execPath, [astro, 'build'], { cwd: dir, env })
        assert.equal(code, 0, `${name} build failed:\n${log.slice(-4000)}`)
        builds[name] = load(join(dir, 'dist'))
      }),
    )
  })

  after(() => rmSync(out, { recursive: true, force: true }))

  const footerLinks = (doc) => [...doc.querySelectorAll('footer nav[aria-label="Legal"] a')].map((a) => a.getAttribute('href'))
  const inSitemap = (b, path) => b.sitemap.includes(`${path}</loc>`)

  test('off: no legal page, no footer link, nothing in the sitemap', () => {
    const b = builds.off
    assert.ok(b.pages.size >= 4)
    for (const p of PATHS) {
      assert.ok(!b.pages.has(p), `${p} was built`)
      assert.ok(!inSitemap(b, p), `${p} is in the sitemap`)
      assert.ok(!existsSync(join(b.dist, p.slice(1))), `${p} is in dist`)
    }
    for (const [url, doc] of b.pages) {
      assert.deepEqual(footerLinks(doc), [], `${url} links to legal pages`)
      for (const p of PATHS) assert.equal(doc.querySelector(`a[href^="${p}"]`), null, `${url} links to ${p}`)
      assert.ok(!doc.body.textContent.includes(BANNER), `${url} shows the draft banner`)
    }
  })

  test('draft: four pages with the banner, noindex, out of the sitemap, linked from every footer', () => {
    const b = builds.draft
    for (const p of PATHS) {
      const doc = b.pages.get(p)
      assert.ok(doc, `${p} was not built`)
      assert.match(doc.querySelector('.draft-banner')?.textContent ?? '', new RegExp(BANNER))
      assert.equal(doc.querySelector('meta[name="robots"]')?.getAttribute('content'), 'noindex', p)
      assert.ok(!inSitemap(b, p), `${p} is in the sitemap while a draft`)
      assert.ok(doc.querySelectorAll('mark.blank').length > 0, `${p} shows no open decision`)
    }
    for (const [url, doc] of b.pages) assert.deepEqual(footerLinks(doc), PATHS, url)
    const security = b.pages.get('/security')
    assert.ok(security.querySelector('a[href="/privacy#retention"]') && security.querySelector('a[href="/subprocessors"]'))
  })

  test('ARC-AC9 the built privacy notice and sub-processor list name Anthropic and say it is off by default', () => {
    for (const name of ['draft', 'approved']) {
      for (const p of ['/privacy', '/subprocessors']) {
        const text = builds[name].pages.get(p).body.textContent
        assert.match(text, /Anthropic/, `${name} ${p}`)
        assert.match(text, /off unless a workspace admin turns it on/i, `${name} ${p}`)
      }
    }
  })

  test('the terms say recommendations are advice and implementation needs its own agreement (PRD §10)', () => {
    const text = builds.draft.pages.get('/terms').body.textContent.replace(/\s+/g, ' ')
    assert.match(text, /recommendations, maps and reports are advice/i)
    assert.match(text, /covered by a separate written agreement/)
    assert.match(text, /Cloudoptics never changes anything in your cloud accounts/)
  })

  test('the sub-processor page lists every sub-processor and outside service from legal.json', () => {
    const doc = builds.draft.pages.get('/subprocessors')
    const rows = [...doc.querySelectorAll('#current tbody th')].map((th) => th.textContent.trim())
    assert.deepEqual(rows, legal.subprocessors.map((s) => s.name))
    const text = doc.body.textContent
    for (const s of legal.notSubprocessors) assert.ok(text.includes(s.name), s.name)
  })

  test('approved: no banner, no blanks, indexable and in the sitemap', () => {
    const b = builds.approved
    for (const p of PATHS) {
      const doc = b.pages.get(p)
      assert.ok(doc, `${p} was not built`)
      assert.equal(doc.querySelector('.draft-banner'), null, p)
      assert.ok(!doc.body.textContent.includes(BANNER), p)
      assert.equal(doc.querySelector('meta[name="robots"]'), null, p)
      assert.equal(doc.querySelectorAll('mark.blank').length, 0, p)
      assert.ok(inSitemap(b, p), `${p} is not in the sitemap`)
    }
    assert.match(b.pages.get('/privacy').body.textContent, /Test value D1/)
    for (const [url, doc] of b.pages) assert.deepEqual(footerLinks(doc), PATHS, url)
  })

  test('draft and approved: the site checks and accessibility checks pass', async () => {
    const runs = ['draft', 'approved'].flatMap((name) =>
      ['check-dist.mjs', 'check-a11y.mjs'].map(async (script) => {
        const env = { ...process.env, SITE_DIST: builds[name].dist }
        const { code, out: log } = await run(process.execPath, [join(SITE, 'scripts', script)], { cwd: SITE, env })
        return { name, script, code, log }
      }),
    )
    for (const r of await Promise.all(runs)) assert.equal(r.code, 0, `${r.script} on the ${r.name} build:\n${r.log.slice(-4000)}`)
  })
})
