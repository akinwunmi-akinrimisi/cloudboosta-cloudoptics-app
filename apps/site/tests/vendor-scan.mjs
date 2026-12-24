// Scanners behind the sub-processor completeness test (tests/legal-pages.test.mjs, ADR-025).
// They find every outside service the code could send data to, so a new vendor cannot ship
// without a line in src/data/legal.json: every host written after http:// or https:// (any
// quoting, f-strings and template literals included), every AWS service the API asks boto3
// for, and every runtime dependency. Each function takes the repository root, so a test can
// point it at a planted copy and see that it catches a new vendor.
import { readdirSync, readFileSync, statSync } from 'node:fs'
import { join, relative } from 'node:path'

const SKIP_DIRS = new Set(['node_modules', '__pycache__', '__fixtures__', 'test', 'tests', 'dist', '.astro'])
const isTest = (name) => /\.(test|spec)\.[cm]?[jt]sx?$/.test(name) || /^test_.*\.py$/.test(name)

/** The files under `dir` whose name passes `keep`, leaving out tests, fixtures and builds. */
export function files(dir, keep) {
  return readdirSync(dir).flatMap((name) => {
    const p = join(dir, name)
    if (statSync(p).isDirectory()) return SKIP_DIRS.has(name) ? [] : files(p, keep)
    return keep(name) && !isTest(name) ? [p] : []
  })
}

const read = (p) => readFileSync(p, 'utf8').replace(/\r\n/g, '\n')
const rel = (root, p) => relative(root, p).replaceAll('\\', '/')

// A host: plain characters, an escaped dot (in a regex), a character class (a regex), or a
// placeholder: {name} in an f-string, ${name} in a template literal, <name> in a message.
const HOST = /https?:\/\/((?:[A-Za-z0-9._~-]|\\\.|\[[^\]\s]*\][+*?]?|\$?\{[^}\s]*\}|<[^>\s]*>)+)/g

/** A host as written in code, with each placeholder or regex part turned into `*`. */
export function normaliseHost(raw) {
  return raw
    .replace(/\\\./g, '.')
    .replace(/\[[^\]]*\][+*?]?|\$?\{[^}]*\}|<[^>]*>/g, '*')
    .replace(/\.+$/, '')
    .toLowerCase()
}

/** Every host in `paths`, mapped to the files (relative to `root`) it appears in. */
export function hostsIn(root, paths) {
  const found = new Map()
  for (const p of paths) {
    for (const m of read(p).matchAll(HOST)) {
      const host = normaliseHost(m[1])
      if (!found.has(host)) found.set(host, new Set())
      found.get(host).add(rel(root, p))
    }
  }
  return found
}

/** The classification of `host` in `table`: an exact key, or a `*.suffix` key. */
export function classify(host, table) {
  if (host in table) return table[host]
  for (const [key, value] of Object.entries(table)) {
    const suffix = key.slice(1)
    if (key.startsWith('*.') && !suffix.includes('*') && host.endsWith(suffix) && host.length > suffix.length) return value
  }
  return undefined
}

/**
 * Hosts nobody has classified. A host that is only a placeholder (`*`) must come from a file
 * in `dynamicHosts`, which names the service it reaches.
 * @returns {string[]} one message per problem
 */
export function unclassifiedHosts(found, hosts, dynamicHosts) {
  const problems = []
  for (const [host, where] of found) {
    if (host === '*') {
      for (const f of where) if (!(f in dynamicHosts)) problems.push(`${f} builds a URL from a variable host; classify the file in legal.json "dynamicHosts"`)
    } else if (classify(host, hosts) === undefined) {
      problems.push(`${host} (in ${[...where].join(', ')}) is not classified in legal.json "hosts"`)
    }
  }
  return problems
}

const CALL = /(?<!def\s)\b(?:client|resource|broker_client)\(\s*([^,)\s]+)/g

/** The string values in a module-level constant (a tuple or a dict: its values). */
function constantStrings(text, name) {
  const block = text.match(new RegExp(`^${name}(?::[^=\\n]+)? = ([({][\\s\\S]*?^[)}])`, 'm'))?.[1]
  if (!block) return []
  const pattern = block.startsWith('{') ? /:\s*["']([\w-]+)["']/g : /["']([\w-]+)["']/g
  return [...block.matchAll(pattern)].map((m) => m[1])
}

/**
 * The AWS services the Python files under `paths` ask for: `client("ec2")`, `resource("s3")`,
 * `broker_client("kms")`, a module constant holding the name, or (in a file listed in
 * `wrappers`) any service in the constants that file names.
 * @returns {{ services: Map<string, Set<string>>, unresolved: string[] }}
 */
export function awsServicesIn(root, paths, wrappers) {
  const services = new Map()
  const unresolved = []
  const add = (svc, f) => {
    if (!services.has(svc)) services.set(svc, new Set())
    services.get(svc).add(f)
  }
  for (const p of paths) {
    const f = rel(root, p)
    const text = read(p)
    const wrapper = wrappers[f]
    if (wrapper) for (const c of wrapper.constants) for (const svc of constantStrings(text, c)) add(svc, f)
    for (const m of text.matchAll(CALL)) {
      const arg = m[1].replace(/^service_name=/, '')
      const quoted = arg.match(/^["']([\w-]+)["']$/)
      const constant = /^[A-Z][A-Z0-9_]*$/.test(arg) && text.match(new RegExp(`^${arg} = ["']([\\w-]+)["']$`, 'm'))
      if (quoted) add(quoted[1], f)
      else if (constant) add(constant[1], f)
      else if (!wrapper) unresolved.push(`${f}: ${m[0]}`)
    }
  }
  return { services, unresolved }
}

/** Runtime dependencies: the API's [project] dependencies and the web and site packages. */
export function runtimeDependencies(root) {
  const py = read(join(root, 'apps', 'api', 'pyproject.toml')).match(/^dependencies = \[\n([\s\S]*?)\n\]/m)?.[1] ?? ''
  const deps = [...py.matchAll(/^\s*"([A-Za-z0-9_.-]+)/gm)].map((m) => m[1])
  for (const app of ['web', 'site']) {
    const pkg = join(root, 'apps', app, 'package.json')
    deps.push(...Object.keys(JSON.parse(read(pkg)).dependencies ?? {}))
  }
  return deps
}

/** Everything the scanners find in a repository at `root`. */
export function scan(root, legal) {
  const py = files(join(root, 'apps', 'api', 'src'), (n) => n.endsWith('.py'))
  const web = files(join(root, 'apps', 'web', 'src'), (n) => /\.(ts|tsx|js|mjs|json)$/.test(n))
  const found = hostsIn(root, [...py, ...web, join(root, 'infra', 'digitalocean', 'app.yaml')])
  const aws = awsServicesIn(root, py, legal.awsClientWrappers)
  const problems = [...unclassifiedHosts(found, legal.hosts, legal.dynamicHosts), ...aws.unresolved.map((u) => `${u}: name the AWS service`)]
  for (const [svc, where] of aws.services) {
    if (!(svc in legal.awsServices)) problems.push(`AWS service "${svc}" (in ${[...where].join(', ')}) is not classified in legal.json "awsServices"`)
  }
  for (const d of runtimeDependencies(root)) {
    if (!(d in legal.dependencies)) problems.push(`${d} is a runtime dependency but not classified in legal.json "dependencies"`)
  }
  return { hosts: found, services: aws.services, problems }
}
