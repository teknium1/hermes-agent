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
  // frame on a match erased a quiet user talking over loud bleed (60-74% of
  // their frames in the Chromium rig), so subtract the best-fit reference at
  // the matched delay and keep whatever independent voice is left. Returns
  // true when the frame matched the reply, so callers never treat it as a
  // local barge (subtraction across resamplers leaves a few % of the bleed).
  cancel(mic: Float32Array) {
    const offset = this.match(mic, 0)
    if (offset < 0) {
      return false
    }
    const h = this.history
    let cross = 0,
      energy = 0
    for (let i = 0; i < mic.length; i++) {
      cross += h[offset + i]! * mic[i]!
      energy += h[offset + i]! ** 2
    }
    // Squared correlation accepts inverted playback, so the fitted gain must keep its sign.
    const gain = energy > 0 ? cross / energy : 0
    const removed = gain * gain * energy
    let left = 0
    for (let i = 0; i < mic.length; i++) {
      mic[i] = mic[i]! - gain * h[offset + i]!
      left += mic[i]! ** 2
    }
    // Leftover below a voice floor, or small next to the bleed removed, is
    // uncancelled echo texture rather than words.
    if (Math.sqrt(left / mic.length) < RESIDUAL_FLOOR || left < RESIDUAL_SHARE * removed) {
      mic.fill(0)
    }
    return true
  }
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
