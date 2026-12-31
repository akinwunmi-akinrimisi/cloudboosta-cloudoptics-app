import { beforeEach, describe, expect, it, vi } from 'vitest'

// main.tsx, the entry module: inside a frame it shows the notice (framed.ts) and the app never
// starts; in its own window the app starts and no notice is shown. The first import of main.tsx
// transforms its whole static import graph, which can take a while on a busy machine.
const IMPORT_TIMEOUT_MS = 20_000

const state = vi.hoisted(() => ({
  framed: false,
  render: vi.fn(),
  createRoot: vi.fn(),
  showFramedNotice: vi.fn(),
}))

vi.mock('react-dom/client', () => ({ createRoot: state.createRoot }))
vi.mock('./framed', () => ({
  FRAMED_NOTICE: '',
  isFramed: () => state.framed,
  showFramedNotice: state.showFramedNotice,
}))
vi.mock('./router', () => ({ createAppRouter: () => ({}) }))

describe('the entry module', () => {
  beforeEach(() => {
    vi.resetModules()
    state.render.mockReset()
    state.createRoot.mockReset().mockReturnValue({ render: state.render })
    state.showFramedNotice.mockReset()
    document.body.innerHTML = '<div id="root"></div>'
  })

  it('inside a frame shows the notice and does not start the app', async () => {
    state.framed = true
    await import('../main')
    expect(state.showFramedNotice).toHaveBeenCalledOnce()
    expect(state.showFramedNotice).toHaveBeenCalledWith(
      document.getElementById('root'),
      window.location.href,
    )
    expect(state.createRoot).not.toHaveBeenCalled()
  }, IMPORT_TIMEOUT_MS)

  it('in its own window starts the app and shows no notice', async () => {
    state.framed = false
    await import('../main')
    expect(state.createRoot).toHaveBeenCalledOnce()
    expect(state.createRoot).toHaveBeenCalledWith(document.getElementById('root'))
    expect(state.render).toHaveBeenCalledOnce()
    expect(state.showFramedNotice).not.toHaveBeenCalled()
  }, IMPORT_TIMEOUT_MS)
})
