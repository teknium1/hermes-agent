import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { $hudActive } from '@/store/hud'
import {
  $liveHud,
  $windwalkerSlot,
  HUD_OPEN_TIMEOUT_MS,
  type LiveHudEvent,
  reduceLiveHudEvent,
  resetLiveHudForTests,
  startLiveHud,
  stopLiveHud
} from '@/store/live-hud'

import { formatClock, formatLimit } from './live-hud-format'
import { LiveHudPanel } from './live-hud-panel'

let started: { reject: (e: Error) => void; resolve: () => void } | null = null
const start = vi.fn(
  () =>
    new Promise<void>((resolve, reject) => {
      started = { reject, resolve }
    })
)
const stop = vi.fn()
const pause = vi.fn()
let listeners: ((event: LiveHudEvent) => void)[] = []
let replay: LiveHudEvent | null = null

const emit = (event: LiveHudEvent) => act(() => listeners.forEach(fn => fn(event)))
const snapshot = (s: Record<string, unknown>): LiveHudEvent => ({
  kind: 'snapshot',
  text: JSON.stringify(s)
})

function installBridge() {
  ;(window as unknown as { hermesDesktop: unknown }).hermesDesktop = {
    liveHud: {
      onEvent: (fn: (event: LiveHudEvent) => void) => {
        listeners.push(fn)

        if (replay) {
          fn(replay)
        }

        return () => {
          listeners = listeners.filter(l => l !== fn)
        }
      },
      pause,
      start,
      stop
    }
  }
}

const launchButton = () => $windwalkerSlot.get()!.querySelector<HTMLElement>('[data-windwalker-launch]')

