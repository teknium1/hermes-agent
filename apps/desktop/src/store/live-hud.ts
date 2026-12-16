/**
 * Hermes Windwalker — an opt-in full-desktop voice mode inside the regular
 * (model-agnostic) HUD. While a session runs, the microphone and the entire
 * desktop stream directly to Google (Gemini Live) using Nous credentials, and
 * Gemini may click/type across applications. Actions-only by default; "Speak
 * back" is an explicit opt-in.
 *
 * Main owns the stream (it runs the Python worker), shows the native,
 * authoritative consent dialog on every launch, and broadcasts every event to
 * every HUD/main window through `window.hermesDesktop.liveHud.onEvent`. On
 * subscribe (and on state changes) main replays a `snapshot` event, so a
 * late-mounted window converges on the same state; this store mirrors it.
 */

import { atom } from 'nanostores'

import { $hudActive, canUseHud, openHud } from '@/store/hud'
import { isHudWindow } from '@/store/windows'

export type LiveHudEventKind = 'action' | 'billable' | 'error' | 'partial' | 'ready' | 'snapshot' | 'status' | 'stopped'

export interface LiveHudEvent {
  kind: LiveHudEventKind | string
  text: string
}

export interface LiveHudApi {
  /** `speak` opts into spoken replies; false = actions only. Main shows its own
   *  consent dialog first; declining ends with an `idle` snapshot. */
  start: (speak: boolean) => Promise<void>
  stop: () => void
  pause: (paused: boolean) => void
  /** `snapshot` events carry JSON `{phase, paused, speak, status, error}`. */
  onEvent: (fn: (event: LiveHudEvent) => void) => () => void
}

export type LiveHudPhase = 'error' | 'idle' | 'live' | 'starting' | 'stopping'

export interface LiveHudState {
  phase: LiveHudPhase
  /** Whether this session was started with spoken replies. */
  speak: boolean
  paused: boolean
  /** Accumulated current transcript from the worker — replaced, never appended. */
  transcript: string
  status: string
  /** Most recent desktop actions, newest last. */
  actions: string[]
  error: string
  /** Epoch ms this window first saw the session live (billing clock). */
  startedAt: number | null
  minimumSeconds: number
}

/** Pricing and private-preview limits shown to the user (main enforces them). */
export const WINDWALKER_USD_PER_MINUTE = 0.023
/** Longest single session; the connection renews automatically within it. */
export const WINDWALKER_CAP_SECONDS = 7200

/** Minimum charge applies to each issued window, even before it starts. */
export const windwalkerCostUsd = (elapsedSeconds: number, minimumSeconds = 60): number =>
  (Math.max(minimumSeconds, elapsedSeconds) / 60) * WINDWALKER_USD_PER_MINUTE

export const IDLE_LIVE_HUD: LiveHudState = Object.freeze({
  actions: [],
  minimumSeconds: 60,
  error: '',
  paused: false,
  phase: 'idle',
  speak: false,
  startedAt: null,
  status: '',
  transcript: ''
}) as LiveHudState

const MAX_ACTIONS = 3
/** If main never confirms a stop, stop waiting on it. */
const STOP_FALLBACK_MS = 20000
/** Bound waiting for the HUD window IPC so launch cannot hang indefinitely. */
export const HUD_OPEN_TIMEOUT_MS = 10000

export const $windwalkerSlot = atom<HTMLSpanElement | null>(null)
export const $liveHud = atom<LiveHudState>(IDLE_LIVE_HUD)

export const liveHudApi = (): LiveHudApi | undefined =>
  typeof window === 'undefined' ? undefined : window.hermesDesktop?.liveHud

/** Desktop only: Windwalker exists only when main exposes the bridge. */
export const canUseLiveHud = (): boolean => typeof liveHudApi()?.start === 'function'

const patch = (next: Partial<LiveHudState>) => $liveHud.set({ ...$liveHud.get(), ...next })

const SNAPSHOT_PHASES: readonly LiveHudPhase[] = ['error', 'idle', 'live', 'starting', 'stopping']

interface LiveHudSnapshot {
  phase?: unknown
  paused?: unknown
  speak?: unknown
  status?: unknown
  error?: unknown
  startedAt?: unknown
  minimumSeconds?: unknown
}

function billingFloor(value: unknown, previous: number) {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 60 && value <= WINDWALKER_CAP_SECONDS
    ? value
    : previous
}

