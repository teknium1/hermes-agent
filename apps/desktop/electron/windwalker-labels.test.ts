import { expect, test, vi } from 'vitest'

vi.mock('electron', () => ({ BrowserWindow: class {}, screen: {} }))

import { labelPoint, labelSpace } from './windwalker-labels'

const primary = { x: 0, y: 0, width: 1440, height: 900 }
const left = { x: -1920, y: 0, width: 1920, height: 1080 }

test('native lanes map labels over the primary display only, X11 over every monitor', () => {
  for (const platform of ['darwin', 'win32']) {
    const space = labelSpace(platform, [left, primary], primary)
    expect(space).toEqual([primary])
    // Centre of the captured (primary) frame lands at the primary display's centre, not the seam.
    expect(labelPoint(500, 500, space)).toEqual({ x: 720, y: 450 })
    expect(labelPoint(1000, 1000, space)).toEqual({ x: 1439, y: 899 })
  }
  const x11 = labelSpace('linux', [left, primary], primary)
  expect(x11).toEqual([left, primary])
  expect(labelPoint(0, 0, x11)).toEqual({ x: -1920, y: 0 })
})
