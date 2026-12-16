import { type ChildProcessWithoutNullStreams, spawn } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { createInterface } from 'node:readline'

import { app, BrowserWindow, dialog, globalShortcut, ipcMain } from 'electron'

import { windwalkerLabels } from './windwalker-labels'

const ESCAPE = 'Control+Alt+Escape'
const ARG = '--hermes-live-hud'
export const LIVE_HUD_HEARTBEAT_MS = 2000
export const LIVE_HUD_TERM_MS = 4000
export const LIVE_HUD_KILL_MS = 2000
// Answers faster than a human can read the dialog are treated as injected input and denied.
export const LIVE_HUD_APPROVAL_MIN_MS = 1200
const APPROVAL_ID = /^[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}$/i

export type LiveHudPhase = 'starting' | 'live' | 'stopping' | 'idle' | 'error'
type Sender = Electron.IpcMainEvent | Electron.IpcMainInvokeEvent

// Fail closed: dev builds on Linux, explicitly opted into a declared private QA seat
// (HUD_QA=1 + HUD_QA_SEAT naming the X display we are actually on). No display is hard-coded.
export function liveHudEnabled(
  env: NodeJS.ProcessEnv = process.env,
  packaged = app.isPackaged,
  platform: NodeJS.Platform = process.platform
) {
  if (!packaged && !env.HUD_QA && env.HUD_WINDWALKER_DEV === '1' && env.HERMES_DESKTOP_PYTHON) {
    return (
      platform === 'win32' ||
      platform === 'darwin' ||
      (platform === 'linux' &&
        (env.WAYLAND_DISPLAY
          ? env.CUA_DRIVER_RS_ENABLE_WAYLAND === '1'
          : !!env.DISPLAY && env.XDG_SESSION_TYPE === 'x11'))
    )
  }
  return (
    !packaged &&
    platform === 'linux' &&
    (env.HUD_QA === '1' || env.HUD_QA?.startsWith('/') === true) &&
    !!env.HERMES_DESKTOP_PYTHON &&
    !!env.HUD_QA_SEAT &&
    !!env.DISPLAY &&
    env.DISPLAY === env.HUD_QA_SEAT &&
    !env.WAYLAND_DISPLAY
  )
}

// Renderer gate without a sync IPC round trip: preload reads process.argv.
export function liveHudArgs(): string[] {
  return liveHudEnabled() ? [ARG] : []
}

export const isApprovalId = (id: unknown): id is string => typeof id === 'string' && APPROVAL_ID.test(id)

export const LIVE_HUD_CONSENT_TITLE = 'Start Windwalker?'
export const LIVE_HUD_CONSENT_MESSAGE = 'Share your full screen and microphone with Google?'
export const LIVE_HUD_CONSENT_DETAIL =
  'Windwalker streams your full screen and microphone audio directly to Google (Gemini Live), authorised with ' +
  'a temporary token from Nous. Visible notifications are shared too. Windwalker can click and type across apps. Pause still uses Nous credits. Stop ends the session.'
export const LIVE_HUD_CONSENT_BUTTONS = ['Cancel', 'Share and start'] as const
export const LIVE_HUD_APPROVAL_TITLE = 'Windwalker wants to act'
export const LIVE_HUD_APPROVAL_MESSAGE = 'Allow this Windwalker operation?'
export const LIVE_HUD_APPROVAL_BUTTONS = ['Deny', 'Allow'] as const

export const consentDetail = (speak: boolean) =>
  `${LIVE_HUD_CONSENT_DETAIL}\n\nSpeak back: ${speak ? 'on' : 'off'}.\n\n` + 'Stop at any time with Ctrl+Alt+Esc.'

