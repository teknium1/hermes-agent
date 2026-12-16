import './live-hud.css'

import { useStore } from '@nanostores/react'
import { useEffect, useState } from 'react'

import { hudTargetSessionId } from '@/app/hud/handoff'
import { Codicon } from '@/components/ui/codicon'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { Tip } from '@/components/ui/tooltip'
import { $globalNavEffectiveWidth, globalNavProgress } from '@/store/global-nav'
import { $hudActive, canUseHud, closeHud, openHud } from '@/store/hud'
import { $liveHud, canUseLiveHud, connectLiveHud, stopLiveHud } from '@/store/live-hud'

import { $widthClass } from '../redesign/breakpoints'
import { useRailMenuCollisionPadding } from '../redesign/portal-status-menu'

import { useWindwalkerLaunch, WINDWALKER, WindwalkerConsentDialog } from './live-hud-consent'
import { LiveHudPanel } from './live-hud-panel'

const LABEL = 'HUD'

/**
 * Rail row directly above the notifications bell — the discoverable way into
 * the regular, model-agnostic HUD. Its menu offers "Open HUD" whenever the
 * shell has a HUD, and "Hermes Windwalker" only when main exposes the native
 * liveHud bridge. Renders nothing on the web (neither exists there).
 */
export function LiveHudButton() {
  const hud = canUseHud()
  const windwalker = canUseLiveHud()
  const live = useStore($liveHud)
  const hudOpen = useStore($hudActive)
  const width = useStore($globalNavEffectiveWidth)
  const compact = useStore($widthClass) === 'compact'
  const collapsed = globalNavProgress(width) === 0 || compact
  const collisionPadding = useRailMenuCollisionPadding()
  const [open, setOpen] = useState(false)
  const flow = useWindwalkerLaunch()

  useEffect(() => (windwalker ? connectLiveHud() : undefined), [windwalker])

  if (!hud && !windwalker) {
    return null
  }

  const active = windwalker && live.phase !== 'idle'
  const label = active ? `${WINDWALKER} is on` : LABEL

  const run = (fn: () => void) => () => {
    setOpen(false)
    fn()
  }

  return (
    <>
      <Popover onOpenChange={setOpen} open={open}>
        <Tip disabled={!collapsed} label={label} placement="left-rail">
          <PopoverTrigger asChild>
            <button
              aria-label={label}
              className="portal-nav-row"
              data-live-hud-phase={windwalker ? live.phase : undefined}
              data-nav-spot="live-hud"
              type="button"
            >
              <span aria-hidden className="portal-nav-row-icon">
                <Codicon name="comment-discussion" />
                {active && <span aria-hidden data-slot="rail-alert" data-tone="live" />}
              </span>
              <span className="portal-nav-row-label">{LABEL}</span>
            </button>
          </PopoverTrigger>
        </Tip>
        <PopoverContent
          align="end"
          aria-label={LABEL}
          className="portal-rail-popover live-hud-menu"
          collisionPadding={collisionPadding}
          data-slot="live-hud-menu"
          side="right"
          sideOffset={0}
          variant="menu"
        >
          {hud && (
            <button
              className="live-hud-menu-item"
              data-live-hud-item="hud"
              onClick={run(() => (hudOpen ? closeHud() : openHud(hudTargetSessionId())))}
              type="button"
            >
              <Codicon name="comment-discussion" />
              <span>
                <strong>{hudOpen ? 'Close HUD' : 'Open HUD'}</strong>
                <small>Floating chat over any app. Uses your current model.</small>
              </span>
            </button>
          )}
          {windwalker && (
            <button
              className="live-hud-menu-item"
              data-live-hud-item="windwalker"
              onClick={run(active ? stopLiveHud : flow.launch)}
              type="button"
            >
              <Codicon name={active ? 'debug-stop' : 'broadcast'} />
              <span>
                <strong>{active ? `Stop ${WINDWALKER}` : WINDWALKER}</strong>
                <small>
                  {active
                    ? 'Ends the session and returns to the normal HUD.'
                    : 'Control your desktop by voice. Uses Gemini Live and Nous credits.'}
                </small>
              </span>
            </button>
          )}
        </PopoverContent>
      </Popover>
      {windwalker && <WindwalkerConsentDialog flow={flow} />}
      {/* No HUD shell to host the strip: the main window hosts it. */}
      {windwalker && !hud && <LiveHudPanel host="main" />}
    </>
  )
}
