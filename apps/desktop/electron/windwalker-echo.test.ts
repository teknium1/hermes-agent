import { expect, test } from 'vitest'

import { audioOpenMode, PlaybackReference } from './windwalker-echo'

test('delayed speaker bleed is suppressed, independent overlapping speech survives', () => {
  const ref = new PlaybackReference()
  const reply = Float32Array.from({ length: 512 }, (_, i) => Math.sin(i * i * 0.0008) * 0.31)
  ref.append(reply)
  for (let i = 0; i < 4; i++) {
    ref.append(new Float32Array(512))
  }
  const mic = reply.map(x => x * 0.32)
  expect(ref.echo(mic)).toBe(true)
  const overlap = mic.map((x, i) => x + 0.19 * Math.sin(i * 0.18))
  expect(ref.echo(overlap)).toBe(false)
  expect(ref.echo(new Float32Array(512))).toBe(false)
})

test('only an explicit silent open drops speech; legacy opens keep it', () => {
  expect(audioOpenMode('silent')).toEqual({ privateSeat: false, speak: false })
  expect(audioOpenMode('private silent')).toEqual({ privateSeat: true, speak: false })
  expect(audioOpenMode('speak')).toEqual({ privateSeat: false, speak: true })
  expect(audioOpenMode('private,speak')).toEqual({ privateSeat: true, speak: true })
  expect(audioOpenMode('')).toEqual({ privateSeat: false, speak: true })
  expect(audioOpenMode('private')).toEqual({ privateSeat: true, speak: true })
  expect(audioOpenMode(undefined)).toEqual({ privateSeat: false, speak: true })
})
