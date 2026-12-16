// Runs in the isolated preload only. No page API for PCM or session ids.
import { ipcRenderer } from 'electron'

import { PlaybackReference } from './windwalker-echo'

const channel = 'hermes:windwalker:audio'

class Duplex {
  private closed = false
  private stream?: MediaStream
  private detector?: MediaStream
  private ctx?: AudioContext
  private input?: ScriptProcessorNode
  private reference = new PlaybackReference()
  private merger?: ChannelMergerNode
  private sources = new Set<AudioBufferSourceNode>()
  private until = 0
  private loud = 0
  private floor = 0.002
  private paused = false
  constructor(readonly id: string) {}

  async open(privateSeat: boolean) {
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
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true
      }
    })
    if (this.closed) {
      stream.getTracks().forEach(t => t.stop())
      return
    }
    this.stream = stream
    const track = stream.getAudioTracks()[0]
    if (!track?.getSettings().echoCancellation) {
      throw new Error('Echo cancellation unavailable')
    }
    track.onended = () => this.fail()
    // AEC may attenuate the first word of double talk. Use an optional tap on
    // the SAME device for fast local interruption only. Never send its samples.
    const deviceId = track.getSettings().deviceId
    if (deviceId) {
      const tap = await navigator.mediaDevices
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
      if (this.closed) {
        tap?.getTracks().forEach(t => t.stop())
        return
      }
      this.detector = tap
    }
    const ctx = (this.ctx = new AudioContext({ sampleRate: 16000, latencyHint: 'interactive' }))
    const source = ctx.createMediaStreamSource(stream)
    // 32 ms PCM packets. Output stays silent; Web Audio renders replies on the same device.
    const input = (this.input = ctx.createScriptProcessor(512, 3, 1))
    const merger = (this.merger = ctx.createChannelMerger(3))
    input.onaudioprocess = e => {
      this.reference.append(e.inputBuffer.getChannelData(1))
      const mic = e.inputBuffer.getChannelData(0)
      if (this.reference.echo(mic)) {
        mic.fill(0)
      }
      const tap = e.inputBuffer.getChannelData(2)
      const near = this.detector && ctx.currentTime < this.until && !this.reference.echo(tap) ? tap : undefined
      this.capture(mic, near)
    }
    if (this.detector) {
      ctx.createMediaStreamSource(this.detector).connect(merger, 0, 2)
    }
    source.connect(merger, 0, 0)
    merger.connect(input)
    input.connect(ctx.destination)
    await ctx.resume()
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
      ipcRenderer.send(channel, this.id, 'barge')
    }
    ipcRenderer.send(channel, this.id, 'mic', btoa(String.fromCharCode(...new Uint8Array(pcm.buffer))))
  }

  play(data: string) {
    const ctx = this.ctx
    if (!ctx || this.closed || this.paused) {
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
      source.stop()
      source.disconnect()
    }
    this.sources.clear()
  }
  fail() {
    if (!this.closed) {
      ipcRenderer.send(channel, this.id, 'failed')
    }
    this.close()
  }
  close() {
    if (this.closed) {
      return
    }
    this.closed = true
    this.flush()
    this.stream?.getTracks().forEach(t => t.stop())
    this.detector?.getTracks().forEach(t => t.stop())
    if (this.input) {
      this.input.onaudioprocess = null
      this.input.disconnect()
    }
    void this.ctx?.close().catch(() => {})
  }
}

export function installWindwalkerAudio() {
  let active: Duplex | undefined
  ipcRenderer.on(channel, (_event, id: string, kind: string, data: string) => {
    if (kind === 'open') {
      active?.close()
      const session = (active = new Duplex(id))
      void session.open(data === 'private').catch(() => session.fail())
      return
    }
    if (!active || active.id !== id) {
      return
    }
    switch (kind) {
      case 'play':
        active.play(data)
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
  })
  window.addEventListener('pagehide', () => active?.close())
}
