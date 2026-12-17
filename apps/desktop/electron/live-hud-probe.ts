import { type ChildProcess, type ChildProcessWithoutNullStreams, spawn } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import path from 'node:path'
import { createInterface } from 'node:readline'

import { app, BrowserWindow, dialog, globalShortcut, ipcMain, powerMonitor, systemPreferences } from 'electron'

import { windwalkerLabels } from './windwalker-labels'

const ARG = '--hermes-live-hud'
const WORKER_FILE = ['apps', 'desktop', 'scripts', 'live_hud.py']
export const LIVE_HUD_HEARTBEAT_MS = 2000
// Stop lets the worker settle the gateway session (12 s HTTP timeout) before SIGTERM.
export const LIVE_HUD_TERM_MS = 15000
export const LIVE_HUD_KILL_MS = 2000
// Fallback wait after 'exit' if a descendant keeps stdio open so 'close' never fires.
export const LIVE_HUD_CLOSE_DRAIN_MS = 500
// Answers faster than a human can read the dialog are treated as injected input and denied.
export const LIVE_HUD_APPROVAL_MIN_MS = 1200
const APPROVAL_ID = /^[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}$/i

export type LiveHudPhase = 'starting' | 'live' | 'stopping' | 'idle' | 'error'
export type EmergencyShortcut = { accelerator: string; label: string; fallback: boolean }
export type LiveHudQuitTask = { waitForCompletion: boolean; run: () => Promise<void> | void }
export type LiveHudHandle = {
  hasActiveRun: () => boolean
  shutdown: () => Promise<void>
  quitTask: () => LiveHudQuitTask
}
export const NOOP_LIVE_HUD: LiveHudHandle = {
  hasActiveRun: () => false,
  shutdown: async () => {},
  quitTask: () => ({ run: () => undefined, waitForCompletion: false })
}
type Sender = Electron.IpcMainEvent | Electron.IpcMainInvokeEvent

export function emergencyShortcuts(platform: NodeJS.Platform = process.platform): readonly EmergencyShortcut[] {
  const mac = platform === 'darwin'
  return [
    { accelerator: 'Control+Alt+Escape', label: mac ? 'Ctrl+Option+Esc' : 'Ctrl+Alt+Esc', fallback: false },
    {
      accelerator: 'CommandOrControl+Alt+Shift+Escape',
      label: mac ? 'Cmd+Option+Shift+Esc' : 'Ctrl+Alt+Shift+Esc',
      fallback: true
    },
    { accelerator: 'CommandOrControl+Shift+F12', label: mac ? 'Cmd+Shift+F12' : 'Ctrl+Shift+F12', fallback: true }
  ]
}

function registerEmergencyShortcut(
  onTrigger: () => void,
  platform: NodeJS.Platform = process.platform
): EmergencyShortcut | null {
  for (const candidate of emergencyShortcuts(platform)) {
    try {
      if (globalShortcut.register(candidate.accelerator, onTrigger)) {
        return candidate
      }
    } catch {
      // Unsupported or unavailable accelerator on this desktop; try next fallback.
    }
  }
  return null
}

const LINUX_SCREENSAVER_RE = /interface=org\.(?:freedesktop|gnome|cinnamon|mate)\.ScreenSaver;\s*member=ActiveChanged\b/
const LINUX_IMMEDIATE_LOCK_RE =
  /interface=(?:org\.freedesktop\.login1\.Session;\s*member=Lock|com\.canonical\.Unity\.Session;\s*member=Locked)\b/
const LINUX_PROPS_CHANGED_RE = /interface=org\.freedesktop\.DBus\.Properties;\s*member=PropertiesChanged\b/

