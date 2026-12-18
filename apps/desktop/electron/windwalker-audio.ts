// Runs in the isolated preload only. No page API for PCM or session ids.
// Windwalker is voice in, text out: this captures the microphone and has no
// playback path at all, so no reply can ever be heard (reconnects included).
import { ipcRenderer } from 'electron'

const channel = 'hermes:windwalker:audio'

type Send = (id: string, kind: string, data?: string) => void

/** `open` payload: QA runs pass `private` so capture never falls through to a physical microphone. */
export const privateSeat = (data: unknown) =>
  typeof data === 'string' && data.toLowerCase().split(/[^a-z]+/).includes('private')

const stopAll = (stream?: MediaStream) => stream?.getTracks().forEach(t => t.stop())

class Capture {
  private closed = false
  private stream?: MediaStream
  private ctx?: AudioContext
  private input?: ScriptProcessorNode
  private nodes: AudioNode[] = []
  private paused = false
  constructor(
    readonly id: string,
    private readonly send: Send
  ) {}

  async open(qa: boolean) {
    const devices = qa ? await navigator.mediaDevices.enumerateDevices() : []
    const mic = devices.find(d => d.kind === 'audioinput' && d.label.includes('VirtualMic'))
    if (qa && !mic) {
      throw new Error('Missing private mic')
    }
    if (this.closed) {
      return
    }
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        ...(mic ? { deviceId: { exact: mic.deviceId } } : {}),
        channelCount: 1,
        // Nothing is ever played, so there is no echo to cancel.
        echoCancellation: false,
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
    track.onended = () => this.fail()
    const ctx = (this.ctx = new AudioContext({ sampleRate: 16000, latencyHint: 'interactive' }))
    const source = ctx.createMediaStreamSource(stream)
    // 32 ms PCM packets. The processor's output is silence; it only keeps the graph pulling.
    const input = (this.input = ctx.createScriptProcessor(512, 1, 1))
    input.onaudioprocess = e => this.capture(e.inputBuffer.getChannelData(0))
    source.connect(input)
    input.connect(ctx.destination)
    this.nodes.push(source)
    await ctx.resume()
  }

  private capture(samples: Float32Array) {
    if (this.closed || !this.ctx) {
      return
    }
    const pcm = new Int16Array(samples.length)
    if (!this.paused) {
      for (let i = 0; i < samples.length; i++) {
        pcm[i] = Math.max(-32768, Math.min(32767, Math.round((samples[i] ?? 0) * 32768)))
      }
    }
    this.send(this.id, 'mic', btoa(String.fromCharCode(...new Uint8Array(pcm.buffer))))
  }

  pause(value: boolean) {
    this.paused = value
    for (const t of this.stream?.getTracks() ?? []) {
      t.enabled = !value
    }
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
    for (const t of this.stream?.getTracks() ?? []) {
      t.onended = null
      t.stop()
    }
    if (this.input) {
      this.input.onaudioprocess = null
      this.input.disconnect()
    }
    this.nodes.forEach(n => n.disconnect())
    this.nodes = []
    this.stream = undefined
    const ctx = this.ctx
    this.ctx = undefined
    if (ctx && ctx.state !== 'closed') {
      void ctx.close().catch(() => {})
    }
  }
}

// One live session per window. A new `open` replaces (and tears down) the old.
// Any other kind (a stale `play` from an older main process included) is ignored.
export function createWindwalkerAudio(send: Send) {
  let active: Capture | undefined
  const handle = (id: string, kind: string, data: unknown) => {
    if (kind === 'open') {
      active?.close()
      const session = (active = new Capture(id, send))
      void session.open(privateSeat(data)).catch(() => session.fail())
      return
    }
    if (!active || active.id !== id) {
      return
    }
    switch (kind) {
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
