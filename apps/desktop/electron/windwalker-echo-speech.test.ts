import { describe, expect, it } from 'vitest'

import { PlaybackReference } from './windwalker-echo'

const RATE = 16000
const FRAME = 512

// Deterministic voiced speech: glottal harmonics under a moving pitch contour,
// two formant bumps, syllable-rate envelope. Two "speakers" differ in pitch,
// formants and rhythm, like the user talking over a spoken reply.
function voice(seconds: number, f0: number, formants: [number, number], syllableHz: number, seed: number) {
  const out = new Float32Array(Math.round(seconds * RATE))
  let phase = 0
  let rng = seed
  const noise = () => {
    rng = (rng * 1103515245 + 12345) % 2147483648
    return rng / 2147483648 - 0.5
  }
  for (let i = 0; i < out.length; i++) {
    const t = i / RATE
    const pitch = f0 * (1 + 0.12 * Math.sin(2 * Math.PI * 0.7 * t + seed) + 0.05 * Math.sin(2 * Math.PI * 2.3 * t))
    phase += (2 * Math.PI * pitch) / RATE
    let s = 0
    for (let h = 1; h * pitch < 3800; h++) {
      const f = h * pitch
      const gain =
        Math.exp(-(((f - formants[0]) / 250) ** 2)) + 0.6 * Math.exp(-(((f - formants[1]) / 350) ** 2)) + 0.05
      s += (gain / h) * Math.sin(h * phase)
    }
    const env = Math.max(0, Math.sin(Math.PI * syllableHz * t + seed)) ** 0.6
    out[i] = 0.25 * env * s + 0.004 * noise()
  }
  return out
}

function falseEchoFrames(reply: Float32Array, user: Float32Array) {
  const reference = new PlaybackReference()
  let voiced = 0,
    muted = 0
  for (let at = 0; at + FRAME <= Math.min(reply.length, user.length); at += FRAME) {
    reference.append(reply.subarray(at, at + FRAME))
    const mic = user.slice(at, at + FRAME)
    const rms = Math.sqrt(mic.reduce((a, x) => a + x * x, 0) / FRAME)
    if (rms < 0.02) {
      continue
    }
    voiced++
    if (reference.echo(mic)) {
      muted++
    }
  }
  return { voiced, muted }
}

describe('PlaybackReference against real double talk', () => {
  it('keeps the user speech that continues while a reply is playing', () => {
    const reply = voice(3, 210, [800, 1900], 3.1, 7)
    const user = voice(3, 120, [600, 1200], 4.3, 3)
    const { voiced, muted } = falseEchoFrames(reply, user)
    expect(voiced).toBeGreaterThan(40)
    // Each muted frame is 32 ms of the sentence the model never hears.
    expect(muted / voiced).toBeLessThan(0.05)
  })

  it('still recognises residual echo of the rendered reply', () => {
    const reply = voice(3, 210, [800, 1900], 3.1, 7)
    const delay = Math.round(0.09 * RATE)
    const echoed = new Float32Array(reply.length)
    for (let i = delay; i < reply.length; i++) {
      echoed[i] = 0.3 * reply[i - delay]! + 0.002 * Math.sin(i)
    }
    const reference = new PlaybackReference()
    let loud = 0,
      caught = 0
    for (let at = 0; at + FRAME <= reply.length; at += FRAME) {
      reference.append(reply.subarray(at, at + FRAME))
      const mic = echoed.slice(at, at + FRAME)
      if (Math.sqrt(mic.reduce((a, x) => a + x * x, 0) / FRAME) < 0.01) {
        continue
      }
      loud++
      caught += reference.echo(mic) ? 1 : 0
    }
    expect(loud).toBeGreaterThan(30)
    expect(caught / loud).toBeGreaterThan(0.9)
  })
})
