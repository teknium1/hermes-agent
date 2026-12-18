import { useI18n } from '@/i18n'
import { redesignCopy } from '@/i18n/redesign-copy'
import type { BundledLocale } from '@/i18n/types'
import { isMacPlatform } from '@/lib/platform'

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
  menuHint: 'Control your desktop by voice. Uses the API key named in the sharing dialog.',
  launchLabel: 'Start Hermes Windwalker',
  launchTitle: 'Hermes Windwalker — control your desktop by voice',
  setupTitle: 'Set up Hermes Windwalker',
  setupDescription:
    'Review what is shared, then continue. Hermes asks you to confirm in a system dialog before anything is shared.',
  shares:
    "Live mode streams your entire desktop and microphone audio directly to Google's Gemini Live API. Quality mode sends audio clips and screenshots to the provider shown in the sharing dialog.",
  acts: 'Windwalker can click, paste and edit without asking. It asks if it detects a sign-in or access grant, but can miss one. Hide private content and notifications. Nearby voices and media can trigger actions.',
  apiKey:
    "Live mode uses the Gemini API key configured for this Hermes profile and is billed by Google. Quality mode is billed by the selected provider (Google or OpenAI) to its API key. Hermes does not charge for it or estimate the cost.",
  cap: (limit: string) => `Each session runs up to ${limit}, then ends on its own.`,
  renew:
    'The connection may reconnect during a session and drop for a moment. Anything you had not finished saying is not replayed: say it again.',
  pauseStop: `Pause stops sharing your screen and microphone until you resume. Use Stop or ${isMacPlatform() ? 'Ctrl+Option+Esc' : 'Ctrl+Alt+Esc'} before leaving.`,
  replies: 'You speak; Windwalker never talks back. Answers and questions appear as text in this strip.',
  nextStep: 'Next: a system dialog asks you to allow sharing.',
  notNow: 'Not now',
  continue: 'Continue',
  phaseLive: 'Live',
  phaseConnecting: 'Connecting',
  phasePaused: 'Paused',
  phaseStopping: 'Stopping',
  phaseError: 'Error',
  connecting: 'Starting Windwalker…',
  consentPending: 'Confirm sharing in the system dialog.',
  stopping: 'Ending the session…',
  sharing: (mode: string) => `Mic + entire desktop · ${mode}`,
  textReplies: 'Text replies',
  replyLabel: 'Windwalker reply',
  pausedNotice: 'Paused. Screen and microphone are not shared until you resume.',
  elapsed: (elapsed: string, cap: string) => `${elapsed} of ${cap} max · billed to your provider API key`,
  pause: 'Pause',
  pauseLabel: 'Pause sharing',
  resume: 'Resume',
  resumeLabel: 'Resume sharing',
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