export function createLinuxLockParser(onLock: () => void): (line: string) => void {
  let mode: 'idle' | 'screensaver' | 'login1-props' | 'locked-hint' = 'idle'
  return line => {
    if (line.startsWith('signal ')) {
      mode = 'idle'
      if (LINUX_IMMEDIATE_LOCK_RE.test(line)) {
        onLock()
      } else if (LINUX_SCREENSAVER_RE.test(line)) {
        mode = 'screensaver'
      } else if (LINUX_PROPS_CHANGED_RE.test(line)) {
        mode = 'login1-props'
      }
      return
    }
    if (mode === 'screensaver') {
      if (line.includes('boolean true')) {
        mode = 'idle'
        onLock()
      } else if (line.includes('boolean false')) {
        mode = 'idle'
      }
    } else if (mode === 'login1-props') {
      if (line.includes('string "LockedHint"')) {
        mode = 'locked-hint'
      }
    } else if (mode === 'locked-hint') {
      if (line.includes('boolean true')) {
        mode = 'idle'
        onLock()
      } else if (line.includes('boolean false') || line.includes(')')) {
        mode = 'login1-props'
      }
    }
  }
}

function watchLinuxScreenLock(onLock: () => void): () => void {
  if (process.platform !== 'linux') {
    return () => {}
  }
  const specs: string[][] = [
    [
      '--session',
      "type='signal',interface='org.freedesktop.ScreenSaver',member='ActiveChanged'",
      "type='signal',interface='org.gnome.ScreenSaver',member='ActiveChanged'",
      "type='signal',interface='org.cinnamon.ScreenSaver',member='ActiveChanged'",
      "type='signal',interface='org.mate.ScreenSaver',member='ActiveChanged'",
      "type='signal',interface='com.canonical.Unity.Session',member='Locked'"
    ],
    [
      '--system',
      "type='signal',interface='org.freedesktop.login1.Session',member='Lock'",
      "type='signal',interface='org.freedesktop.DBus.Properties',member='PropertiesChanged',arg0='org.freedesktop.login1.Session'"
    ]
  ]
  const procs: ChildProcess[] = []
  const readers: ReturnType<typeof createInterface>[] = []
  for (const args of specs) {
    try {
      const mon = spawn('dbus-monitor', args, { stdio: ['ignore', 'pipe', 'ignore'] })
      mon.on('error', () => {})
      procs.push(mon)
      if (mon.stdout) {
        const parse = createLinuxLockParser(onLock)
        const rl = createInterface({ input: mon.stdout })
        rl.on('line', parse)
        readers.push(rl)
      }
    } catch {
      // dbus-monitor unavailable on this host.
    }
  }
  return () => {
    for (const rl of readers) {
      rl.close()
    }
    for (const mon of procs) {
      try {
        mon.kill()
      } catch {
        // already exited
      }
    }
  }
}

async function ensureMacMicrophoneAccess(onWaiting: () => void): Promise<string | null> {
  if (process.platform !== 'darwin') {
    return null
  }
  const status = systemPreferences.getMediaAccessStatus?.('microphone')
  if (status === 'granted') {
    return null
  }
  if (status === 'denied' || status === 'restricted') {
    return 'Microphone access is denied. Enable Microphone for Hermes in System Settings → Privacy & Security → Microphone.'
  }
  if (typeof systemPreferences.askForMediaAccess !== 'function') {
    return null
  }
  onWaiting()
  const granted = await systemPreferences.askForMediaAccess('microphone').catch(() => false)
  return granted
    ? null
    : 'Microphone access is required for Windwalker. Allow Microphone for Hermes in System Settings → Privacy & Security → Microphone.'
}

function spawnErrorMessage(error: unknown): string {
  const code = (error as NodeJS.ErrnoException | undefined)?.code
  if (code === 'ENOENT') {
    return 'Windwalker Python runtime was not found.'
  }
  const detail = error instanceof Error ? error.message : ''
  return detail ? `Windwalker could not start (${detail}).` : 'Windwalker could not start.'
}

