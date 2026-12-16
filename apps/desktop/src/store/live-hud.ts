/**
 * Hermes Windwalker — an opt-in mode inside the regular (model-agnostic) HUD.
 * The microphone and the entire desktop stream to Gemini Live (Google)
 * via Nous, billed to Nous credits; Gemini may click/type across applications.
 * Actions-only by default; "Speak back" is an explicit opt-in.
 *
 * Main owns the stream (it runs the Python bridge) and broadcasts every event to
 * every HUD/main window through `window.hermesDesktop.liveHud.onEvent`. This
 * store mirrors that into one view state per window. Local-only facts the
 * bridge never echoes (paused, consent pending) are synced across windows over a
 * BroadcastChannel so the main window's button and the HUD panel agree.
 */

import { atom } from 'nanostores'

import { $hudActive, canUseHud, openHud } from '@/store/hud'
import { isHudWindow } from '@/store/windows'

export type LiveHudEventKind = 'action' | 'error' | 'partial' | 'ready' | 'status' | 'stopped'

export interface LiveHudEvent {
  kind: LiveHudEventKind | string
  text: string
}

export interface LiveHudApi {
  /** `speak` opts into spoken replies; omitted/false = actions only. */
  start: (speak?: boolean) => Promise<void>
  stop: () => void
  pause: (paused: boolean) => void
  onEvent: (fn: (event: LiveHudEvent) => void) => () => void
}

export type LiveHudPhase = 'error' | 'idle' | 'live' | 'starting'

export interface LiveHudState {
  phase: LiveHudPhase
  /** Whether this session was started with spoken replies. */
  speak: boolean
  paused: boolean
  /** Whole cumulative utterance — replaced, never appended. */
  transcript: string
  status: string
  /** Most recent calculator actions, newest last. */
  actions: string[]
  error: string
}

const IDLE: LiveHudState = {
  actions: [],
  error: '',
  paused: false,
  phase: 'idle',
  speak: false,
  status: '',
  transcript: ''
}
const MAX_ACTIONS = 3

export const $windwalkerSlot = atom<HTMLSpanElement | null>(null)
export const $liveHud = atom<LiveHudState>(IDLE)

export const liveHudApi = (): LiveHudApi | undefined =>
  typeof window === 'undefined' ? undefined : window.hermesDesktop?.liveHud

/** Desktop only: the button exists only when main exposes the bridge. */
export const canUseLiveHud = (): boolean => typeof liveHudApi()?.start === 'function'

const patch = (next: Partial<LiveHudState>) => $liveHud.set({ ...$liveHud.get(), ...next })

export function reduceLiveHudEvent(state: LiveHudState, event: LiveHudEvent): LiveHudState {
  const text = String(event.text ?? '')

  switch (event.kind) {
    case 'ready':
      return {
        ...state,
        error: '',
        phase: 'live',
        status: text || state.status
      }
    case 'partial':
      return {
        ...state,
        phase: state.phase === 'idle' ? 'live' : state.phase,
        transcript: text
      }
    case 'action':
      return {
        ...state,
        actions: [...state.actions, text].slice(-MAX_ACTIONS)
      }
    case 'status':
      return { ...state, status: text, paused: text.startsWith('Paused') || state.paused }
    case 'error':
      return { ...state, error: text, phase: 'error' }
    case 'stopped':
      return { ...IDLE }
    default:
      return state
  }
}

// ── first-run consent ────────────────────────────────────────────────────────
// Remembered per machine profile so the full disclosure shows once; the HUD
// strip still names what is being shared on every run.
const CONSENT_KEY = 'hermes.windwalker.consent.v1'

export interface WindwalkerConsent {
  speak: boolean
}

export function readWindwalkerConsent(): WindwalkerConsent | null {
  try {
    const raw = window.localStorage?.getItem(CONSENT_KEY)
    if (!raw) {
      return null
    }
    const parsed = JSON.parse(raw) as Partial<WindwalkerConsent>
    return { speak: parsed?.speak === true }
  } catch {
    return null
  }
}

export function saveWindwalkerConsent(consent: WindwalkerConsent): void {
  try {
    window.localStorage?.setItem(CONSENT_KEY, JSON.stringify(consent))
  } catch {
    // Storage unavailable: consent simply shows again next time.
  }
}

export function forgetWindwalkerConsent(): void {
  try {
    window.localStorage?.removeItem(CONSENT_KEY)
  } catch {
    // ignore
  }
}

// ── cross-window sync ────────────────────────────────────────────────────────
type SyncMessage = { type: 'paused'; paused: boolean } | { type: 'starting'; speak?: boolean }

let channel: BroadcastChannel | null = null
let unsubscribe: (() => void) | null = null

function post(message: SyncMessage) {
  try {
    channel?.postMessage(message)
  } catch {
    // Channel closed with the window; nothing to sync.
  }
}

/** Idempotent: wire this window to the bridge + sibling windows. */
export function connectLiveHud(): () => void {
  const api = liveHudApi()

  if (!api || unsubscribe) {
    return () => {}
  }

  unsubscribe = api.onEvent(event => $liveHud.set(reduceLiveHudEvent($liveHud.get(), event)))

  if (typeof BroadcastChannel !== 'undefined') {
    channel = new BroadcastChannel('hermes-live-hud')
    channel.onmessage = ({ data }: MessageEvent<SyncMessage>) => {
      if (data?.type === 'paused') {
        patch({ paused: data.paused })
      } else if (data?.type === 'starting' && $liveHud.get().phase === 'idle') {
        patch({
          ...IDLE,
          phase: 'starting',
          speak: data.speak === true,
          status: 'Connecting…'
        })
      }
    }
  }

  return () => {
    unsubscribe?.()
    unsubscribe = null
    channel?.close()
    channel = null
  }
}

/**
 * Called only after the user consented. Opens the regular HUD when the shell
 * has one (it works whether or not the HUD was already up) and asks main to
 * start streaming. Without a HUD shell the main window stays up and hosts the
 * strip itself, so launch never depends on regular HUD being enabled.
 */
export async function startLiveHud(speak = false): Promise<void> {
  const api = liveHudApi()

  if (!api) {
    throw new Error('Hermes Windwalker is only available in the desktop app.')
  }

  connectLiveHud()
  patch({ ...IDLE, phase: 'starting', speak, status: 'Connecting…' })
  post({ speak, type: 'starting' })

  const hostedByHud = !isHudWindow() && canUseHud()

  if (hostedByHud && !$hudActive.get()) {
    openHud()
  }

  try {
    await api.start(speak)
  } catch (error) {
    patch({
      error: error instanceof Error ? error.message : String(error),
      phase: 'error'
    })

    throw error
  }

  if (hostedByHud) {
    window.hermesDesktop?.windowControls?.minimize()
  }
}

export function setLiveHudPaused(paused: boolean): void {
  liveHudApi()?.pause(paused)
  patch({ paused })
  post({ paused, type: 'paused' })
}

/** Optimistic: the strip collapses at once (back to the plain HUD); main's
 *  `stopped` confirms. The regular HUD stays open. */
export function stopLiveHud(): void {
  liveHudApi()?.stop()
  $liveHud.set(IDLE)
  post({ paused: false, type: 'paused' })
}