describe('Hermes Windwalker (HUD host)', () => {
  beforeEach(() => {
    window.localStorage.clear()
    start.mockClear()
    stop.mockClear()
    pause.mockClear()
    listeners = []
    replay = null
    started = null
    resetLiveHudForTests()
    installBridge()
    $windwalkerSlot.set(window.document.createElement('span'))
  })

  afterEach(() => {
    cleanup()
    $windwalkerSlot.set(null)
    resetLiveHudForTests()
    vi.useRealTimers()
    delete (window as unknown as { hermesDesktop?: unknown }).hermesDesktop
  })

  it('renders nothing without the native bridge (web)', () => {
    delete (window as unknown as { hermesDesktop?: unknown }).hermesDesktop
    const { container } = render(<LiveHudPanel />)
    expect(container.innerHTML).toBe('')
  })

  it('setup step discloses Google, the API key, direct billing and cap, then continues to main', async () => {
    const { container } = render(<LiveHudPanel />)
    fireEvent.click(launchButton()!)
    const dialog = screen.getByRole('dialog', {
      name: /Set up Hermes Windwalker/
    })
    expect(dialog).toBeTruthy()
    const text = container.textContent ?? ''
    expect(text).toMatch(/entire desktop and microphone audio/)
    expect(text).toMatch(/directly to Google's Gemini Live API/)
    expect(text).toMatch(/Gemini API key configured for this Hermes profile/)
    expect(text).toMatch(/billed by Google/)
    expect(text).toMatch(/does not charge for it or estimate the cost/)
    expect(text).toMatch(/up to 2 hours/)
    expect(text).not.toMatch(/\$|Nous|credits|per minute|\/min/i)
    expect(text).toMatch(/may reconnect during a session and drop for a moment/)
    expect(text).toMatch(/not replayed/)
    expect(text).toMatch(/Pause stops sharing your screen and microphone/)
    expect(text).not.toMatch(/billing continues/i)
    expect(text).toMatch(/system dialog/)
    expect(text).not.toMatch(/Agree and start/)
    // No talkback switch: Windwalker is voice in, text out.
    expect(container.querySelector('[data-windwalker-speak]')).toBeNull()
    expect(container.querySelector('[role="checkbox"]')).toBeNull()
    expect(container.querySelector('[data-windwalker-replies]')!.textContent).toMatch(/never talks back.*appear as text/)

    await act(async () => {
      fireEvent.click(container.querySelector('[data-windwalker-continue]')!)
    })
    expect(start).toHaveBeenCalledWith()
    // Connecting shows the strip, never the idle launcher.
    expect(container.querySelector('[data-live-phase="starting"]')).toBeTruthy()
    expect(launchButton()).toBeNull()
    await emit({ kind: 'status', text: 'Waiting for consent' })
    expect(container.textContent).toContain('Confirm sharing')
    await emit({ kind: 'status', text: 'Checking Gemini API key…' })
    expect(container.textContent).toContain('Checking Gemini API key…')
    expect(container.textContent).not.toContain('Confirm sharing')
  })

  it('shows finished answers and questions as text; new speech clears the old answer', async () => {
    replay = snapshot({ paused: false, phase: 'live' })
    const { container } = render(<LiveHudPanel />)
    expect(container.textContent).toContain('Text replies')
    expect(container.querySelector('[data-windwalker-reply]')).toBeNull()
    await emit({ kind: 'partial', text: 'What is the total?' })
    await emit({ kind: 'reply', text: 'The total is 42.' })
    expect(container.querySelector('[data-windwalker-reply]')!.textContent).toContain('The total is 42.')
    expect(container.textContent).toContain('What is the total?')
    await emit({ kind: 'partial', text: 'Open the' })
    expect(container.querySelector('[data-windwalker-reply]')).toBeNull()
    await emit({ kind: 'reply', text: 'Which file should I open?' })
    expect(container.querySelector('[data-windwalker-reply]')!.textContent).toContain('Which file should I open?')
    await emit(snapshot({ phase: 'idle' }))
    await emit({ kind: 'reply', text: 'late' })
    expect($liveHud.get().reply).toBe('')
  })

  it('double launch is single-flight', async () => {
    await act(async () => {
      void startLiveHud()
      void startLiveHud()
    })
    expect(start).toHaveBeenCalledTimes(1)
  })

  it('Stop while connecting shows no false error when start rejects', async () => {
    render(<LiveHudPanel />)
    let rejected = false
    await act(async () => {
      void startLiveHud().catch(() => {
        rejected = true
      })
    })
    act(() => stopLiveHud())
    expect(stop).toHaveBeenCalled()
    expect($liveHud.get().phase).toBe('stopping')
    await act(async () => started!.reject(new Error('worker killed')))
    await emit({ kind: 'error', text: 'socket closed' })
    expect(rejected).toBe(true)
    expect($liveHud.get().phase).toBe('stopping')
    expect(screen.queryByRole('alert')).toBeNull()
    await emit({ kind: 'stopped', text: '' })
    expect($liveHud.get().phase).toBe('idle')
  })

  it('a stop main never confirms eventually surfaces an error', async () => {
    vi.useFakeTimers()
    $liveHud.set(reduceLiveHudEvent({ ...$liveHud.get(), phase: 'starting' }, { kind: 'ready', text: '' }))
    stopLiveHud()
    expect($liveHud.get().phase).toBe('stopping')
    vi.advanceTimersByTime(5000)
    expect($liveHud.get().phase).toBe('stopping')
    vi.advanceTimersByTime(4500)
    expect($liveHud.get().phase).toBe('stopping')
    vi.advanceTimersByTime(12000)
    expect($liveHud.get().phase).toBe('error')
    expect($liveHud.get().error).toBeTruthy()
  })

  it('late mount converges on the authoritative snapshot replay', () => {
    replay = snapshot({
      error: '',
      paused: true,
      phase: 'live',
      status: 'ok'
    })
    const { container } = render(<LiveHudPanel />)
    expect($liveHud.get()).toMatchObject({
      paused: true,
      phase: 'live'
    })
    expect(container.querySelector('[data-live-phase="paused"]')).toBeTruthy()
    expect(container.querySelector('[data-windwalker-paused]')!.textContent).toMatch(/not shared until you resume/)
  })

  it('idle snapshot clears; stale events after stop do not resurrect the strip', async () => {
    replay = snapshot({ paused: false, phase: 'live' })
    const { container } = render(<LiveHudPanel />)
    await emit(snapshot({ phase: 'idle' }))
    await emit({ kind: 'partial', text: 'late words' })
    await emit({ kind: 'ready', text: '' })
    expect($liveHud.get().phase).toBe('idle')
    expect(container.querySelector('[data-windwalker-strip]')).toBeNull()
    expect(launchButton()).toBeTruthy()
  })

  it('live strip: transcript replaced, elapsed clock without estimate, pause notice, stop', async () => {
    vi.useFakeTimers()
    replay = snapshot({ paused: false, phase: 'live' })
    const { container } = render(<LiveHudPanel />)
    await emit({ kind: 'partial', text: 'open' })
    await emit({ kind: 'partial', text: 'open the terminal' })
    expect(container.querySelector('.live-hud-transcript')!.textContent).toBe('open the terminal')
    act(() => {
      vi.advanceTimersByTime(30_000)
    })
    expect(container.querySelector('[data-windwalker-elapsed]')!.textContent).toBe(
      '0:30 of 2:00:00 max · billed by Google to your API key'
    )
    expect(container.textContent).not.toMatch(/\$/)

    // Pause is a labelled button, not an icon-only control.
    const pauseBtn = container.querySelector('[data-windwalker-pause]')!
    expect(pauseBtn.textContent).toBe('Pause')
    expect(pauseBtn.getAttribute('aria-label')).toBe('Pause sharing')
    fireEvent.click(pauseBtn)
    expect(pause).toHaveBeenCalledWith(true)
    expect(container.querySelector('[data-windwalker-paused]')!.textContent).toMatch(
      /Screen and microphone are not shared until you resume/
    )
    expect(container.querySelector('[data-windwalker-pause]')!.textContent).toBe('Resume')

    // Past an hour the clock reads h:mm:ss; it never runs past the cap.
    act(() => {
      vi.advanceTimersByTime(3600_000)
    })
    expect(container.querySelector('[data-windwalker-elapsed]')!.textContent).toMatch(/^1:00:30 of 2:00:00 max/)
    act(() => {
      vi.advanceTimersByTime(7200_000)
    })
    expect(container.querySelector('[data-windwalker-elapsed]')!.textContent).toMatch(/^2:00:00 of 2:00:00 max/)

    fireEvent.click(container.querySelector('[data-windwalker-stop]')!)
    expect(stop).toHaveBeenCalled()
    expect(container.querySelector('[data-live-phase="stopping"]')).toBeTruthy()
    await emit({ kind: 'stopped', text: '' })
    expect(container.querySelector('[data-windwalker-strip]')).toBeNull()
    expect(launchButton()).toBeTruthy()
  })

  it('real failures surface and can be dismissed', async () => {
    replay = snapshot({ paused: false, phase: 'live' })
    const { container } = render(<LiveHudPanel />)
    await emit({ kind: 'error', text: 'Quota exhausted' })
    await emit({ kind: 'stopped', text: '' })
    expect(screen.getByRole('alert').textContent).toBe('Quota exhausted')
    fireEvent.click(container.querySelector('[data-windwalker-dismiss]')!)
    expect($liveHud.get().phase).toBe('idle')
  })

  it('formats long sessions and the limit', () => {
    expect(formatClock(59)).toBe('0:59')
    expect(formatClock(3599)).toBe('59:59')
    expect(formatClock(7200)).toBe('2:00:00')
    expect(formatLimit(7200)).toBe('2 hours')
    expect(formatLimit(3600)).toBe('1 hour')
    expect(formatLimit(90 * 60)).toBe('90 minutes')
  })

  it('renewal status from main is shown verbatim', async () => {
    replay = snapshot({ paused: false, phase: 'live' })
    const { container } = render(<LiveHudPanel />)
    await emit({ kind: 'status', text: 'Renewing connection…' })
    expect(container.querySelector('.live-hud-status')!.textContent).toBe('Renewing connection…')
  })

  it('awaits HUD open before calling liveHud.start from the main window', async () => {
    $hudActive.set(false)
    let resolveHudOpen: (() => void) | null = null
    const hudOpen = vi.fn(
      () =>
        new Promise<{ ok: boolean }>(resolve => {
          resolveHudOpen = () => resolve({ ok: true })
        })
    )
    ;(window as unknown as { hermesDesktop: Record<string, unknown> }).hermesDesktop.hud = { open: hudOpen }

    const pending = startLiveHud()
    await Promise.resolve()
    expect(hudOpen).toHaveBeenCalledTimes(1)
    expect(start).not.toHaveBeenCalled()

    resolveHudOpen!()
    await vi.waitFor(() => expect(start).toHaveBeenCalledWith())

    started!.resolve()
    await pending
  })

  it('bounds waiting if HUD open never resolves and surfaces an error', async () => {
    vi.useFakeTimers()
    $hudActive.set(false)
    const hudOpen = vi.fn(() => new Promise<{ ok: boolean }>(() => {}))
    ;(window as unknown as { hermesDesktop: Record<string, unknown> }).hermesDesktop.hud = { open: hudOpen }

    const pending = startLiveHud()
    const rejected = expect(pending).rejects.toThrow(/HUD did not open in time/)
    await vi.advanceTimersByTimeAsync(HUD_OPEN_TIMEOUT_MS)
    await rejected
    expect(start).not.toHaveBeenCalled()
    expect($liveHud.get().phase).toBe('error')
    expect($liveHud.get().error).toMatch(/HUD did not open in time/)
  })

  it('cancels launch cleanly when Stop is pressed while HUD open is pending', async () => {
    $hudActive.set(false)
    let resolveHudOpen: (() => void) | null = null
    const hudOpen = vi.fn(
      () =>
        new Promise<{ ok: boolean }>(resolve => {
          resolveHudOpen = () => resolve({ ok: true })
        })
    )
    ;(window as unknown as { hermesDesktop: Record<string, unknown> }).hermesDesktop.hud = { open: hudOpen }

    const pending = startLiveHud()
    await Promise.resolve()
    expect(hudOpen).toHaveBeenCalledTimes(1)

    act(() => stopLiveHud())
    expect(stop).toHaveBeenCalledTimes(1)
    expect($liveHud.get().phase).toBe('stopping')

    resolveHudOpen!()
    await pending
    expect(start).not.toHaveBeenCalled()
    expect($liveHud.get().phase).toBe('stopping')
  })

  it('clock comes from the snapshot and missing-key errors surface verbatim', async () => {
    const starting = reduceLiveHudEvent(
      $liveHud.get(),
      snapshot({ phase: 'starting', startedAt: 1700000000000 }),
      1700000005000
    )
    expect(starting.startedAt).toBe(1700000000000)

    render(<LiveHudPanel />)
    const missing = 'Windwalker needs a Google Gemini API key. Add GEMINI_API_KEY to /h/.env and start again.'
    await emit(snapshot({ error: missing, paused: false, phase: 'error' }))
    expect(screen.getByRole('alert').textContent).toBe(missing)
  })
})