import './live-hud.css'

import { useId, useState } from 'react'

import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Codicon } from '@/components/ui/codicon'
import { ConfirmDialog } from '@/components/ui/confirm-dialog'
import { readWindwalkerConsent, saveWindwalkerConsent, startLiveHud } from '@/store/live-hud'

export const WINDWALKER = 'Hermes Windwalker'

/** The disclosure itself: what is shared, with whom, who pays, what it can do. */
export function WindwalkerDisclosure({
  onSpeakChange,
  speak
}: {
  onSpeakChange: (speak: boolean) => void
  speak: boolean
}) {
  const speakId = useId()

  return (
    <div className="windwalker-consent" data-windwalker-consent="">
      <ul className="live-hud-consent">
        <li>
          <Codicon name="mic" />
          <span>
            Your <strong>microphone</strong> and your <strong>entire desktop</strong> are sent to{' '}
            <strong>Google (Gemini Live)</strong> via Nous while the session runs.
          </span>
        </li>
        <li>
          <Codicon name="credit-card" />
          <span>
            Billed to your <strong>Nous credits</strong>. Requires a paid subscription.
          </span>
        </li>
        <li>
          <Codicon name="target" />
          <span>
            Windwalker can <strong>click and type</strong> across apps and change files. Notifications and other visible
            content are shared too.
          </span>
        </li>
        <li>
          <Codicon name="debug-pause" />
          <span>Pause stops sharing, not billing. Stop or press Ctrl+Alt+Esc to end the session.</span>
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
          <strong>Speak back</strong>
          <span className="windwalker-speak-hint">Turn on for spoken replies. Otherwise Windwalker acts silently.</span>
        </span>
      </label>
    </div>
  )
}

/** Consent belongs to this session, never to a previous launch. */
export function useWindwalkerLaunch() {
  const [consenting, setConsenting] = useState(false)
  const [speak, setSpeak] = useState(() => readWindwalkerConsent()?.speak ?? false)

  const launch = () => {
    setSpeak(readWindwalkerConsent()?.speak ?? false)
    setConsenting(true)
  }
  const accept = async () => {
    saveWindwalkerConsent({ speak })
    setConsenting(false)
    await startLiveHud(speak)
  }
  return {
    accept,
    cancel: () => setConsenting(false),
    consenting,
    launch,
    setSpeak,
    speak
  }
}

type Launch = ReturnType<typeof useWindwalkerLaunch>

/** Main-window form: a real dialog (the app window has room for it). */
export function WindwalkerConsentDialog({ flow }: { flow: Launch }) {
  return (
    <ConfirmDialog
      cancelLabel="Not now"
      confirmLabel="Agree and start"
      description="Voice-driven help inside the HUD. Review what it shares before starting."
      dismissOnConfirm
      onClose={flow.cancel}
      onConfirm={flow.accept}
      open={flow.consenting}
      title={`Start ${WINDWALKER}?`}
    >
      <WindwalkerDisclosure onSpeakChange={flow.setSpeak} speak={flow.speak} />
    </ConfirmDialog>
  )
}

/** HUD form: inline card, because the HUD window is too small for a dialog. */
export function WindwalkerConsentCard({ flow }: { flow: Launch }) {
  return (
    <section
      aria-label={`Start ${WINDWALKER}?`}
      className="live-hud-panel windwalker-consent-card"
      data-live-phase="consent"
      role="dialog"
    >
      <strong className="windwalker-consent-title">Start {WINDWALKER}?</strong>
      <WindwalkerDisclosure onSpeakChange={flow.setSpeak} speak={flow.speak} />
      <div className="windwalker-consent-actions">
        <Button data-windwalker-cancel="" onClick={flow.cancel} size="sm" variant="secondary">
          Not now
        </Button>
        <Button data-windwalker-accept="" onClick={() => void flow.accept().catch(() => {})} size="sm">
          Agree and start
        </Button>
      </div>
    </section>
  )
}
