// Runs in the isolated preload only. No page API for PCM or session ids.
import { ipcRenderer } from 'electron'

import { type AudioOpen, audioOpenMode, PlaybackReference } from './windwalker-echo'

const channel = 'hermes:windwalker:audio'
// The raw barge-in tap is optional; never let a stuck second capture request
// hold up (or outlive) the session.
const TAP_TIMEOUT_MS = 1500

type Send = (id: string, kind: string, data?: string) => void

const stopAll = (stream?: MediaStream) => stream?.getTracks().forEach(t => t.stop())

class Duplex {
  private closed = false
  private stream?: MediaStream
  private detector?: MediaStream
  private ctx?: AudioContext
  private input?: ScriptProcessorNode
  private reference = new PlaybackReference()
  private merger?: ChannelMergerNode
  private nodes: AudioNode[] = []
  private sources = new Set<AudioBufferSourceNode>()
  private until = 0
  private loud = 0
  private floor = 0.002
  private paused = false
  private speak = true
  constructor(
    readonly id: string,
    private readonly send: Send
  ) {}

  async open({ privateSeat, speak }: AudioOpen) {
    this.speak = speak
    // QA must never fall through to a physical microphone.
    const devices = privateSeat ? await navigator.mediaDevices.enumerateDevices() : []
    const mic = devices.find(d => d.kind === 'audioinput' && d.label.includes('VirtualMic'))
    if (privateSeat && !mic) {
      throw new Error('Missing private mic')
    }
    if (this.closed) {
      return
    }
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        ...(mic ? { deviceId: { exact: mic.deviceId } } : {}),
        channelCount: 1,
        // Echo cancellation only matters when replies play out loud.
        echoCancellation: speak,
        noiseSuppression: true,
        autoGainControl: true
      }
    })
    if (this.closed) {
      stopAll(stream)
      return
    }
    this.stream = stream
    const track = stream.getAudioTracks()[0]
    if (!track) {
      throw new Error('No microphone track')
    }
    // Without AEC a spoken reply would be heard as the user. Silent sessions
    // never play audio, so they do not need it.
    if (speak && !track.getSettings().echoCancellation) {
      throw new Error('Echo cancellation unavailable')
    }
    track.onended = () => this.fail()
    if (speak) {
      await this.openTap(track.getSettings().deviceId)
      if (this.closed) {
        return
      }
    }
    const ctx = (this.ctx = new AudioContext({ sampleRate: 16000, latencyHint: 'interactive' }))
    const source = ctx.createMediaStreamSource(stream)
    // 32 ms PCM packets. Output stays silent; Web Audio renders replies on the same device.
    // Channels: 0 = AEC mic, 1 = rendered reply (reference), 2 = raw tap.
    const input = (this.input = ctx.createScriptProcessor(512, 3, 1))
    const merger = (this.merger = ctx.createChannelMerger(3))
    input.onaudioprocess = e => {
      const mic = e.inputBuffer.getChannelData(0)
      if (!this.speak) {
        this.capture(mic)
        return
      }
      this.reference.append(e.inputBuffer.getChannelData(1))
      if (this.reference.echo(mic)) {
        mic.fill(0)
      }
      const tap = e.inputBuffer.getChannelData(2)
      const near = this.detector && ctx.currentTime < this.until && !this.reference.echo(tap) ? tap : undefined
      this.capture(mic, near)
    }
    if (this.detector) {
      const tapSource = ctx.createMediaStreamSource(this.detector)
      tapSource.connect(merger, 0, 2)
      this.nodes.push(tapSource)
    }
    source.connect(merger, 0, 0)
    merger.connect(input)
    input.connect(ctx.destination)
    this.nodes.push(source, merger)
    await ctx.resume()
  }

  // AEC may attenuate the first word of double talk. Use an optional tap on
  // the SAME device for fast local interruption only. Never send its samples.
  private async openTap(deviceId?: string) {
    if (!deviceId) {
      return
    }
    let timer: number | undefined
    const request = navigator.mediaDevices
      .getUserMedia({
        audio: {
          deviceId: { exact: deviceId },
          channelCount: 1,
          echoCancellation: false,
          autoGainControl: false,
          noiseSuppression: false
        }
      })
      .catch(() => undefined)
    const timeout = new Promise<undefined>(resolve => {
      timer = window.setTimeout(resolve, TAP_TIMEOUT_MS)
    })
    const tap = await Promise.race([request, timeout])
    clearTimeout(timer)
    if (!tap) {
      // A late grant after the timeout must not leave a live capture behind.
      void request.then(stopAll)
      return
    }
    if (this.closed) {
      stopAll(tap)
      return
    }
    this.detector = tap
    // Losing the tap only slows barge-in; the AEC mic still carries speech.
    for (const t of tap.getAudioTracks()) {
      t.onended = () => {
        if (this.detector === tap) {
          this.detector = undefined
        }
      }
    }
  }

  private capture(samples: Float32Array, near?: Float32Array) {
    if (this.closed || !this.ctx) {
      return
    }
    const pcm = new Int16Array(samples.length)
    let power = 0,
      localPower = 0
    if (!this.paused) {
      for (let i = 0; i < samples.length; i++) {
        const v = samples[i] ?? 0
        power += v * v
        localPower += (near?.[i] ?? 0) ** 2
        pcm[i] = Math.max(-32768, Math.min(32767, Math.round(v * 32768)))
      }
    }
    const level = Math.sqrt(power / samples.length)
    const playing = this.ctx.currentTime < this.until
    if (!playing && level < 0.015) {
      this.floor = 0.95 * this.floor + 0.05 * level
    }
    // Silence queued speech locally, without waiting for a round trip. The
    // original audio (including the first syllable) already went to Live.
    const strong = Math.sqrt(localPower / samples.length) > Math.max(0.025, this.floor * 6)
    this.loud = playing && (strong || level > Math.max(0.016, this.floor * 4)) ? this.loud + (strong ? 2 : 1) : 0
    if (this.loud >= 4) {
      this.flush()
      this.send(this.id, 'barge')
    }
    this.send(this.id, 'mic', btoa(String.fromCharCode(...new Uint8Array(pcm.buffer))))
  }

  play(data: string) {
    const ctx = this.ctx
    if (!ctx || this.closed || this.paused || !this.speak) {
      return
    }
    const pcm = new Int16Array(Uint8Array.from(atob(data), x => x.charCodeAt(0)).buffer)
    if (!pcm.length) {
      return
    }
    const buffer = ctx.createBuffer(1, pcm.length, 24000)
    const dest = buffer.getChannelData(0)
    for (let i = 0; i < pcm.length; i++) {
      dest[i] = (pcm[i] ?? 0) / 32768
    }
    const source = ctx.createBufferSource()
    source.buffer = buffer
    source.connect(ctx.destination)
    if (this.merger) {
      source.connect(this.merger, 0, 1)
    }
    this.sources.add(source)
    source.onended = () => {
      this.sources.delete(source)
      source.disconnect()
    }
    const at = Math.max(this.until, ctx.currentTime)
    source.start(at)
    this.until = at + buffer.duration
  }

  pause(value: boolean) {
    this.paused = value
    if (value) {
      this.flush()
    }
    for (const t of [...(this.stream?.getTracks() ?? []), ...(this.detector?.getTracks() ?? [])]) {
      t.enabled = !value
    }
  }
  flush() {
    this.until = 0
    this.loud = 0
    for (const source of this.sources) {
      source.onended = null
      try {
        source.stop()
      } catch {
        // already stopped
      }
      source.disconnect()
    }
    this.sources.clear()
  }
  fail() {
    if (!this.closed) {
      this.send(this.id, 'failed')
    }
    this.close()
  }
  close() {
    if (this.closed) {
      return
    }
    this.closed = true
    this.flush()
    for (const t of [...(this.stream?.getTracks() ?? []), ...(this.detector?.getTracks() ?? [])]) {
      t.onended = null
      t.stop()
    }
    if (this.input) {
      this.input.onaudioprocess = null
      this.input.disconnect()
    }
    this.nodes.forEach(n => n.disconnect())
    this.nodes = []
    this.stream = this.detector = undefined
    const ctx = this.ctx
    this.ctx = undefined
    if (ctx && ctx.state !== 'closed') {
      void ctx.close().catch(() => {})
    }
  }
}

// One live session per window. A new `open` replaces (and tears down) the old.
export function createWindwalkerAudio(send: Send) {
  let active: Duplex | undefined
  const handle = (id: string, kind: string, data: unknown) => {
    if (kind === 'open') {
      active?.close()
      const session = (active = new Duplex(id, send))
      void session.open(audioOpenMode(data)).catch(() => session.fail())
      return
    }
    if (!active || active.id !== id) {
      return
    }
    switch (kind) {
      case 'play':
        if (typeof data === 'string') {
          active.play(data)
        }
        break
      case 'flush':
        active.flush()
        break
      case 'pause':
        active.pause(true)
        break
      case 'resume':
        active.pause(false)
        break
      case 'close':
        active.close()
        active = undefined
        break
    }
  }
  const close = () => {
    active?.close()
    active = undefined
  }
  return { handle, close }
}

export function installWindwalkerAudio() {
  const audio = createWindwalkerAudio((id, kind, data) =>
    data === undefined ? ipcRenderer.send(channel, id, kind) : ipcRenderer.send(channel, id, kind, data)
  )
  ipcRenderer.on(channel, (_event, id: string, kind: string, data: unknown) => audio.handle(id, kind, data))
  window.addEventListener('pagehide', audio.close)
}
