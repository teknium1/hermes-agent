// What the main process asked the preload to open. `data` is a loose token
// list ('private', 'speak', 'silent', e.g. 'private silent'). Anything that is
// not explicitly 'silent' keeps speech on, so an older main process that only
// sends '' / 'private' keeps echo cancellation and fast barge-in.
export type AudioOpen = { privateSeat: boolean; speak: boolean }

export function audioOpenMode(data: unknown): AudioOpen {
  const tokens = typeof data === 'string' ? data.toLowerCase().split(/[^a-z]+/) : []
  return { privateSeat: tokens.includes('private'), speak: !tokens.includes('silent') }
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
