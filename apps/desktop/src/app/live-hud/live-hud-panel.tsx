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
  stopLiveHud,
  WINDWALKER_CAP_SECONDS
} from '@/store/live-hud'

import { useWindwalkerLaunch, WindwalkerSetupCard } from './live-hud-consent'
import { useLiveHudCopy } from './live-hud-copy'
import { formatClock, useElapsedSeconds } from './live-hud-format'

/**
 * Hermes Windwalker inside the regular HUD. Idle: one small launcher chip, so
 * the HUD stays the plain model-agnostic chat. Launch: inline setup card, then
 * main's native consent dialog. Running: strip with status, elapsed time
 * against the session cap (usage is billed by Google; no estimate), the current
 * transcript, Windwalker's text reply, the last action, Pause/Resume and Stop (the regular HUD stays
 * open). Renders nothing unless main exposes the native liveHud bridge.
 */
export function LiveHudPanel({ host = 'hud' }: { host?: 'hud' | 'main' }) {
  const available = canUseLiveHud()
  const live = useStore($liveHud)
  const flow = useWindwalkerLaunch()
  const slot = useStore($windwalkerSlot)
  const copy = useLiveHudCopy()
  const elapsed = useElapsedSeconds(live.phase === 'live' ? live.startedAt : null)

  useEffect(() => (available ? connectLiveHud() : undefined), [available])

  if (!available) {
    return null
  }

  if (live.phase === 'idle') {
    if (flow.open) {
      return <WindwalkerSetupCard flow={flow} />
    }

    // The main-window fallback is launched from the rail menu instead.
    return host === 'hud' && slot
      ? createPortal(
          <button
            aria-label={copy.launchLabel}
            className="windwalker-launcher"
            data-windwalker-launch=""
            onClick={flow.launch}
            title={copy.launchTitle}
            type="button"
          >
            <Codicon name="broadcast" />
            <span>{copy.short}</span>
          </button>,
          slot
        )
      : null
  }

  const paused = live.paused && live.phase === 'live'
  const phase = paused ? 'paused' : live.phase
  const lastAction = live.actions.at(-1)

  const phaseLabel = {
    error: copy.phaseError,
    live: copy.phaseLive,
    paused: copy.phasePaused,
    starting: copy.phaseConnecting,
    stopping: copy.phaseStopping
  }[phase]

  const status = stripStatus(live, copy)

  return (
    <section
      aria-label={copy.name}
      className="live-hud-panel"
      data-live-host={host}
      data-live-phase={phase}
      data-windwalker-strip=""
    >
      <div className="live-hud-row">
        <span aria-hidden className="live-hud-dot" />
        <strong className="live-hud-phase">
          {copy.short} · {phaseLabel}
        </strong>
        <span
          aria-live={live.phase === 'error' ? 'assertive' : 'polite'}
          className="live-hud-status"
          role={live.phase === 'error' ? 'alert' : 'status'}
          title={live.status || status}
        >
          {status}
        </span>
        <LiveControls paused={paused} phase={live.phase} />
      </div>
      {paused && (
        <p className="live-hud-paused" data-windwalker-paused="" role="status">
          <Codicon name="debug-pause" /> {copy.pausedNotice}
        </p>
      )}
      {live.phase === 'live' && (
        <p className="live-hud-elapsed" data-windwalker-elapsed="">
          {copy.elapsed(formatClock(Math.min(elapsed, WINDWALKER_CAP_SECONDS)), formatClock(WINDWALKER_CAP_SECONDS))}
        </p>
      )}
      {live.transcript && live.phase !== 'error' && <p className="live-hud-transcript">{live.transcript}</p>}
      {live.reply && live.phase !== 'error' && (
        <p aria-label={copy.replyLabel} aria-live="polite" className="live-hud-reply" data-windwalker-reply="" role="status">
          <Codicon name="comment" /> {live.reply}
        </p>
      )}
      {lastAction && live.phase !== 'error' && (
        <p className="live-hud-action" key={`${live.actions.length}:${lastAction}`}>
          <Codicon name="symbol-operator" /> {lastAction}
        </p>
      )}
    </section>
  )
}

function LiveControls({ phase, paused }: { phase: string; paused: boolean }) {
  const copy = useLiveHudCopy()

  return (
    <span className="live-hud-controls">
      {phase === 'live' && (
        <button
          aria-label={paused ? copy.resumeLabel : copy.pauseLabel}
          aria-pressed={paused}
          className="live-hud-btn live-hud-btn-text"
          data-windwalker-pause=""
          onClick={() => setLiveHudPaused(!paused)}
          title={paused ? copy.resumeLabel : copy.pauseLabel}
          type="button"
        >
          <Codicon name={paused ? 'debug-start' : 'debug-pause'} />
          <span>{paused ? copy.resume : copy.pause}</span>
        </button>
      )}
      {phase === 'error' ? (
        <button
          aria-label={copy.dismiss}
          className="live-hud-btn live-hud-btn-text"
          data-windwalker-dismiss=""
          onClick={stopLiveHud}
          title={copy.dismiss}
          type="button"
        >
          <Codicon name="close" />
          <span>{copy.dismiss}</span>
        </button>
      ) : (
        <button
          aria-label={copy.stopLabel}
          className="live-hud-btn live-hud-btn-text"
          data-tone="stop"
          data-windwalker-stop=""
          disabled={phase === 'stopping'}
          onClick={stopLiveHud}
          title={copy.stopTitle}
          type="button"
        >
          <Codicon name="debug-stop" />
          <span>{copy.stop}</span>
        </button>
      )}
    </span>
  )
}

function stripStatus(live: ReturnType<typeof $liveHud.get>, copy: ReturnType<typeof useLiveHudCopy>) {
  if (live.phase === 'starting') {
    return live.status === 'Waiting for consent' ? copy.consentPending : live.status || copy.connecting
  }
  return live.phase === 'error'
    ? live.error || copy.failed
    : live.phase === 'stopping'
      ? copy.stopping
      : /sharing held|ends in|renew|reconnect/i.test(live.status)
        ? live.status
        : copy.sharing(copy.textReplies)
}
