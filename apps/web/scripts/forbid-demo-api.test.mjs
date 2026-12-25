// The demo API (src/api/demo*.ts, sample data for the /demo/ build) must not reach any chunk of the
// real app. A module that tree-shaking removed entirely renders 0 bytes and is fine.
import { DEMO_MODULE, forbidDemoApi } from './forbid-demo-api.mjs'

const chunk = (modules) => ({ type: 'chunk', fileName: 'assets/index-abc.js', modules })
const run = (plugin, bundle) => {
  const errors = []
  plugin.generateBundle.call({ error: (m) => errors.push(m) }, {}, bundle)
  return errors
}
const root = 'C:/repo/apps/web/src/api'

describe('forbidDemoApi', () => {
  it('matches every demo module and nothing else', () => {
    for (const f of ['demo.ts', 'demoMoney.ts', 'demoCostmap.ts', 'demoAzure.ts', 'demoDeployScreens.ts', 'demoStaff.ts']) {
      expect(DEMO_MODULE.test(`${root}/${f}`)).toBe(true)
    }
    expect(DEMO_MODULE.test(`C:\\repo\\apps\\web\\src\\api\\demoExports.ts`)).toBe(true)
    for (const f of ['index.ts', 'http.ts', 'deploy.ts', 'costmap.ts', 'types.ts']) {
      expect(DEMO_MODULE.test(`${root}/${f}`)).toBe(false)
    }
    expect(DEMO_MODULE.test('C:/repo/apps/web/src/pages/demoPage.ts')).toBe(false)
  })

  it('fails the build when demo code is rendered into a chunk', () => {
    const errors = run(forbidDemoApi(false), { 'a.js': chunk({ [`${root}/index.ts`]: 120, [`${root}/demoCosts.ts`]: 4000 }) })
    expect(errors).toHaveLength(1)
    expect(errors[0]).toMatch(/demoCosts\.ts/)
    expect(errors[0]).toMatch(/index-abc\.js/)
  })

  it('allows modules that tree-shaking removed, and assets', () => {
    const bundle = { 'a.js': chunk({ [`${root}/demo.ts`]: 0, [`${root}/index.ts`]: 120 }), 'b.css': { type: 'asset' } }
    expect(run(forbidDemoApi(false), bundle)).toEqual([])
  })

  it('does nothing in the demo build', () => {
    expect(run(forbidDemoApi(true), { 'a.js': chunk({ [`${root}/demo.ts`]: 90000 }) })).toEqual([])
  })

  it('marks demo modules as free of side effects in the app build only', () => {
    const t = (plugin, id) => plugin.transform('const a = [1].map(String)', id)
    expect(t(forbidDemoApi(false), `${root}/demoStaff.ts`)).toMatchObject({ moduleSideEffects: false })
    expect(t(forbidDemoApi(false), `${root}/http.ts`)).toBeNull()
    expect(t(forbidDemoApi(true), `${root}/demoStaff.ts`)).toBeNull()
  })
})
