import { useI18n } from '@/i18n'
import { redesignCopy } from '@/i18n/redesign-copy'
import type { BundledLocale } from '@/i18n/types'

/**
 * Hermes Windwalker copy: rail menu, in-app setup step and the live strip.
 * Bundled in English only for now; every other locale falls back to English and
 * language packs translate it under `redesign.windwalker.*`.
 */
const en = {
  name: 'Hermes Windwalker',
  short: 'Windwalker',
  hud: 'HUD',
  openHud: 'Open HUD',
  closeHud: 'Close HUD',
  hudHint: 'Floating chat over any app. Uses your current model.',
  isOn: 'Hermes Windwalker is on',
  stopName: 'Stop Hermes Windwalker',
  stopHint: 'Ends the session and returns to the normal HUD.',
  menuHint: 'Control your desktop by voice with Gemini Live. Billed to Nous credits.',
  launchLabel: 'Start Hermes Windwalker',
  launchTitle: 'Hermes Windwalker — control your desktop by voice',
  setupTitle: 'Set up Hermes Windwalker',
  setupDescription:
    'Choose how it replies, then continue. Hermes asks you to confirm in a system dialog before anything is shared.',
  shares:
    'Your microphone and your entire desktop go directly to Google (Gemini Live) using a temporary token from Nous while the session runs.',
  acts: 'Windwalker can click, paste and edit across apps without asking. It asks when it detects a high-risk action, like signing in or granting access. Visible notifications are shared too.',
  cost: (perMinute: string) => `Costs ${perMinute}/min of Nous credits, minimum 1 minute.`,
  cap: (limit: string) => `Private preview: each session ends automatically after ${limit}.`,
  pauseStop: 'Pause stops sharing but billing continues. Stop (or Ctrl+Alt+Esc) ends the session.',
  speak: 'Speak back',
  speakHint: 'Spoken replies. Off: Windwalker acts silently. Only this choice is remembered.',
  nextStep: 'Next: a system dialog asks you to allow sharing.',
  notNow: 'Not now',
  continue: 'Continue',
  phaseLive: 'Live',
  phaseConnecting: 'Connecting',
  phasePaused: 'Paused',
  phaseStopping: 'Stopping',
  phaseError: 'Error',
  connecting: 'Waiting for your confirmation, then connecting…',
  stopping: 'Ending the session…',
  sharing: (mode: string) => `Mic + entire desktop · ${mode}`,
  speakMode: 'Speak back',
  actionsOnly: 'Actions only',
  pausedNotice: 'Paused: nothing is shared, but billing continues. Stop to end billing.',
  billing: (elapsed: string, cap: string, cost: string) => `${elapsed} of ${cap} · about ${cost} billed`,
  pause: 'Pause',
  resume: 'Resume',
  stop: 'Stop',
  stopLabel: 'Stop and exit to HUD',
  stopTitle: 'Stop Windwalker and return to the normal HUD',
  dismiss: 'Dismiss',
  failed: 'Windwalker stopped unexpectedly.'
}

export type LiveHudCopy = typeof en

const copy = {
  en,
  zh: en,
  'zh-hant': en,
  ja: en,
  ar: en,
  ru: en,
  fr: en,
  de: en,
  es: en
} satisfies Record<BundledLocale, LiveHudCopy>

export const liveHudCopy = redesignCopy('windwalker', copy)

export function useLiveHudCopy(): LiveHudCopy {
  const { locale } = useI18n()

  return liveHudCopy(locale)
}