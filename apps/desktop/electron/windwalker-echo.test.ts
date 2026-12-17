import { expect, test } from 'vitest'

import { audioOpenMode, BargeDetector, PlaybackReference } from './windwalker-echo'

const rms = (x: Float32Array) => Math.sqrt(x.reduce((s, v) => s + v * v, 0) / x.length)
// 32 ms frames at 16 kHz: reply bleed is loud on the raw tap, AEC leaves a residue.
const frames = (n: number, amp: number, f: number) =>
  Array.from({ length: n }, (_, k) => Float32Array.from({ length: 512 }, (_, i) => amp * Math.sin((k * 512 + i) * f)))

test('loud speaker bleed on the raw tap never cuts the reply off', () => {
  const d = new BargeDetector()
  const tap = frames(60, 0.2, 0.11) // reply heard through the speakers, no AEC
  const aec = frames(60, 0.004, 0.11) // residual echo after AEC
  expect(tap.some((t, i) => d.frame(true, rms(aec[i]!), rms(t)))).toBe(false)
})

test('real speech over the reply still interrupts fast, and the tail is not a barge', () => {
  const d = new BargeDetector()
  const voice = frames(10, 0.08, 0.05)
  const fired = voice.findIndex(v => d.frame(true, rms(v), rms(v) * 1.5))
  expect(fired).toBeGreaterThanOrEqual(0)
  expect(fired).toBeLessThan(4) // under ~130 ms with the tap
  const slow = new BargeDetector()
  expect(voice.findIndex(v => slow.frame(true, rms(v), 0))).toBe(5) // AEC-only: ~190 ms
  const after = new BargeDetector()
  expect(voice.some(v => after.frame(false, rms(v), rms(v)))).toBe(false)
})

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
test('late echo of either polarity is removed without muting overlapping quiet speech', () => {
  const ref = new PlaybackReference()
  const reply = Float32Array.from({ length: 512 }, (_, i) => Math.sin(i * i * 0.0008) * 0.31)
  ref.append(reply)
  for (let i = 0; i < 22; i++) {
    ref.append(new Float32Array(512))
  }
  for (const gain of [0.6, -0.6]) {
    const mic = reply.map(x => gain * x)
    expect(ref.cancel(mic)).toBe(true)
    expect(rms(mic)).toBe(0)
    const voice = frames(1, 0.04, 0.18)[0]!
    const mix = reply.map((x, i) => x * gain + voice[i]!)
    // The leftover is the user's voice, not bleed: it must count as speech.
    expect(ref.cancel(mix)).toBe(false)
    // The multi-tap fit may take a sliver of the voice with the bleed.
    expect(rms(mix.map((x, i) => x - voice[i]!))).toBeLessThan(0.006)
  }
})

test('smeared bleed is still echo, a quiet voice talking over it is not', () => {
  const ref = new PlaybackReference()
  const reply = Float32Array.from({ length: 1024 }, (_, i) => Math.sin(i * i * 0.0004) * 0.31)
  ref.append(reply.subarray(0, 512))
  ref.append(reply.subarray(512))
  for (let i = 0; i < 12; i++) {
    ref.append(new Float32Array(512))
  }
  // Resamplers and the room spread bleed over neighbouring samples.
  const bleed = () => Float32Array.from({ length: 512 }, (_, i) => 0.5 * reply[i + 300]! + 0.3 * reply[i + 299]! - 0.1 * reply[i + 301]!)
  const echo = bleed()
  expect(ref.cancel(echo)).toBe(true)
  expect(rms(echo)).toBe(0)
  const voice = frames(1, 0.03, 0.21)[0]!
  const talk = bleed().map((x, i) => x + voice[i]!)
  expect(ref.cancel(talk)).toBe(false)
  expect(rms(talk.map((x, i) => x - voice[i]!))).toBeLessThan(0.004)
})
