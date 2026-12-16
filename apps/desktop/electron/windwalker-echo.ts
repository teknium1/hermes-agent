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
export class PlaybackReference {
  private history = new Float32Array(8192)
  private remaining = 0
  append(frame: Float32Array) {
    this.history.copyWithin(0, frame.length)
    this.history.set(frame, this.history.length - frame.length)
    this.remaining = frame.some(x => Math.abs(x) > 0.001) ? this.history.length : this.remaining - frame.length
  }
  echo(mic: Float32Array) {
    if (this.remaining <= 0) {
      return false
    }
    let power = 0
    for (let i = 0; i < mic.length; i += 4) {
      power += mic[i]! ** 2
    }
    if (power < 1e-7) {
      return false
    }
    const h = this.history
    for (let offset = h.length - mic.length; offset >= 0; offset--) {
      let cross = 0,
        energy = 0
      for (let i = 0; i < mic.length; i += 4) {
        const x = h[offset + i]!
        cross += x * mic[i]!
        energy += x * x
      }
      if (energy > 0.00001 && cross * cross > 0.32 * power * energy) {
        return true
      }
    }
    return false
  }
}
