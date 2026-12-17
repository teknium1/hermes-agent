// What the main process asked the preload to open. `data` is a loose token
// list ('private', 'speak', 'silent', e.g. 'private silent'). Anything that is
// not explicitly 'silent' keeps speech on, so an older main process that only
// sends '' / 'private' keeps echo cancellation and fast barge-in.
export type AudioOpen = { privateSeat: boolean; speak: boolean }

export function audioOpenMode(data: unknown): AudioOpen {
  const tokens = typeof data === 'string' ? data.toLowerCase().split(/[^a-z]+/) : []
  return { privateSeat: tokens.includes('private'), speak: !tokens.includes('silent') }
}

// Local barge-in decision per 32 ms frame. The raw tap has no echo
// cancellation, so on loudspeakers it hears the reply itself; tap energy alone
// must never stop playback. Only frames where the AEC mic also carries speech
// count, the tap merely speeds up a confirmed interruption.
export class BargeDetector {
  private run = 0
  floor = 0.002
  frame(playing: boolean, level: number, tapLevel: number) {
    if (!playing && level < 0.015) {
      this.floor = 0.95 * this.floor + 0.05 * level
    }
    const voiced = playing && level > Math.max(0.016, this.floor * 4)
    const strong = tapLevel > Math.max(0.025, this.floor * 6)
    this.run = voiced ? this.run + (strong ? 2 : 1) : 0
    if (this.run >= 6) {
      this.run = 0
      return true
    }
    return false
  }
  reset() {
    this.run = 0
  }
}

// Secondary residual-echo check after Chromium AEC. Use rendered audio,
// never future network chunks. Compare at every delay up to 480 ms, sampling
// one point in four for a bounded cost. A loud independent voice breaks the match.
// RMS left after subtracting the matched reply that still counts as speech.
const RESIDUAL_FLOOR = 0.004
// Leftover power below this share of the removed bleed is subtraction error.
const RESIDUAL_SHARE = 0.01
// Reference taps fitted on each side of the matched delay.
const TAP_SPREAD = 2

export class PlaybackReference {
  // 1.02 s of rendered reply: Bluetooth/output latency plus room delay can
  // exceed 512 ms, and bleed outside the window was never caught (every such
  // run in the Chromium rig false-barged).
  private history = new Float32Array(16384)
  private remaining = 0
  append(frame: Float32Array) {
    this.history.copyWithin(0, frame.length)
    this.history.set(frame, this.history.length - frame.length)
    this.remaining = frame.some(x => Math.abs(x) > 0.001) ? this.history.length : this.remaining - frame.length
  }
  // `stream` keeps the AEC mic and the raw tap on separate delay tracks.
  echo(mic: Float32Array, stream: 0 | 1 = 0) {
    return this.match(mic, stream) >= 0
  }
  // Removes the matched reply from the AEC mic in place. Zeroing the whole
  // frame on a match erased a quiet user talking over loud bleed, so subtract
  // a least-squares fit of the reference around the matched delay (a few taps
  // absorb resampler and room smear) and keep whatever independent voice is
  // left. Returns true only when the fit explains the frame (the leftover is
  // subtraction error): a quiet user over bleed still matched the reply in
  // ~27% of their frames in the Chromium rig, and those frames never counted
  // toward a barge. Leftover voice is sent and counts like any other speech.
  cancel(mic: Float32Array) {
    const offset = this.match(mic, 0)
    if (offset < 0) {
      return false
    }
    const h = this.history
    const first = Math.max(0, offset - TAP_SPREAD)
    const taps = Math.min(h.length - mic.length, offset + TAP_SPREAD) - first + 1
    // Normal equations [R | c] for the tap gains, rows of `taps + 1`.
    const m = this.normal.fill(0)
    const w = taps + 1
    let before = 0
    for (let i = 0; i < mic.length; i++) {
      const y = mic[i]!
      before += y * y
      for (let p = 0; p < taps; p++) {
        const x = h[first + p + i]!
        m[p * w + taps] += x * y
        for (let q = p; q < taps; q++) {
          m[p * w + q] += x * h[first + q + i]!
        }
      }
    }
    for (let p = 0; p < taps; p++) {
      // Light ridge keeps near-silent or narrowband references solvable.
      m[p * w + p] += 1e-6
      for (let q = 0; q < p; q++) {
        m[p * w + q] = m[q * w + p]!
      }
    }
    for (let c = 0; c < taps; c++) {
      for (let r = 0; r < taps; r++) {
        if (r !== c) {
          const f = m[r * w + c]! / m[c * w + c]!
          for (let k = c; k < w; k++) {
            m[r * w + k] -= f * m[c * w + k]!
          }
        }
      }
    }
    // Gains keep their sign: squared correlation accepts inverted playback.
    const gain = this.gain
    for (let p = 0; p < taps; p++) {
      gain[p] = m[p * w + taps]! / m[p * w + p]!
    }
    let left = 0
    for (let i = 0; i < mic.length; i++) {
      let y = mic[i]!
      for (let p = 0; p < taps; p++) {
        y -= gain[p]! * h[first + p + i]!
      }
      mic[i] = y
      left += y * y
    }
    const removed = Math.max(0, before - left)
    // Leftover below a voice floor, or small next to the bleed removed, is
    // uncancelled echo texture rather than words.
    if (Math.sqrt(left / mic.length) < RESIDUAL_FLOOR || left < RESIDUAL_SHARE * removed) {
      mic.fill(0)
      return true
    }
    return false
  }
  private normal = new Float64Array((2 * TAP_SPREAD + 1) * (2 * TAP_SPREAD + 2))
  private gain = new Float64Array(2 * TAP_SPREAD + 1)
  // History offset of the echoed reply, or -1 when the frame is not echo.
  private match(mic: Float32Array, stream: 0 | 1) {
    if (this.remaining <= 0) {
      return -1
    }
    let power = 0
    for (let i = 0; i < mic.length; i += 4) {
      power += mic[i]! ** 2
    }
    if (power < 1e-7) {
      return -1
    }
    // Searching 7680 delays with 128 points finds a chance match for most
    // independent voiced frames (measured 28-65% on real TTS double talk), and
    // a match zeroes the user's words. Echo comes back on a stable delay, so a
    // match must either be near-exact or repeat the previous frame's delay.
    // Scan every second delay (same cost as the old 512 ms window at step 1),
    // then refine around the peak so the score keeps single-sample precision.
    const h = this.history
    const top = h.length - mic.length
    const score = (offset: number) => {
      let cross = 0,
        energy = 0
      for (let i = 0; i < mic.length; i += 4) {
        const x = h[offset + i]!
        cross += x * mic[i]!
        energy += x * x
      }
      return energy > 0.00001 ? (cross * cross) / (power * energy) : 0
    }
    let best = 0,
      bestOffset = -1
    for (let offset = top; offset >= 0; offset -= 2) {
      const s = score(offset)
      if (s > best) {
        best = s
        bestOffset = offset
      }
    }
    if (bestOffset >= 0) {
      for (const offset of [bestOffset - 1, bestOffset + 1]) {
        if (offset >= 0 && offset <= top) {
          const s = score(offset)
          if (s > best) {
            best = s
            bestOffset = offset
          }
        }
      }
    }
    const bestLag = bestOffset < 0 ? -1 : h.length - bestOffset
    const last = this.lags[stream]
    const steady = last > 0 && Math.abs(bestLag - last) <= 8
    this.lags[stream] = best > 0.32 ? bestLag : 0
    return best > 0.85 || (steady && best > 0.5) ? bestOffset : -1
  }
  private lags: [number, number] = [0, 0]
}
