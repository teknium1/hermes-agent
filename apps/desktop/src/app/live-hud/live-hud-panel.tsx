import './live-hud.css'

import { useStore } from '@nanostores/react'
import { useEffect } from 'react'
import { createPortal } from 'react-dom'

import { Codicon } from '@/components/ui/codicon'
import {
  $liveHud,
  $windwalkerSlot,
  canUseLiveHud,
  connectLiveHud,
  setLiveHudPaused,
  stopLiveHud
} from '@/store/live-hud'

import { useWindwalkerLaunch, WINDWALKER, WindwalkerConsentCard } from './live-hud-consent'

const PHASE_LABEL = {
  error: 'Error',
  idle: '',
  live: 'Live',
  starting: 'Connecting'
} as const

/**
 * Hermes Windwalker inside the regular HUD. Idle: one small launcher chip, so
 * the HUD stays the plain model-agnostic chat. First launch: inline consent
 * card. Running: strip with status, the cumulative utterance, the last action,
 * Pause/Resume and Stop ("Exit to HUD" — the regular HUD stays open).
 * Renders nothing unless main exposes the native liveHud bridge.
 */
export function LiveHudPanel({ host = 'hud' }: { host?: 'hud' | 'main' }) {
  const available = canUseLiveHud()
  const live = useStore($liveHud)
  const flow = useWindwalkerLaunch()
  const slot = useStore($windwalkerSlot)

  useEffect(() => (available ? connectLiveHud() : undefined), [available])

  if (!available) {
    return null
  }

  if (live.phase === 'idle') {
    if (flow.consenting) {
      return <WindwalkerConsentCard flow={flow} />
    }

    // The main-window fallback is launched from the rail menu instead.
    return host === 'hud' && slot
      ? createPortal(
          <button
            aria-label={`Start ${WINDWALKER}`}
            className="windwalker-launcher"
            data-windwalker-launch=""
            onClick={flow.launch}
            title={`${WINDWALKER} — control your desktop by voice`}
            type="button"
          >
            <Codicon name="broadcast" />
            <span>Windwalker</span>
          </button>,
          slot
        )
      : null
  }

  const phase = live.paused && live.phase === 'live' ? 'paused' : live.phase
  const lastAction = live.actions.at(-1)

  const status =
    live.phase === 'error'
      ? live.error
      : live.paused
        ? 'Paused · billing continues'
        : live.phase === 'starting'
          ? 'Connecting…'
          : `Mic + entire desktop · ${live.speak ? 'Speak back' : 'Actions only'}`

  return (
    <section
      aria-label={WINDWALKER}
      aria-live="polite"
      className="live-hud-panel"
      data-live-host={host}
      data-live-phase={phase}
    >
      <div className="live-hud-row">
        <span aria-hidden className="live-hud-dot" />
        <strong className="live-hud-phase">
          Windwalker · {phase === 'paused' ? 'Paused' : PHASE_LABEL[live.phase]}
        </strong>
        <span className="live-hud-status" title={live.status || status}>
          {status}
        </span>
        <span className="live-hud-controls">
          {live.phase === 'live' && (
            <button
              aria-label={live.paused ? 'Resume' : 'Pause'}
              className="live-hud-btn"
              data-windwalker-pause=""
              onClick={() => setLiveHudPaused(!live.paused)}
              title={live.paused ? 'Resume' : 'Pause'}
              type="button"
            >
              <Codicon name={live.paused ? 'debug-start' : 'debug-pause'} />
            </button>
          )}
          <button
            aria-label="Stop and exit to HUD"
            className="live-hud-btn live-hud-btn-text"
            data-tone="stop"
            data-windwalker-stop=""
            onClick={stopLiveHud}
            title="Stop Windwalker and return to the normal HUD"
            type="button"
          >
            <Codicon name="debug-stop" />
            <span>Stop</span>
          </button>
        </span>
      </div>
      {live.transcript && <p className="live-hud-transcript">{live.transcript}</p>}
      {lastAction && (
        <p className="live-hud-action" key={`${live.actions.length}:${lastAction}`}>
          <Codicon name="symbol-operator" /> {lastAction}
        </p>
      )}
    </section>
  )
}