export function registerLiveHud(
  main: () => BrowserWindow | null,
  hud: () => BrowserWindow | null,
  root: string,
  home: string,
  local: (id: number) => boolean
) {
  const python = process.env.HERMES_DESKTOP_PYTHON
  if (!liveHudEnabled() || !python) {
    return // no handlers at all for packaged/web/unsupported hosts
  }
  const labels = windwalkerLabels()
  const state = { startedAt: 0, phase: 'idle' as LiveHudPhase, paused: false, speak: false, status: '', error: '' }
  type Run = {
    owner: Electron.WebContents
    audioId: string
    child?: ChildProcessWithoutNullStreams
    abort?: AbortController
    timers: ReturnType<typeof setTimeout>[]
    heartbeat?: ReturnType<typeof setInterval>
    approval?: AbortController
    confirmed?: boolean
    approving: boolean
    detach: () => void
    settle: (error?: Error) => void
  }
  let run: Run | undefined

  const windows = () => [main(), hud()].filter((w): w is BrowserWindow => !!w && !w.isDestroyed())
  const owned = (e: Sender) => e.senderFrame === e.sender.mainFrame && windows().some(w => w.webContents === e.sender)
  const trusted = (e: Sender) => owned(e) && local(e.sender.id)
  const send = (kind: string, text: string, to = windows().map(w => w.webContents)) => {
    for (const wc of to) {
      if (!wc.isDestroyed()) {
        wc.send('hermes:live-hud:event', { kind, text })
      }
    }
  }
  const snapshot = () => JSON.stringify(state)
  const set = (patch: Partial<typeof state>) => {
    Object.assign(state, patch)
    send('snapshot', snapshot())
  }
  const write = (target: Run | undefined, line: string) => {
    const child = target?.child
    if (target && run === target && child && child.stdin.writable && !child.stdin.destroyed) {
      child.stdin.write(line + '\n')
    }
  }

  const audio = (target: Run, kind: string, data = '') => {
    if (!target.owner.isDestroyed()) {
      target.owner.send('hermes:windwalker:audio', target.audioId, kind, data)
    }
  }

  const workerAudio = (current: Run, kind: string, text: unknown) => {
    if (kind === 'audio-open' && state.phase === 'starting') {
      audio(current, 'open', process.env.HUD_QA ? 'private' : '')
    }
    if (kind === 'audio-flush') {
      audio(current, 'flush')
    }
    if (
      kind === 'audio-play' &&
      state.phase === 'live' &&
      state.speak &&
      !state.paused &&
      !current.approving &&
      typeof text === 'string'
    ) {
      audio(current, 'play', text)
    }
  }
  // Single teardown per run; idempotent and scoped to that run.
  const finish = (target: Run, error = '') => {
    if (run !== target) {
      return
    }
    audio(target, 'close')
    run = undefined
    target.approval?.abort()
    target.abort?.abort()
    target.timers.forEach(clearTimeout)
    clearInterval(target.heartbeat)
    target.detach()
    globalShortcut.unregister(ESCAPE)
    labels.clear()
    const err = error || state.error
    target.settle(new Error(err || 'Windwalker stopped before connecting.'))
    set({ phase: err ? 'error' : 'idle', paused: false, error: err })
    send('stopped', '')
  }

  const stop = () => {
    const current = run
    if (!current || state.phase === 'stopping') {
      return
    }
    current.approval?.abort()
    audio(current, 'close')
    current.abort?.abort() // closes consent/approval dialogs; Stop is never blocked behind them
    labels.clear()
    if (!current.child) {
      finish(current) // still in consent: nothing spawned
      return
    }
    write(current, 'stop')
    set({ phase: 'stopping', paused: false })
    const child = current.child
    current.timers.push(
      setTimeout(() => {
        child.kill('SIGTERM')
        current.timers.push(setTimeout(() => child.kill('SIGKILL'), LIVE_HUD_KILL_MS))
      }, LIVE_HUD_TERM_MS)
    )
  }

  const approve = async (current: Run, id: string, summary: string) => {
    // One prompt at a time; a second request while one is open is denied outright.
    if (current.approving || state.paused || summary.length > 600) {
      write(current, `deny ${id}`)
      return
    }
    current.approving = true
    const approval = new AbortController()
    current.approval = approval
    const timeout = setTimeout(() => approval.abort(), 24000)
    labels.clear() // nothing model-placed may cover or mimic the prompt
    const opened = Date.now()
    let allowed = false
    try {
      const { response } = await dialog.showMessageBox({
        type: 'warning',
        title: LIVE_HUD_APPROVAL_TITLE,
        message: LIVE_HUD_APPROVAL_MESSAGE,
        detail: summary
          .split('\n')
          .map(line => line.replace(/[\p{Cc}\p{Cf}]/gu, ' '))
          .join('\n'),
        buttons: [...LIVE_HUD_APPROVAL_BUTTONS],
        defaultId: 0,
        cancelId: 0,
        noLink: true,
        signal: approval.signal
      })
      allowed = response === 1 && Date.now() - opened >= LIVE_HUD_APPROVAL_MIN_MS
    } catch {
      /* aborted by Stop */
    }
    clearTimeout(timeout)
    current.approval = undefined
    current.approving = false
    if (state.phase === 'live' && !state.paused) {
      write(current, `${allowed ? 'approve' : 'deny'} ${id}`)
    }
  }

  function updateWorkerState(current: Run, kind: string, text: string) {
    if (kind === 'ready') {
      if (state.phase !== 'starting') {
        return
      }
      set({ phase: 'live', startedAt: state.startedAt || Date.now(), status: text })
      current.settle()
    } else if (kind === 'status') {
      if (text.startsWith('Paused')) {
        labels.clear()
      }
      set({ status: text, paused: text.startsWith('Paused') ? true : text === 'Listening' ? false : state.paused })
    } else if (kind === 'error') {
      labels.clear()
      set({ error: text })
      current.settle(new Error(text))
    } else if (kind === 'closed') {
      current.confirmed = true
      set({ status: text || 'Closed' })
    }
    send(kind, text)
  }

  ipcMain.on('hermes:live-hud:subscribe', e => {
    if (owned(e)) {
      send('snapshot', snapshot(), [e.sender])
    }
  })

  ipcMain.handle('hermes:live-hud:start', async (e, speak: unknown = false) => {
    if (!trusted(e)) {
      throw new Error('Live HUD unavailable')
    }
    if (run) {
      throw new Error(state.phase === 'stopping' ? 'Windwalker is still stopping.' : 'Windwalker is already running.')
    }
    if (!globalShortcut.register(ESCAPE, stop)) {
      throw new Error('Ctrl+Alt+Esc is unavailable. Free the shortcut before starting Windwalker.')
    }
    const wantSpeak = speak === true
    let settle: (error?: Error) => void = () => {}
    const done = new Promise<void>((resolve, reject) => {
      settle = error => (error ? reject(error) : resolve())
    })
    done.catch(() => {})
    const owner = BrowserWindow.fromWebContents(e.sender)
    const overlay = hud()
    const watched = [...new Set([overlay ?? owner])].filter((w): w is BrowserWindow => !!w && !w.isDestroyed())
    const current: Run = {
      owner: e.sender,
      audioId: randomUUID(),
      abort: new AbortController(),
      timers: [],
      approving: false,
      detach: () => {},
      settle: error => {
        settle(error)
        settle = () => {}
      }
    }
    run = current
    const end = () => {
      if (run === current) {
        stop()
      }
    }
    const gone = () => {
      if (run === current) {
        stop()
      }
    }
    e.sender.once('did-start-loading', gone)
    e.sender.once('destroyed', gone)
    e.sender.once('render-process-gone', gone)
    for (const w of watched) {
      w.once('closed', end)
      w.once('hide', end)
    }
    current.detach = () => {
      if (!e.sender.isDestroyed()) {
        e.sender.removeListener('did-start-loading', gone)
        e.sender.removeListener('destroyed', gone)
        e.sender.removeListener('render-process-gone', gone)
      }
      for (const w of watched) {
        if (!w.isDestroyed()) {
          w.removeListener('closed', end)
          w.removeListener('hide', end)
        }
      }
    }
    set({ startedAt: 0, phase: 'starting', paused: false, speak: wantSpeak, status: 'Waiting for consent', error: '' })

    // Native consent is authoritative, asked on every launch, deliberately unparented.
    let consent = 0
    try {
      consent = (
        await dialog.showMessageBox({
          type: 'question',
          title: LIVE_HUD_CONSENT_TITLE,
          message: LIVE_HUD_CONSENT_MESSAGE,
          detail: consentDetail(wantSpeak),
          buttons: [...LIVE_HUD_CONSENT_BUTTONS],
          defaultId: 0,
          cancelId: 0,
          noLink: true,
          signal: current.abort?.signal
        })
      ).response
    } catch {
      consent = 0
    } finally {
      // GTK must not receive a second close for an already dismissed prompt.
      current.abort = undefined
    }
    if (run === current && !overlay && hud() && hud() !== owner) {
      owner?.removeListener('hide', end)
      const late = hud()!
      watched.push(late)
      late.once('closed', end)
      late.once('hide', end)
    }
    if (run !== current || consent !== 1 || !trusted(e)) {
      finish(current)
      throw new Error('Windwalker was not started.')
    }

    let child: ChildProcessWithoutNullStreams
    try {
      child = spawn(python, ['-u', '-m', 'apps.desktop.scripts.live_hud', '--desktop'], {
        cwd: root,
        env: {
          ...process.env,
          HERMES_HOME: process.env.HUD_QA ? process.env.HUD_AUTH_HOME || home : home,
          HUD_SPEAK: wantSpeak ? '1' : '0',
          HUD_OWNER_PID: String(process.pid)
        },
        stdio: 'pipe',
        windowsHide: true
      })
    } catch (error) {
      finish(current, 'Windwalker could not start.')
      throw error
    }
    current.child = child
    set({ status: 'Connecting', startedAt: Date.now() })
    child.stdin.on('error', () => {})
    child.stderr.pipe(process.stderr, { end: false })
    // Independent of stdout traffic: the worker exits if this stops arriving.
    current.heartbeat = setInterval(() => write(current, 'heartbeat'), LIVE_HUD_HEARTBEAT_MS)
    child.once('error', () => finish(current, 'Windwalker could not start.'))
    child.once('exit', code => {
      const asked = state.phase === 'stopping'
      if (asked && code === null && state.startedAt && !current.confirmed) {
        finish(current, 'Live session close not confirmed · check usage')
        return
      }
      finish(
        current,
        code === 42
          ? 'Live HUD requires a verified paid Nous Portal subscription.'
          : code && !asked
            ? 'Live HUD could not start or lost its connection.'
            : ''
      )
    })
    createInterface({ input: child.stdout }).on('line', line => {
      if (run !== current) {
        return
      }
      let msg: { kind?: unknown; text?: unknown; id?: unknown; x?: unknown; y?: unknown }
      try {
        msg = JSON.parse(line)
      } catch {
        return // non-protocol driver output
      }
      if (!msg || typeof msg !== 'object') {
        return
      }
      const { kind, text } = msg
      if (typeof kind !== 'string') {
        return
      }
      if (kind.startsWith('audio-')) {
        workerAudio(current, kind, text)
        return
      }
      if (kind === 'cancel-approval') {
        current.approval?.abort()
        return
      }
      if (kind === 'clear') {
        labels.clear()
        write(current, 'cleared')
        return
      }
      if (kind === 'label') {
        if (state.phase === 'live' && !state.paused && !current.approving && typeof text === 'string') {
          labels.show(Number(msg.x), Number(msg.y), text)
        }
        return
      }
      if (kind === 'approve') {
        if (!isApprovalId(msg.id)) {
          return
        }
        if (typeof text !== 'string' || state.phase !== 'live') {
          write(current, `deny ${msg.id}`)
          return
        }
        void approve(current, msg.id, text)
        return
      }
      if (typeof text !== 'string') {
        return
      }
      updateWorkerState(current, kind, text)
    })
    return done
  })

  ipcMain.on('hermes:windwalker:audio', (e, id, kind, data) => {
    const current = run
    if (
      !current?.child ||
      current.audioId !== id ||
      e.sender !== current.owner ||
      !owned(e) ||
      state.phase === 'stopping'
    ) {
      return
    }
    if (kind === 'failed') {
      set({ error: 'Microphone unavailable · check permissions and echo cancellation' })
      stop()
    } else if (kind === 'barge' && !state.paused && !current.approving) {
      write(current, 'barge')
    } else if (
      kind === 'mic' &&
      typeof data === 'string' &&
      /^[A-Za-z0-9+/]{1366}==$/.test(data) &&
      !current.child.stdin.writableNeedDrain
    ) {
      write(current, `mic ${data}`)
    }
  })
  ipcMain.on('hermes:live-hud:stop', e => {
    if (owned(e)) {
      stop()
    }
  })
  ipcMain.on('hermes:live-hud:pause', (e, value) => {
    const current = run
    if (owned(e) && current?.child && state.phase === 'live' && state.paused !== (value === true)) {
      const paused = value === true
      if (paused) {
        current.approval?.abort()
        labels.clear()
      }
      audio(current, paused ? 'pause' : 'resume')
      write(current, paused ? 'pause' : 'resume')
      set({ paused })
    }
  })
  app.on('before-quit', stop)
}