function workerExitError(opts: {
  asked: boolean
  billable: boolean
  confirmed: boolean
  existingError: string
  phase: LiveHudPhase
  code: number | null
  signal: NodeJS.Signals | null
}): string {
  if (opts.existingError) {
    return opts.existingError
  }
  if (opts.billable && !opts.confirmed) {
    return 'Live session close not confirmed · check usage'
  }
  if (opts.code === 42) {
    return 'Windwalker needs a paid plan or usable Nous credits. Check the selected organization in Nous Portal.'
  }
  if (opts.code === 2) {
    return 'Windwalker cannot run on this display or desktop configuration.'
  }
  if (opts.asked) {
    return ''
  }
  if (opts.signal) {
    return `Windwalker stopped unexpectedly (${opts.signal}).`
  }
  if (opts.code !== 0) {
    return `Windwalker exited unexpectedly (code ${opts.code}).`
  }
  if (opts.phase === 'starting') {
    return 'Windwalker exited before connecting.'
  }
  return ''
}

declare const __HERMES_WINDWALKER_INTERNAL__: boolean | undefined

// Baked at bundle time (HERMES_DESKTOP_WINDWALKER_INTERNAL=1); no runtime env can turn it on.
export const WINDWALKER_INTERNAL_BUILD =
  typeof __HERMES_WINDWALKER_INTERNAL__ !== 'undefined' && __HERMES_WINDWALKER_INTERNAL__ === true

const supportedSeat = (env: NodeJS.ProcessEnv, platform: NodeJS.Platform) =>
  platform === 'win32' ||
  platform === 'darwin' ||
  (platform === 'linux' &&
    (env.WAYLAND_DISPLAY
      ? env.CUA_DRIVER_RS_ENABLE_WAYLAND === '1'
      : !!env.DISPLAY && (env.XDG_SESSION_TYPE || 'x11') === 'x11'))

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
export const LIVE_HUD_CONSENT_MESSAGE = 'Share your full screen and microphone with Hermes Windwalker?'
export const LIVE_HUD_CONSENT_DETAIL =
  'Your screen and microphone audio stream to a third-party cloud service for live processing. ' +
  'Visible notifications are shared too. Windwalker can click and type across apps, including this and other Hermes windows.\n\n' +
  'Billing: $0.023 per minute from your Nous credits, 1 minute minimum per billing window, including early renewals. The session auto-renews for up to ' +
  '2 hours. Pause keeps billing but does not auto-renew while paused. Stop ends the session.'
export const LIVE_HUD_CONSENT_BUTTONS = ['Cancel', 'Share and start'] as const
// Per-session opt-in, read only from the native consent checkbox; unchecked by default.
export const LIVE_HUD_DIRECT_CHECKBOX = 'Direct control for this session'
export const LIVE_HUD_DIRECT_DETAIL =
  'Direct control (optional, this session only, off unless you tick the box below): Windwalker skips ' +
  'individual action approvals and can operate terminals, which are then shared ' +
  'and controlled like any other app. Credential and password prompts stay protected, and Stop is always ' +
  'available. Leave it unticked for standard mode.'
export const LIVE_HUD_APPROVAL_TITLE = 'Windwalker wants to act'
export const LIVE_HUD_APPROVAL_MESSAGE = 'Allow this Windwalker operation?'
export const LIVE_HUD_APPROVAL_BUTTONS = ['Deny', 'Allow'] as const

export const consentDetail = (
  speak: boolean,
  shortcut?: EmergencyShortcut,
  platform: NodeJS.Platform = process.platform
) => {
  const primary = emergencyShortcuts(platform)[0]!.label
  const stopLine = shortcut?.fallback
    ? `${primary} is in use by another app. Stop at any time with ${shortcut.label} instead.`
    : `Stop at any time with ${shortcut?.label ?? primary}.`
  const terminal = platform === 'win32'
    ? '\n\nMinimize Terminal and share: Windwalker minimizes background Windows Terminal windows and tries to restore them when sharing ends. Reopening one pauses sharing. This button uses standard controls even if Direct control is checked.'
    : ''
  return `${LIVE_HUD_CONSENT_DETAIL}${terminal}\n\n${LIVE_HUD_DIRECT_DETAIL}\n\nSpeak back: ${speak ? 'on' : 'off'}.\n\n${stopLine}`
}

