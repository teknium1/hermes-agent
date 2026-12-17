// @vitest-environment jsdom
import { renderHook } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { hudInputShapeRects, useHudInputShape } from './click-through'

const box = (x: number, y: number, width: number, height: number) =>
  ({ x, y, left: x, top: y, width, height, right: x + width, bottom: y + height, toJSON() {} }) as DOMRect

function el(tag: string, attrs: Record<string, string>, style: string, rect: DOMRect) {
  const node = document.createElement(tag)

  for (const [k, v] of Object.entries(attrs)) {
    node.setAttribute(k, v)
  }

  node.setAttribute('style', style)
  vi.spyOn(node, 'getBoundingClientRect').mockReturnValue(rect)

  return node
}

/** Shell (pointer-events:none) with a bar, an east resize strip and a band holding a link. */
function hud(bandOpacity: string) {
  document.body.innerHTML = ''
  const shell = el('div', { 'data-hud-shell': '' }, 'pointer-events:none', box(0, 0, 620, 320))
  const bar = el('div', { 'data-slot': 'composer-root' }, 'pointer-events:auto', box(0, 0, 620, 47))
  const east = el('div', { 'data-hud-resize': 'e' }, 'pointer-events:auto', box(610, 47, 10, 253))
  const band = el('div', { 'data-slot': 'composer-bounds' }, `pointer-events:none;opacity:${bandOpacity}`, box(8, 46, 604, 274))
  const link = el('a', { href: 'https://example.test' }, 'pointer-events:auto', box(221, 101, 115, 18))
  band.append(link)
  shell.append(bar, east, band)
  document.body.append(shell)

  return shell
}

const keys = (rects: { x: number; y: number }[]) => rects.map(r => `${r.x},${r.y}`)

describe('hudInputShapeRects', () => {
  beforeEach(() => vi.restoreAllMocks())

  it('ghost band: only the bar is solid; invisible links and resize strips fall through', () => {
    const shell = hud('0')

    expect(keys(hudInputShapeRects(shell, null, false))).toEqual(['0,0'])
  })

  it('visible band: links and resize strips stay interactive', () => {
    const shell = hud('1')
    shell.setAttribute('data-hud-recent', '')

    expect(keys(hudInputShapeRects(shell, null, false)).sort()).toEqual(['0,0', '221,101', '610,47'])
  })

  it('a resize strip mid-grab is kept even when the band is idle', () => {
    const shell = hud('0')
    shell.querySelector('[data-hud-resize]')!.setAttribute('data-hud-grabbing', '')

    expect(hudInputShapeRects(shell, null, false)).toEqual([])
  })

  it('a hidden island is dropped', () => {
    const shell = hud('1')
    shell.setAttribute('data-hud-held', '')
    shell.querySelector('a')!.style.visibility = 'hidden'

    expect(keys(hudInputShapeRects(shell, null, false)).sort()).toEqual(['0,0', '610,47'])
  })
})

describe('useHudInputShape', () => {
  it('re-sends an unchanged shape after a window resize (X11 drops it on setBounds)', async () => {
    const shell = hud('0')
    const setInputShape = vi.fn()
    Object.assign(window, { hermesDesktop: { hud: { setInputShape, windowing: { solid: true } } } })
    Object.assign(globalThis, { ResizeObserver: class { observe() {} disconnect() {} } })
    const frame = () => new Promise(resolve => requestAnimationFrame(() => resolve(null)))

    const { unmount } = renderHook(() => useHudInputShape({ current: shell }))
    await frame()
    expect(setInputShape).toHaveBeenCalledTimes(1)

    window.dispatchEvent(new Event('resize'))
    await frame()
    await frame()
    expect(setInputShape).toHaveBeenCalledTimes(2)
    expect(setInputShape.mock.calls[1][0]).toEqual(setInputShape.mock.calls[0][0])

    // A grab pins the window solid: sent as the explicit window rect, not [].
    shell.querySelector('[data-hud-resize]')!.setAttribute('data-hud-grabbing', '')
    await frame()
    await frame()
    expect(setInputShape.mock.lastCall?.[0]).toEqual([{ x: 0, y: 0, width: window.innerWidth, height: window.innerHeight }])

    unmount()
    delete (window as { hermesDesktop?: unknown }).hermesDesktop
  })
})
