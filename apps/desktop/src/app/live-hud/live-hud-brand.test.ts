import { describe, expect, it } from 'vitest'

import { BUNDLED_LOCALES } from '@/i18n/catalog'

import { liveHudCopy } from './live-hud-copy'

// Hermes Windwalker is our product, but it runs on the user's own Google
// Gemini API key and Google bills that key directly. The copy must say so, and
// must never mention Nous billing, credits or a price estimate.
const NOUS_BILLING = /nous|credits|\$|per minute|\/min/i

function strings(value: unknown): string[] {
  if (typeof value === 'string') {
    return [value]
  }

  if (typeof value === 'function') {
    return [String((value as (...a: string[]) => unknown)('1', '2', '3'))]
  }

  if (value && typeof value === 'object') {
    return Object.values(value).flatMap(strings)
  }

  return []
}

describe('Hermes Windwalker branding', () => {
  it.each(BUNDLED_LOCALES)('%s HUD copy names Hermes Windwalker and discloses direct Google billing', locale => {
    const copy = liveHudCopy(locale)

    expect(copy.name).toBe('Hermes Windwalker')
    expect(strings(copy).filter(s => NOUS_BILLING.test(s))).toEqual([])
    expect(copy.shares).toMatch(/Google's Gemini Live API/)
    expect(copy.apiKey).toMatch(/Gemini API key configured for this Hermes profile/)
    expect(copy.apiKey).toMatch(/billed by Google/)
  })
})