function resolveStartedAt(
  phase: LiveHudPhase,
  snapStartedAt: number | null,
  currentStartedAt: number | null,
  now: number
): number | null {
  if (phase === 'error') {
    return null
  }

  return phase === 'live' ? (snapStartedAt ?? currentStartedAt ?? now) : (snapStartedAt ?? currentStartedAt)
}

function applySnapshot(state: LiveHudState, text: string, now: number): LiveHudState {
  let snap: LiveHudSnapshot

  try {
    snap = JSON.parse(text) as LiveHudSnapshot
  } catch {
    return state
  }

  const phase = SNAPSHOT_PHASES.find(p => p === snap?.phase)

  if (!phase) {
    return state
  }

  if (phase === 'idle') {
    return IDLE_LIVE_HUD
  }

  // The user pressed Stop: a teardown failure reported now is not an error to show.
  if (phase === 'error' && state.phase === 'stopping' && !String(snap.error).includes('check usage')) {
    return state
  }

  const fresh = state.phase === 'idle' || state.phase === 'error'
  const snapStartedAt = typeof snap.startedAt === 'number' && snap.startedAt > 0 ? snap.startedAt : null

  return {
    ...(fresh && phase !== 'error' ? IDLE_LIVE_HUD : state),
    error: phase === 'error' ? String(snap.error ?? '') || state.error : '',
    paused: phase === 'live' && snap.paused === true,
    minimumSeconds: billingFloor(snap.minimumSeconds, state.minimumSeconds),
    phase,
    speak: snap.speak === true,
    startedAt: resolveStartedAt(phase, snapStartedAt, state.startedAt, now),
    status: typeof snap.status === 'string' ? snap.status : state.status
  }
}

/** Whether a session event still belongs on screen (not after the user stopped). */
const sessionOpen = (phase: LiveHudPhase) => phase === 'starting' || phase === 'live'

type EventReducer = (state: LiveHudState, text: string, now: number) => LiveHudState

const EVENT_REDUCERS: Record<LiveHudEventKind, EventReducer> = {
  action: (state, text) =>
    sessionOpen(state.phase) ? { ...state, actions: [...state.actions, text].slice(-MAX_ACTIONS) } : state,
  billable: (state, _text, now) => (sessionOpen(state.phase) ? { ...state, startedAt: state.startedAt ?? now } : state),
  error: (state, text) =>
    // A manual Stop tears the worker down; whatever it reports then is not a failure
    // unless closure of a billable session could not be confirmed.
    state.phase === 'idle' || (state.phase === 'stopping' && !text.includes('check usage'))
      ? state
      : { ...state, error: text, paused: false, phase: 'error', startedAt: null },
  partial: (state, text) => (sessionOpen(state.phase) ? { ...state, transcript: text } : state),
  ready: (state, text, now) =>
    sessionOpen(state.phase)
      ? { ...state, error: '', phase: 'live', startedAt: state.startedAt ?? now, status: text || state.status }
      : state,
  snapshot: applySnapshot,
  status: (state, text) => (state.phase === 'idle' ? state : { ...state, status: text }),
  stopped: state => (state.phase === 'error' ? state : IDLE_LIVE_HUD)
}

export function reduceLiveHudEvent(state: LiveHudState, event: LiveHudEvent, now = Date.now()): LiveHudState {
  const reducer = EVENT_REDUCERS[event.kind as LiveHudEventKind]

  return reducer ? reducer(state, String(event.text ?? ''), now) : state
}

// ── remembered setup ─────────────────────────────────────────────────────────
// Only the Speak back choice is remembered. Consent is never stored: main asks
// for it in a native dialog on every launch.
const PREFS_KEY = 'hermes.windwalker.prefs.v1'
const LEGACY_KEY = 'hermes.windwalker.consent.v1'

export interface WindwalkerPrefs {
  speak: boolean
}

export function readWindwalkerPrefs(): WindwalkerPrefs {
  try {
    const raw = window.localStorage?.getItem(PREFS_KEY) ?? window.localStorage?.getItem(LEGACY_KEY)
    const parsed = raw ? (JSON.parse(raw) as Partial<WindwalkerPrefs>) : null

    return { speak: parsed?.speak === true }
  } catch {
    return { speak: false }
  }
}

export function saveWindwalkerPrefs(prefs: WindwalkerPrefs): void {
  try {
    window.localStorage?.setItem(PREFS_KEY, JSON.stringify({ speak: prefs.speak === true }))
    window.localStorage?.removeItem(LEGACY_KEY)
  } catch {
    // Storage unavailable: the checkbox simply starts unchecked next time.
  }
}