/** Direct control only when the user confirmed AND ticked the native checkbox. Cancel never grants. */
export const consentGrantsDirect = (result: { response?: unknown; checkboxChecked?: unknown } | undefined) =>
  result?.response === 1 && result.checkboxChecked === true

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
  packagedRuntime: () => Promise<LiveHudRuntime | null> = async () => null,
  holdAudioWindow: (win: BrowserWindow) => () => void = () => () => {}
): LiveHudHandle {
  const devPython = process.env.HERMES_DESKTOP_PYTHON
  const packaged = app.isPackaged
  if (!liveHudEnabled() || (!packaged && !devPython)) {
    return NOOP_LIVE_HUD // no handlers at all for public/web/unsupported hosts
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
    shortcut: EmergencyShortcut
    child?: ChildProcessWithoutNullStreams
    abort?: AbortController
    timers: ReturnType<typeof setTimeout>[]
    heartbeat?: ReturnType<typeof setInterval>
    approval?: AbortController
    billable?: boolean
    confirmed?: boolean
    approving: boolean
    // Set only from the native consent checkbox for this run; never from renderer input.
    direct: boolean
    minimizeTerminal?: boolean
    releaseAudioHold?: () => void
    stopLockWatch?: () => void
    detach: () => void
    settle: (error?: Error) => void
    settled: Promise<void>
    resolveSettled: () => void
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

  const acquireAudioHold = (target: Run) => {
    target.releaseAudioHold?.()
    target.releaseAudioHold = undefined
    const win = windows().find(w => w.webContents === target.owner) ?? BrowserWindow.fromWebContents(target.owner)
    if (!win || win.isDestroyed()) {
      return
    }
    try {
      target.releaseAudioHold = holdAudioWindow(win)
    } catch {
      // Window not registered or tearing down.
    }
  }

  const releaseAudioHold = (target: Run) => {
    target.releaseAudioHold?.()
    target.releaseAudioHold = undefined
  }

  const workerAudio = (current: Run, kind: string, text: unknown) => {
    if (kind === 'audio-open' && state.phase === 'starting') {
      const mode = text === 'speak' || text === 'silent' ? text : state.speak ? 'speak' : 'silent'
      set({ status: 'Starting microphone…' })
      acquireAudioHold(current)
      audio(current, 'open', process.env.HUD_QA ? `private ${mode}` : mode)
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
    releaseAudioHold(target)
    run = undefined
    target.approval?.abort()
    target.abort?.abort()
    target.timers.forEach(clearTimeout)
    clearInterval(target.heartbeat)
    target.stopLockWatch?.()
    target.stopLockWatch = undefined
    target.detach()
    globalShortcut.unregister(target.shortcut.accelerator)
    labels.clear()
    const err = error || state.error
    target.settle(new Error(err || 'Windwalker stopped before connecting.'))
    set({ phase: err ? 'error' : 'idle', paused: false, error: err })
    send('stopped', '')
    target.resolveSettled()
  }

  const stop = () => {
    const current = run
    if (!current || state.phase === 'stopping') {
      return
    }
    current.approval?.abort()
    audio(current, 'close')
    releaseAudioHold(current)
    current.abort?.abort() // closes consent/approval dialogs; Stop is never blocked behind them
    labels.clear()
    if (!current.child) {
      finish(current) // still in consent or mic permission: nothing spawned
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
    if (kind === 'billable') {
      current.billable = true
      set({ startedAt: state.startedAt || Date.now() })
      send(kind, text)
      return
    }
    if (kind === 'ready') {
      if (state.phase !== 'starting') {
        return
      }
      current.billable = true
      set({ phase: 'live', startedAt: state.startedAt || Date.now(), status: text })
      current.settle()
      send(kind, text)
      if (current.shortcut.fallback) {
        const primary = emergencyShortcuts()[0]!.label
        send('action', `Emergency stop: ${current.shortcut.label} (${primary} was unavailable)`)
      }
      return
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
    if (!owned(e)) {
      throw new Error('Live HUD unavailable')
    }
    if (!local(e.sender.id)) {
      throw new Error('Windwalker requires the local default profile.')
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

  function handleWorkerLine(current: Run, line: string) {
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
  }

  function spawnWorker(current: Run, runtime: LiveHudRuntime, wantSpeak: boolean, onLock: () => void) {
    // Always explicit so an inherited HUD_WINDWALKER_DIRECT can never select direct mode.
    const direct = current.direct === true && run === current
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
          HUD_WINDWALKER_DIRECT: direct ? '1' : '0',
          HUD_WINDWALKER_MINIMIZE_TERMINAL: current.minimizeTerminal && !direct && run === current ? '1' : '0',
          HUD_OWNER_PID: String(process.pid)
        },
        stdio: 'pipe',
        windowsHide: true
      })
    } catch (error) {
      const msg = spawnErrorMessage(error)
      finish(current, msg)
      throw new Error(msg)
    }
    current.child = child
    current.stopLockWatch = watchLinuxScreenLock(onLock)
    set({ status: 'Checking Nous account…', startedAt: 0 })
    // Bound the worker startup, never the user's time in the consent dialog.
    current.timers.push(
      setTimeout(() => {
        if (run !== current || state.phase !== 'starting') {
          return
        }
        const error = `Windwalker timed out · ${state.status}`
        stop()
        set({ phase: 'error', error })
        current.settle(new Error(error))
      }, 90000)
    )
    child.stdin.on('error', () => {})
    child.stderr.pipe(process.stderr, { end: false })
    child.once('close', () => child.stderr.unpipe(process.stderr))
    // Independent of stdout traffic: the worker exits if this stops arriving.
    current.heartbeat = setInterval(() => write(current, 'heartbeat'), LIVE_HUD_HEARTBEAT_MS)
    child.once('error', error => finish(current, spawnErrorMessage(error)))
    let exitDrain: ReturnType<typeof setTimeout> | undefined
    const completeExit = (code: number | null, signal: NodeJS.Signals | null) => {
      if (exitDrain) {
        clearTimeout(exitDrain)
        exitDrain = undefined
      }
      finish(
        current,
        workerExitError({
          asked: state.phase === 'stopping',
          billable: current.billable === true,
          confirmed: current.confirmed === true,
          existingError: state.error,
          phase: state.phase,
          code,
          signal
        })
      )
    }
    // Wait for 'close' so buffered stdout lines (closed, error, billable) drain before teardown.
    child.once('close', (code, signal) => completeExit(code, signal))
    child.once('exit', (code, signal) => {
      if (run !== current || exitDrain) {
        return
      }
      exitDrain = setTimeout(() => completeExit(code, signal), LIVE_HUD_CLOSE_DRAIN_MS)
      current.timers.push(exitDrain)
    })
    createInterface({ input: child.stdout }).on('line', line => handleWorkerLine(current, line))
  }

  async function requestConsentAndMic(
    current: Run,
    e: Electron.IpcMainInvokeEvent,
    overlay: BrowserWindow | null,
    owner: BrowserWindow | null,
    wantSpeak: boolean,
    gone: () => void,
    end: () => void
  ) {
    // Keep authoritative native consent above the always-on-top HUD.
    let consent = 0
    let direct = false
    current.direct = false
    try {
      const result = await promptAboveHud(overlay, {
        type: 'question',
        title: LIVE_HUD_CONSENT_TITLE,
        message: LIVE_HUD_CONSENT_MESSAGE,
        detail: consentDetail(wantSpeak, current.shortcut),
        buttons: process.platform === 'win32'
          ? [...LIVE_HUD_CONSENT_BUTTONS, 'Minimize Terminal and share']
          : [...LIVE_HUD_CONSENT_BUTTONS],
        defaultId: 0,
        cancelId: 0,
        checkboxLabel: LIVE_HUD_DIRECT_CHECKBOX,
        checkboxChecked: false,
        noLink: true,
        signal: current.abort?.signal
      })
      consent = result.response
      direct = consentGrantsDirect(result)
    } catch {
      consent = 0
      direct = false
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
    current.minimizeTerminal = process.platform === 'win32' && consent === 2
    if (run !== current || (consent !== 1 && !current.minimizeTerminal) || !trusted(e)) {
      finish(current)
      throw new Error('Windwalker was not started.')
    }
    current.direct = direct
    const micError = await ensureMacMicrophoneAccess(() => {
      if (run === current) {
        set({ status: 'Waiting for microphone permission' })
      }
    })
    if (run !== current || !trusted(e)) {
      finish(current)
      throw new Error('Windwalker was not started.')
    }
    if (micError) {
      finish(current, micError)
      throw new Error(micError)
    }
  }

  ipcMain.handle('hermes:live-hud:start', async (e, speak: unknown = false) => {
    const { runtime, overlay } = await prepare(e)
    if (run) {
      throw new Error(state.phase === 'stopping' ? 'Windwalker is still stopping.' : 'Windwalker is already running.')
    }
    const shortcut = registerEmergencyShortcut(stop)
    if (!shortcut) {
      const labelsList = emergencyShortcuts()
        .map(c => c.label)
        .join(' or ')
      throw new Error(
        `Emergency stop shortcut (${labelsList}) is unavailable. Free one of these shortcuts before starting Windwalker.`
      )
    }
    const wantSpeak = speak === true
    let settle: (error?: Error) => void = () => {}
    const done = new Promise<void>((resolve, reject) => {
      settle = error => (error ? reject(error) : resolve())
    })
    done.catch(() => {})
    let resolveSettled = () => {}
    const settled = new Promise<void>(resolve => {
      resolveSettled = resolve
    })
    const owner = BrowserWindow.fromWebContents(e.sender)
    const watched = [...new Set([overlay ?? owner])].filter((w): w is BrowserWindow => !!w && !w.isDestroyed())
    const current: Run = {
      owner: e.sender,
      audioId: randomUUID(),
      shortcut,
      abort: new AbortController(),
      timers: [],
      approving: false,
      direct: false,
      detach: () => {},
      settle: error => {
        settle(error)
        settle = () => {}
      },
      settled,
      resolveSettled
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
    await requestConsentAndMic(current, e, overlay, owner, wantSpeak, gone, end)
    spawnWorker(current, runtime, wantSpeak, end)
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
  // Suspend or lock ends the session (billing must not run unattended); it never auto-restarts.
  void app.whenReady().then(() => {
    powerMonitor.on('suspend', stop)
    powerMonitor.on('lock-screen', stop)
  })

  const shutdown = async (): Promise<void> => {
    const current = run
    if (!current) {
      return
    }
    stop()
    if (run !== current) {
      return
    }
    let failsafe: ReturnType<typeof setTimeout> | undefined
    await Promise.race([
      current.settled,
      new Promise<void>(resolve => {
        failsafe = setTimeout(
          () => {
            if (run === current) {
              try {
                current.child?.kill('SIGKILL')
              } catch {
                // already dead
              }
              finish(
                current,
                current.billable && !current.confirmed ? 'Live session close not confirmed · check usage' : ''
              )
            }
            resolve()
          },
          LIVE_HUD_TERM_MS + LIVE_HUD_KILL_MS + 1000
        )
      })
    ])
    clearTimeout(failsafe)
  }

  return {
    hasActiveRun: () => run !== undefined,
    shutdown,
    quitTask: () => ({ run: shutdown, waitForCompletion: run !== undefined })
  }
}
