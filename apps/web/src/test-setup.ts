// jsdom does not implement scrolling; the router calls it on navigation.
window.scrollTo = () => {}

// The first test of a file renders a whole page cold; a loaded machine needs more than the 1 s
// default for it to settle (the flake seen in CI logs and locally).
import { configure } from '@testing-library/react'
configure({ asyncUtilTimeout: 3000 })

// Each test is a new visit: its first page leaves focus where it is (app/routeFocus.ts).
import { afterEach } from 'vitest'
import { resetRouteFocus } from './app/routeFocus'
afterEach(() => resetRouteFocus())
