import { describe, expect, it } from 'vitest'

import { BUNDLED_LOCALES } from '@/i18n/catalog'

import { liveHudCopy } from './live-hud-copy'

// Hermes Windwalker is presented as our own product: no upstream vendor names
// anywhere in the copy a user sees on the way to using it.
const VENDOR = /gemini|google/i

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
  it.each(BUNDLED_LOCALES)('%s HUD copy names Hermes Windwalker and no vendor', locale => {
    const copy = liveHudCopy(locale)

    expect(copy.name).toBe('Hermes Windwalker')
    expect(strings(copy).filter(s => VENDOR.test(s))).toEqual([])
  })
})
