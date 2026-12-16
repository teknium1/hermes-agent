import { type ChildProcessWithoutNullStreams, spawn } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import path from 'node:path'
import { createInterface } from 'node:readline'

import { app, BrowserWindow, dialog, globalShortcut, ipcMain, powerMonitor } from 'electron'

import { windwalkerLabels } from './windwalker-labels'

const ESCAPE = 'Control+Alt+Escape'
const ARG = '--hermes-live-hud'
const WORKER_FILE = ['apps', 'desktop', 'scripts', 'live_hud.py']
export const LIVE_HUD_HEARTBEAT_MS = 2000
// Stop lets the worker settle the gateway session (12 s HTTP timeout) before SIGTERM.
export const LIVE_HUD_TERM_MS = 15000
export const LIVE_HUD_KILL_MS = 2000
// Answers faster than a human can read the dialog are treated as injected input and denied.
export const LIVE_HUD_APPROVAL_MIN_MS = 1200
const APPROVAL_ID = /^[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}$/i

export type LiveHudPhase = 'starting' | 'live' | 'stopping' | 'idle' | 'error'
type Sender = Electron.IpcMainEvent | Electron.IpcMainInvokeEvent

declare const __HERMES_WINDWALKER_INTERNAL__: boolean | undefined

// Baked at bundle time (HERMES_DESKTOP_WINDWALKER_INTERNAL=1); no runtime env can turn it on.
export const WINDWALKER_INTERNAL_BUILD =
  typeof __HERMES_WINDWALKER_INTERNAL__ !== 'undefined' && __HERMES_WINDWALKER_INTERNAL__ === true

const supportedSeat = (env: NodeJS.ProcessEnv, platform: NodeJS.Platform) =>
  platform === 'win32' ||
  platform === 'darwin' ||
  (platform === 'linux' &&
    (env.WAYLAND_DISPLAY ? env.CUA_DRIVER_RS_ENABLE_WAYLAND === '1' : !!env.DISPLAY && env.XDG_SESSION_TYPE === 'x11'))

