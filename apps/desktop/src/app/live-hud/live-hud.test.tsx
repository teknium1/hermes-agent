import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { $liveHud, $windwalkerSlot, readWindwalkerConsent, reduceLiveHudEvent, stopLiveHud } from '@/store/live-hud'

import { LiveHudPanel } from './live-hud-panel'

const start = vi.fn(async (_speak?: boolean) => {})
const stop = vi.fn()
const pause = vi.fn()

function installBridge() {
  ;(window as unknown as { hermesDesktop: unknown }).hermesDesktop = {
    liveHud: {
      onEvent: () => () => {},
      pause,
      start,
      stop
    }
  }
}

describe('Hermes Windwalker panel (HUD host)', () => {
  beforeEach(() => {
    window.localStorage.clear()
    start.mockClear()
    stop.mockClear()
    pause.mockClear()
    installBridge()
    $windwalkerSlot.set(window.document.createElement('span'))
  })

  afterEach(() => {
    cleanup()
    $windwalkerSlot.set(null)
    stopLiveHud()
    delete (window as unknown as { hermesDesktop?: unknown }).hermesDesktop
  })

  it('renders nothing without the native bridge', () => {
    delete (window as unknown as { hermesDesktop?: unknown }).hermesDesktop
    const { container } = render(<LiveHudPanel />)
    expect(container.innerHTML).toBe('')
  })

  it('first run shows consent; defaults to actions only', async () => {
    const { container } = render(<LiveHudPanel />)
    fireEvent.click($windwalkerSlot.get()!.querySelector('[data-windwalker-launch]')!)
    expect(screen.getByRole('dialog', { name: /Start Hermes Windwalker/ })).toBeTruthy()
    expect(container.textContent).toMatch(/Google/)
    expect(container.textContent).toMatch(/Nous credits/)
    expect(container.querySelector('[data-windwalker-speak]')!.getAttribute('data-state')).toBe('unchecked')
    expect(screen.queryByRole('combobox')).toBeNull()
    expect(container.textContent).toMatch(/entire desktop/i)
    expect(start).not.toHaveBeenCalled()

    await act(async () => {
      fireEvent.click(container.querySelector('[data-windwalker-accept]')!)
    })
    expect(start).toHaveBeenCalledWith(false)
    expect(readWindwalkerConsent()).toEqual({ speak: false })
  })

  it('Speak back opts in and is remembered; later launches still require explicit consent', async () => {
    const { container } = render(<LiveHudPanel />)
    fireEvent.click($windwalkerSlot.get()!.querySelector('[data-windwalker-launch]')!)
    fireEvent.click(container.querySelector('[data-windwalker-speak]')!)
    await act(async () => {
      fireEvent.click(container.querySelector('[data-windwalker-accept]')!)
    })
    expect(start).toHaveBeenLastCalledWith(true)

    act(() => stopLiveHud())
    start.mockClear()
    await act(async () => {
      fireEvent.click($windwalkerSlot.get()!.querySelector('[data-windwalker-launch]')!)
    })
    expect(screen.queryByRole('combobox')).toBeNull()
    expect(container.textContent).toMatch(/entire desktop/i)
    expect(start).not.toHaveBeenCalled()
    expect(screen.getByRole('dialog')).toBeTruthy()
  })

  it('live strip offers pause and exit back to the plain HUD', () => {
    $liveHud.set(reduceLiveHudEvent($liveHud.get(), { kind: 'ready', text: '' }))
    const { container } = render(<LiveHudPanel />)
    fireEvent.click(container.querySelector('[data-windwalker-pause]')!)
    expect(pause).toHaveBeenCalledWith(true)
    expect(container.textContent).toMatch(/Paused/)
    fireEvent.click(container.querySelector('[data-windwalker-stop]')!)
    expect(stop).toHaveBeenCalled()
    expect(container.querySelector('.live-hud-panel')).toBeNull()
    expect($windwalkerSlot.get()!.querySelector('[data-windwalker-launch]')).toBeTruthy()
  })
})
