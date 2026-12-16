import './live-hud.css'

import { useId, useRef, useState } from 'react'

import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Codicon } from '@/components/ui/codicon'
import { ConfirmDialog } from '@/components/ui/confirm-dialog'
import {
  readWindwalkerPrefs,
  saveWindwalkerPrefs,
  startLiveHud,
  WINDWALKER_CAP_SECONDS,
  WINDWALKER_USD_PER_MINUTE,
  windwalkerCostUsd
} from '@/store/live-hud'

import { useLiveHudCopy } from './live-hud-copy'
import { formatLimit, formatUsd } from './live-hud-format'

/**
 * In-app setup before every launch: what is shared, with whom, what it costs,
 * and the Speak back choice. This is not the consent itself — main shows the
 * native, authoritative consent dialog next, every time.
 */
export function WindwalkerDisclosure({
  onSpeakChange,
  speak
}: {
  onSpeakChange: (speak: boolean) => void
  speak: boolean
}) {
  const copy = useLiveHudCopy()
  const speakId = useId()

  return (
    <div className="windwalker-setup" data-windwalker-setup="">
      <ul className="windwalker-disclosure">
        <li>
          <Codicon name="mic" />
          <span>{copy.shares}</span>
        </li>
        <li>
          <Codicon name="target" />
          <span>{copy.acts}</span>
        </li>
        <li data-windwalker-cost="">
          <Codicon name="credit-card" />
          <span>
            {copy.cost(formatUsd(WINDWALKER_USD_PER_MINUTE), formatUsd(windwalkerCostUsd(WINDWALKER_CAP_SECONDS)))}{' '}
            {copy.cap(formatLimit(WINDWALKER_CAP_SECONDS))}
          </span>
        </li>
        <li data-windwalker-renew="">
          <Codicon name="sync" />
          <span>{copy.renew}</span>
        </li>
        <li>
          <Codicon name="debug-pause" />
          <span>{copy.pauseStop}</span>
        </li>
      </ul>
      <label className="windwalker-speak" htmlFor={speakId}>
        <Checkbox
          checked={speak}
          data-windwalker-speak=""
          id={speakId}
          onCheckedChange={value => onSpeakChange(value === true)}
        />
        <span>
          <strong>{copy.speak}</strong>
          <span className="windwalker-speak-hint">{copy.speakHint}</span>
        </span>
      </label>
      <p className="windwalker-next" data-windwalker-next="">
        <Codicon name="shield" />
        <span>{copy.nextStep}</span>
      </p>
    </div>
  )
}

/** Setup state for one launch surface. `proceed` is single-flight. */
export function useWindwalkerLaunch() {
  const [open, setOpen] = useState(false)
  const [speak, setSpeak] = useState(() => readWindwalkerPrefs().speak)
  const busy = useRef(false)

  const launch = () => {
    setSpeak(readWindwalkerPrefs().speak)
    setOpen(true)
  }

  const proceed = async () => {
    if (busy.current) {
      return
    }

    busy.current = true
    saveWindwalkerPrefs({ speak })
    setOpen(false)

    try {
      await startLiveHud(speak)
    } finally {
      busy.current = false
    }
  }

  return {
    cancel: () => setOpen(false),
    launch,
    open,
    proceed,
    setSpeak,
    speak
  }
}

type Launch = ReturnType<typeof useWindwalkerLaunch>

/** Main-window form: a real dialog (the app window has room for it). */
export function WindwalkerSetupDialog({ flow }: { flow: Launch }) {
  const copy = useLiveHudCopy()

  return (
    <ConfirmDialog
      cancelLabel={copy.notNow}
      confirmLabel={copy.continue}
      description={copy.setupDescription}
      dismissOnConfirm
      onClose={flow.cancel}
      onConfirm={() => flow.proceed().catch(() => {})}
      open={flow.open}
      title={copy.setupTitle}
    >
      <WindwalkerDisclosure onSpeakChange={flow.setSpeak} speak={flow.speak} />
    </ConfirmDialog>
  )
}

/** HUD form: inline card, because the HUD window is too small for a dialog. */
export function WindwalkerSetupCard({ flow }: { flow: Launch }) {
  const copy = useLiveHudCopy()

  return (
    <section
      aria-label={copy.setupTitle}
      className="live-hud-panel windwalker-setup-card"
      data-live-phase="setup"
      role="dialog"
    >
      <strong className="windwalker-setup-title">{copy.setupTitle}</strong>
      <WindwalkerDisclosure onSpeakChange={flow.setSpeak} speak={flow.speak} />
      <div className="windwalker-setup-actions">
        <Button data-windwalker-cancel="" onClick={flow.cancel} size="sm" variant="secondary">
          {copy.notNow}
        </Button>
        <Button data-windwalker-continue="" onClick={() => void flow.proceed().catch(() => {})} size="sm">
          {copy.continue}
        </Button>
      </div>
    </section>
  )
}