// ── bridge wiring ────────────────────────────────────────────────────────────
let unsubscribe: (() => void) | null = null
let subscribers = 0
/** Bumped by every start/stop so a stale `start()` settle can't clobber newer state. */
let generation = 0
let stopFallback: ReturnType<typeof setTimeout> | null = null

function clearStopFallback() {
  if (stopFallback) {
    clearTimeout(stopFallback)
    stopFallback = null
  }
}

/** Ref-counted: every mounted surface calls it; the last release unsubscribes.
 *  The first subscribe gets main's snapshot replay, so late mounts converge. */
export function connectLiveHud(): () => void {
  const api = liveHudApi()

  if (!api) {
    return () => {}
  }

  subscribers += 1

  if (!unsubscribe) {
    unsubscribe = api.onEvent(event => {
      const next = reduceLiveHudEvent($liveHud.get(), event)

      if (next.phase !== 'stopping') {
        clearStopFallback()
      }

      $liveHud.set(next)
    })
  }

  let released = false

  return () => {
    if (released) {
      return
    }

    released = true
    subscribers = Math.max(0, subscribers - 1)

    if (subscribers === 0) {
      unsubscribe?.()
      unsubscribe = null
    }
  }
}

/**
 * Called after the in-app setup step. Main then shows its native consent
 * dialog; declining ends as `idle`. Opens the regular HUD when the shell has
 * one; without a HUD shell the main window hosts the strip itself.
 */
export async function startLiveHud(speak = false): Promise<void> {
  const api = liveHudApi()

  if (!api) {
    throw new Error('Hermes Windwalker is only available in the desktop app.')
  }

  const { phase } = $liveHud.get()

  // Already launching, running or tearing down: a second click is a no-op.
  if (phase !== 'idle' && phase !== 'error') {
    return
  }

  const release = connectLiveHud()
  const mine = ++generation
  clearStopFallback()
  $liveHud.set({ ...IDLE_LIVE_HUD, phase: 'starting', speak })

  const hostedByHud = !isHudWindow() && canUseHud()

  try {
    if (hostedByHud && !$hudActive.get()) {
      let timer: ReturnType<typeof setTimeout> | null = null

      try {
        await Promise.race([
          openHud(),
          new Promise<never>((_, reject) => {
            timer = setTimeout(
              () => reject(new Error('HUD did not open in time. Reopen the HUD and try again.')),
              HUD_OPEN_TIMEOUT_MS
            )
          })
        ])
      } finally {
        if (timer) {
          clearTimeout(timer)
        }
      }
    }

    if (mine !== generation || $liveHud.get().phase !== 'starting') {
      return
    }

    await api.start(speak)
  } catch (error) {
    // Stopped, declined or relaunched meanwhile: not an error worth showing.
    if (mine === generation && $liveHud.get().phase === 'starting') {
      patch({
        error: error instanceof Error ? error.message : String(error),
        phase: 'error'
      })
    }

    throw error
  } finally {
    release()
  }

  const after = $liveHud.get().phase

  if (hostedByHud && mine === generation && (after === 'starting' || after === 'live')) {
    window.hermesDesktop?.windowControls?.minimize()
  }
}

export function setLiveHudPaused(paused: boolean): void {
  if ($liveHud.get().phase !== 'live') {
    return
  }

  liveHudApi()?.pause(paused)
  patch({ paused })
}

/** Ends the session (also cancels a launch in progress) or dismisses an error.
 *  Shows `stopping` until main confirms; the regular HUD stays open. */
export function stopLiveHud(): void {
  const { phase } = $liveHud.get()

  generation += 1
  clearStopFallback()

  if (phase === 'idle' || phase === 'error') {
    if (phase === 'error') {
      liveHudApi()?.stop()
    }

    $liveHud.set(IDLE_LIVE_HUD)

    return
  }

  liveHudApi()?.stop()
  patch({ paused: false, phase: 'stopping' })
  stopFallback = setTimeout(() => {
    stopFallback = null

    if ($liveHud.get().phase === 'stopping') {
      patch({ phase: 'error', error: 'Could not confirm the session ended. Check Nous usage before restarting.' })
    }
  }, STOP_FALLBACK_MS)
}

/** Test hook: forget module wiring between cases. */
export function resetLiveHudForTests(): void {
  unsubscribe?.()
  unsubscribe = null
  subscribers = 0
  generation += 1
  clearStopFallback()
  $liveHud.set(IDLE_LIVE_HUD)
}