// Fail closed: internal packaged builds (flag baked into the bundle), dev builds explicitly
// opted in, or a declared private QA seat (HUD_QA=1 + HUD_QA_SEAT naming the X display we
// are actually on). No display is hard-coded. Entitlement is checked again by the worker.
export function liveHudEnabled(
  env: NodeJS.ProcessEnv = process.env,
  packaged = app.isPackaged,
  platform: NodeJS.Platform = process.platform,
  internal = WINDWALKER_INTERNAL_BUILD
) {
  if (packaged) {
    return internal && !env.HUD_QA && supportedSeat(env, platform)
  }
  if (!env.HUD_QA && env.HUD_WINDWALKER_DEV === '1' && env.HERMES_DESKTOP_PYTHON) {
    return supportedSeat(env, platform)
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
  'a temporary token from Nous. Visible notifications are shared too. Windwalker can click and type across apps.\n\n' +
  'Billing: $0.023 per minute from your Nous subscription, 1 minute minimum per billing window, including early renewals. The session auto-renews for up to ' +
  '2 hours. Pause keeps billing but does not auto-renew while paused. Stop ends the session.'
export const LIVE_HUD_CONSENT_BUTTONS = ['Cancel', 'Share and start'] as const
export const LIVE_HUD_APPROVAL_TITLE = 'Windwalker wants to act'
export const LIVE_HUD_APPROVAL_MESSAGE = 'Allow this Windwalker operation?'
export const LIVE_HUD_APPROVAL_BUTTONS = ['Deny', 'Allow'] as const

export const consentDetail = (speak: boolean) =>
  `${LIVE_HUD_CONSENT_DETAIL}\n\nSpeak back: ${speak ? 'on' : 'off'}.\n\n` + 'Stop at any time with Ctrl+Alt+Esc.'

const RENDERER_EXITS = ['destroyed', 'render-process-gone'] as const
const WINDOW_EXITS = ['closed', 'hide'] as const

// A rail launch creates the always-on-top HUD before it has painted. Wait for
// reveal before attaching navigation guards or its initial load cancels Start.
async function revealForConsent(overlay: BrowserWindow | null) {
  if (!overlay || overlay.isVisible()) {
    return
  }
  await new Promise<void>((resolve, reject) => {
    const ready = () => finish(true)
    const failed = () => finish(false)
    const timer = setTimeout(failed, 15000)
    function finish(ok: boolean) {
      clearTimeout(timer)
      overlay?.removeListener('show', ready)
      overlay?.removeListener('closed', failed)
      if (ok) {
        resolve()
      } else {
        reject(new Error('Reopen the HUD and try again.'))
      }
    }
    overlay.once('show', ready)
    overlay.once('closed', failed)
  })
}

function promptAboveHud(overlay: BrowserWindow | null, options: Electron.MessageBoxOptions) {
  return overlay && !overlay.isDestroyed() ? dialog.showMessageBox(overlay, options) : dialog.showMessageBox(options)
}

// Navigation, crash or teardown of the owner or overlay renderer, or the overlay window
// closing/hiding, stops the run. Nothing restarts it. Returns the detach.
function guard(sender: Electron.WebContents, watched: BrowserWindow[], gone: () => void, end: () => void) {
  const renderers = [...new Set([sender, ...watched.map(w => w.webContents)])]
  const navigate = (event: { isMainFrame: boolean; isSameDocument: boolean }) => {
    if (event.isMainFrame && !event.isSameDocument) {
      gone()
    }
  }
  renderers.forEach(wc => wc.on('did-start-navigation', navigate))
  renderers.forEach(wc => RENDERER_EXITS.forEach(name => wc.once(name as 'destroyed', gone)))
  watched.forEach(w => WINDOW_EXITS.forEach(name => w.once(name as 'closed', end)))
  return () => {
    renderers.filter(wc => !wc.isDestroyed()).forEach(wc => wc.removeListener('did-start-navigation', navigate))
    renderers
      .filter(wc => !wc.isDestroyed())
      .forEach(wc => RENDERER_EXITS.forEach(name => wc.removeListener(name as 'destroyed', gone)))
    watched
      .filter(w => !w.isDestroyed())
      .forEach(w => WINDOW_EXITS.forEach(name => w.removeListener(name as 'closed', end)))
  }
}

/** Interpreter + import root that runs `apps.desktop.scripts.live_hud`, or null when absent. */
export type LiveHudRuntime = { python: string; root: string; env: NodeJS.ProcessEnv }

type BackendShape = {
  kind: string
  command: string | null
  args: string[]
  env: NodeJS.ProcessEnv
  bootstrap: boolean
  root?: string
  ticketCommand?: string
  ticketEnv?: NodeJS.ProcessEnv
}

/**
 * Packaged worker runtime = the local backend's own interpreter and import closure:
 * the bundled payload python (ticketCommand + PYTHONPATH), or a source install's python.
 * Null when the install has no runnable worker module (public payloads omit it).
 */
export function liveHudRuntimeFrom(backend: BackendShape, exists: (file: string) => boolean): LiveHudRuntime | null {
  const sourcePython = backend.kind === 'python' && backend.args[0] === '-m' && backend.args[1] === 'hermes_cli.main'
  const python = backend.ticketCommand ?? (sourcePython ? backend.command : null)
  if (backend.bootstrap || !python || !backend.root || !exists(path.join(backend.root, ...WORKER_FILE))) {
    return null
  }
  return { python, root: backend.root, env: { ...backend.env, ...backend.ticketEnv } }
}

export function registerLiveHud(
  main: () => BrowserWindow | null,
  hud: () => BrowserWindow | null,
  root: string,
  home: string,
  local: (id: number) => boolean,
  packagedRuntime: () => Promise<LiveHudRuntime | null> = async () => null
) {
  const devPython = process.env.HERMES_DESKTOP_PYTHON
  const packaged = app.isPackaged
  if (!liveHudEnabled() || (!packaged && !devPython)) {
    return // no handlers at all for public/web/unsupported hosts
  }
  const resolveRuntime = async (): Promise<LiveHudRuntime | null> =>
    packaged ? packagedRuntime().catch(() => null) : { python: devPython!, root, env: {} }
  const labels = windwalkerLabels()
  const state = {
    minimumSeconds: 60,
    startedAt: 0,
    phase: 'idle' as LiveHudPhase,
    paused: false,
    speak: false,
    status: '',
    error: ''
  }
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
      const { response } = await promptAboveHud(hud(), {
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
    if (kind === 'billing-floor') {
      const minimumSeconds = Number(text)
      if (Number.isSafeInteger(minimumSeconds) && minimumSeconds >= state.minimumSeconds && minimumSeconds <= 7200) {
        set({ minimumSeconds })
      }
      return
    }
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

  async function prepare(e: Electron.IpcMainInvokeEvent) {
    if (!trusted(e)) {
      throw new Error('Live HUD unavailable')
    }
    // Resolved before any state changes; a run started meanwhile still wins below.
    const runtime = await resolveRuntime()
    const overlay = hud()
    await revealForConsent(overlay)
    if (overlay !== hud() || !trusted(e)) {
      throw new Error('HUD changed. Start Windwalker again.')
    }
    if (!runtime) {
      throw new Error('Windwalker is not available in this install.')
    }
    return { runtime, overlay }
  }

  ipcMain.handle('hermes:live-hud:start', async (e, speak: unknown = false) => {
    const { runtime, overlay } = await prepare(e)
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
    current.detach = guard(e.sender, watched, gone, end)
    set({
      minimumSeconds: 60,
      startedAt: 0,
      phase: 'starting',
      paused: false,
      speak: wantSpeak,
      status: 'Waiting for consent',
      error: ''
    })

    // Keep authoritative native consent above the always-on-top HUD.
    let consent = 0
    try {
      consent = (
        await promptAboveHud(overlay, {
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
      const detach = current.detach
      const late = guard(hud()!.webContents, [hud()!], gone, end)
      current.detach = () => (detach(), late())
    }
    if (run !== current || consent !== 1 || !trusted(e)) {
      finish(current)
      throw new Error('Windwalker was not started.')
    }

    let child: ChildProcessWithoutNullStreams
    try {
      child = spawn(runtime.python, ['-u', '-m', 'apps.desktop.scripts.live_hud', '--desktop'], {
        cwd: runtime.root,
        env: {
          ...process.env,
          ...runtime.env,
          ...(packaged ? { HUD_WINDWALKER: '1' } : {}),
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
  // Suspend or lock ends the session (billing must not run unattended); it never auto-restarts.
  void app.whenReady().then(() => {
    powerMonitor.on('suspend', stop)
    powerMonitor.on('lock-screen', stop)
  })
}
