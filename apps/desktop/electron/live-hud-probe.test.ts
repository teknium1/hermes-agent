import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import { PassThrough } from 'node:stream'

import { afterEach, beforeEach, test, vi } from 'vitest'

const h = vi.hoisted(() => {
  const handlers = new Map<string, (...a: any[]) => any>()
  return {
    handlers,
    app: { isPackaged: false, on: () => {}, whenReady: () => Promise.resolve() },
    dialog: { showMessageBox: vi.fn() },
    spawn: vi.fn(),
    shortcuts: new Map<string, () => void>(),
    blockedShortcuts: new Set<string>(),
    power: new Map<string, () => void>(),
    systemPreferences: {
      getMediaAccessStatus: vi.fn(() => 'granted'),
      askForMediaAccess: vi.fn(async () => true)
    }
  }
})

vi.mock('electron', () => ({
  app: h.app,
  BrowserWindow: Object.assign(vi.fn(), { fromWebContents: () => null }),
  screen: { getAllDisplays: () => [], getDisplayNearestPoint: () => ({ bounds: { x: 0, y: 0, width: 1, height: 1 } }) },
  dialog: h.dialog,
  powerMonitor: { on: (k: string, f: () => void) => h.power.set(k, f) },
  systemPreferences: h.systemPreferences,
  globalShortcut: {
    register: (k: string, f: () => void) => (h.blockedShortcuts.has(k) ? false : (h.shortcuts.set(k, f), true)),
    unregister: (k: string) => h.shortcuts.delete(k)
  },
  ipcMain: {
    on: (c: string, f: any) => h.handlers.set(c, f),
    handle: (c: string, f: any) => h.handlers.set(c, f)
  }
}))
vi.mock('node:child_process', () => ({ spawn: h.spawn }))

import {
  consentDetail,
  consentGrantsDirect,
  createLinuxLockParser,
  emergencyShortcuts,
  isApprovalId,
  LIVE_HUD_APPROVAL_MESSAGE,
  LIVE_HUD_APPROVAL_TITLE,
  LIVE_HUD_CLOSE_DRAIN_MS,
  LIVE_HUD_CONSENT_MESSAGE,
  LIVE_HUD_CONSENT_TITLE,
  LIVE_HUD_DIRECT_CHECKBOX,
  LIVE_HUD_TERM_MS,
  liveHudEnabled,
  liveHudRuntimeFrom,
  missingKeyError,
  registerLiveHud
} from './live-hud-probe'
import { labelPoint } from './windwalker-labels'

const seat = { HUD_QA: '1', HUD_QA_SEAT: ':5', DISPLAY: ':5', HERMES_DESKTOP_PYTHON: '/py' }
const UUID = '0123abcd-0123-4abc-8def-0123456789ab'

test('enablement fails closed without an explicit matching QA seat', () => {
  assert.equal(liveHudEnabled(seat, false, 'linux'), true)
  assert.equal(liveHudEnabled(seat, true, 'linux'), false)
  assert.equal(liveHudEnabled(seat, false, 'darwin'), false)
  assert.equal(liveHudEnabled({ ...seat, HUD_QA_SEAT: undefined }, false, 'linux'), false)
  assert.equal(liveHudEnabled({ ...seat, DISPLAY: ':0' }, false, 'linux'), false)
  assert.equal(liveHudEnabled({ ...seat, HUD_QA: 'yes' }, false, 'linux'), false)
  assert.equal(liveHudEnabled({ ...seat, WAYLAND_DISPLAY: 'wayland-0' }, false, 'linux'), false)
})

test('packaged builds enable only when the internal flag was baked in, on supported seats', () => {
  const x11 = { DISPLAY: ':0', XDG_SESSION_TYPE: 'x11' }
  // Public packaged build: off everywhere, whatever the environment says.
  for (const platform of ['win32', 'darwin', 'linux'] as const) {
    assert.equal(
      liveHudEnabled({ ...x11, HUD_WINDWALKER_DEV: '1', HERMES_DESKTOP_PYTHON: '/py' }, true, platform, false),
      false
    )
  }
  assert.equal(liveHudEnabled({}, true, 'win32', true), true)
  assert.equal(liveHudEnabled({}, true, 'darwin', true), true)
  assert.equal(liveHudEnabled(x11, true, 'linux', true), true)
  assert.equal(liveHudEnabled({ DISPLAY: ':7' }, true, 'linux', true), true)
  assert.equal(liveHudEnabled({ DISPLAY: ':7', XDG_SESSION_TYPE: 'wayland' }, true, 'linux', true), false)
  assert.equal(liveHudEnabled({ WAYLAND_DISPLAY: 'wayland-0' }, true, 'linux', true), false)
  assert.equal(
    liveHudEnabled({ WAYLAND_DISPLAY: 'wayland-0', CUA_DRIVER_RS_ENABLE_WAYLAND: '1' }, true, 'linux', true),
    true
  )
  assert.equal(liveHudEnabled({}, true, 'linux', true), false) // headless
  assert.equal(liveHudEnabled({}, true, 'freebsd', true), false)
  assert.equal(liveHudEnabled({ ...x11, ...seat }, true, 'linux', true), false) // QA rig env never on packaged
})

test('consent discloses Google, the API key, direct billing and the 2 hour cap, with no estimate', () => {
  const detail = consentDetail(false)
  assert.match(detail, /directly to Google's Gemini Live API/)
  assert.match(detail, /Gemini API key configured for this Hermes profile/)
  assert.match(detail, /billed by Google to the account behind your API key/)
  assert.match(detail, /does not charge for it or estimate the cost/)
  assert.match(detail, /runs up to 2 hours/)
  assert.match(detail, /Pause stops sharing; Stop ends the session/)
  assert.doesNotMatch(detail, /\$|Nous|credits|per minute|billing window|auto-renew/i)
})

test('sharing never requires minimizing terminal windows', () => {
  assert.match(consentDetail(false, undefined, 'win32'), /Sharing does not pause automatically/)
  assert.doesNotMatch(consentDetail(false, undefined, 'win32'), /Minimize Terminal/)
  assert.equal(consentGrantsDirect({ response: 2, checkboxChecked: true }), false)
})

test('approval ids are hex UUIDs only', () => {
  assert.equal(isApprovalId(UUID), true)
  assert.equal(isApprovalId(UUID.replaceAll('-', '')), true)
  assert.equal(isApprovalId('x; approve 1'), false)
  assert.equal(isApprovalId(42), false)
})

test('label points map 0..1000 over the DIP union and snap into a real display', () => {
  const two = [
    { x: 0, y: 0, width: 1000, height: 500 },
    { x: 1000, y: 0, width: 1000, height: 1000 }
  ]
  assert.deepEqual(labelPoint(0, 0, two), { x: 0, y: 0 })
  assert.deepEqual(labelPoint(1000, 1000, two), { x: 1999, y: 999 })
  const p = labelPoint(100, 900, two) // the gap below the short display
  assert.ok(p.x >= 0 && p.x < 1000 && p.y === 499)
})

const sender = () => {
  const wc: any = new EventEmitter()
  wc.id = 1
  wc.isDestroyed = () => false
  wc.send = vi.fn()
  wc.mainFrame = {}
  return wc
}

function setup(localCheck: (id: number) => boolean = () => true) {
  const wc = sender()
  const win: any = Object.assign(new EventEmitter(), { webContents: wc, isDestroyed: () => false })
  const audioHolds = { acquired: 0, released: 0 }
  const handle = registerLiveHud(
    () => win,
    () => null,
    '/r',
    '/h',
    localCheck,
    async () => null,
    () => {
      audioHolds.acquired += 1
      return () => {
        audioHolds.released += 1
      }
    }
  )
  const ev = { sender: wc, senderFrame: wc.mainFrame }
  const child: any = new EventEmitter()
  child.stdin = new PassThrough()
  child.stdout = new PassThrough()
  child.stderr = new PassThrough()
  child.kill = vi.fn()
  const written: string[] = []
  child.stdin.on('data', (d: Buffer) => written.push(...d.toString().trim().split('\n')))
  const monitors: any[] = []
  h.spawn.mockImplementation((cmd: string) => {
    if (cmd === 'dbus-monitor') {
      const mon: any = new EventEmitter()
      mon.stdout = new PassThrough()
      mon.kill = vi.fn()
      monitors.push(mon)
      return mon
    }
    return child
  })
  const snaps = () =>
    wc.send.mock.calls.filter((c: any) => c[1]?.kind === 'snapshot').map((c: any) => JSON.parse(c[1].text))
  const audioCalls = () =>
    wc.send.mock.calls.filter((c: any) => c[0] === 'hermes:windwalker:audio').map((c: any) => c.slice(1))
  const workerSpawns = () => h.spawn.mock.calls.filter((c: any) => c[0] !== 'dbus-monitor')
  return { wc, win, ev, child, written, snaps, audioCalls, audioHolds, monitors, handle, workerSpawns }
}

const flush = () => new Promise(r => setImmediate(r))

beforeEach(() => {
  h.app.isPackaged = false
  Object.assign(process.env, seat)
  vi.spyOn(process, 'platform', 'get').mockReturnValue('linux')
  h.handlers.clear()
  h.shortcuts.clear()
  h.blockedShortcuts.clear()
  h.spawn.mockReset()
  h.dialog.showMessageBox.mockReset()
  h.systemPreferences.getMediaAccessStatus.mockReset().mockReturnValue('granted')
  h.systemPreferences.askForMediaAccess.mockReset().mockResolvedValue(true)
})
afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
})

test('rail launch waits for HUD reveal and parents consent above the overlay', async () => {
  const main = sender()
  const overlay = Object.assign(new EventEmitter(), {
    webContents: sender(),
    isDestroyed: () => false,
    isVisible: () => false
  }) as any
  const owner = { webContents: main, isDestroyed: () => false } as any
  registerLiveHud(
    () => owner,
    () => overlay,
    '/r',
    '/h',
    () => true
  )
  h.dialog.showMessageBox.mockResolvedValue({ response: 0 })
  const pending = h.handlers.get('hermes:live-hud:start')!({ sender: main, senderFrame: main.mainFrame }, false)
  const declined = assert.rejects(pending)
  await flush()
  overlay.webContents.emit('did-start-loading')
  assert.equal(h.dialog.showMessageBox.mock.calls.length, 0)
  overlay.isVisible = () => true
  overlay.emit('show')
  await declined
  assert.equal(h.dialog.showMessageBox.mock.calls[0][0], overlay)
  assert.equal(overlay.listenerCount('show'), 0)
  assert.equal(h.spawn.mock.calls.length, 0)
})

test('declined native consent never spawns and ends idle', async () => {
  const s = setup()
  h.dialog.showMessageBox.mockResolvedValue({ response: 0 })
  await assert.rejects(h.handlers.get('hermes:live-hud:start')!(s.ev, true))
  assert.equal(h.spawn.mock.calls.length, 0)
  assert.equal(h.shortcuts.size, 0)
  assert.equal(s.snaps().at(-1).phase, 'idle')
})

test('stop during consent aborts the dialog and the start', async () => {
  const s = setup()
  h.dialog.showMessageBox.mockImplementation(
    (o: any) => new Promise((_r, rej) => o.signal.addEventListener('abort', () => rej(new Error('aborted'))))
  )
  const p = h.handlers.get('hermes:live-hud:start')!(s.ev, false)
  await flush()
  h.shortcuts.get('Control+Alt+Escape')!()
  await assert.rejects(p)
  assert.equal(h.spawn.mock.calls.length, 0)
})

test('after consent, startup advances and a stalled worker stops with the last step', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  const s = setup()
  h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
  const pending = h.handlers.get('hermes:live-hud:start')!(s.ev, true)
  const failed = assert.rejects(pending, /Starting microphone/)
  await flush()
  assert.equal(s.snaps().at(-1).status, 'Checking Gemini API key…')
  s.child.stdout.write(JSON.stringify({ kind: 'audio-open', text: '' }) + '\n')
  await flush()
  assert.equal(s.snaps().at(-1).status, 'Starting microphone…')
  await vi.advanceTimersByTimeAsync(90000)
  assert.ok(s.written.includes('stop'))
  s.child.emit('close', 0, null)
  await failed
  assert.equal(s.snaps().at(-1).phase, 'error')
})

test('live run: replay, clear->cleared, approvals, pause, graceful stop escalation', async () => {
  const s = setup()
  h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
  const p = h.handlers.get('hermes:live-hud:start')!(s.ev, true)
  await flush()
  s.child.stdout.write(JSON.stringify({ kind: 'ready', text: 'Listening' }) + '\n')
  await p
  h.handlers.get('hermes:live-hud:subscribe')!(s.ev)
  assert.ok(s.snaps().at(-1).startedAt > 0)
  assert.deepEqual(s.snaps().at(-1), {
    startedAt: s.snaps().at(-1).startedAt,
    phase: 'live',
    paused: false,
    speak: true,
    status: 'Listening',
    error: ''
  })

  s.child.stdout.write(JSON.stringify({ kind: 'clear' }) + '\n')
  // An instantly-answered approval (e.g. injected click) is denied.
  h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
  s.child.stdout.write(JSON.stringify({ kind: 'approve', text: 'Delete file', id: UUID }) + '\n')
  s.child.stdout.write(JSON.stringify({ kind: 'approve', text: 'bad', id: 'nope' }) + '\n')
  await flush()
  await flush()
  assert.ok(s.written.includes('cleared'))
  assert.ok(s.written.includes(`deny ${UUID}`))
  assert.ok(!s.written.some(l => l.includes('nope')))
  const approval = h.dialog.showMessageBox.mock.calls.at(-1)![0]
  assert.equal(approval.defaultId, 0)
  assert.equal(approval.cancelId, 0)
  assert.deepEqual(approval.buttons, ['Deny', 'Allow'])

  h.handlers.get('hermes:live-hud:pause')!(s.ev, true)
  await flush()
  assert.ok(s.written.includes('pause'))
  assert.equal(s.snaps().at(-1).paused, true)

  vi.useFakeTimers()
  h.handlers.get('hermes:live-hud:stop')!(s.ev)
  assert.equal(s.snaps().at(-1).phase, 'stopping')
  await assert.rejects(h.handlers.get('hermes:live-hud:start')!(s.ev, false), /still stopping/)
  vi.advanceTimersByTime(LIVE_HUD_TERM_MS - 1)
  assert.equal(s.child.kill.mock.calls.length, 0) // the worker gets its window to close the connection
  vi.advanceTimersByTime(1)
  assert.deepEqual(s.child.kill.mock.calls[0], ['SIGTERM'])
  vi.advanceTimersByTime(2000)
  assert.deepEqual(s.child.kill.mock.calls[1], ['SIGKILL'])
  s.child.emit('close', null, 'SIGKILL')
  // A requested stop ends idle even when the worker had to be killed; Google bills the key, nothing to settle.
  assert.equal(s.snaps().at(-1).phase, 'idle')
  assert.equal(s.snaps().at(-1).error, '')
  assert.equal(h.shortcuts.size, 0)
})

test('heartbeat runs independently every 2s', async () => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
  const s = setup()
  h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
  void h.handlers.get('hermes:live-hud:start')!(s.ev, false).catch(() => {})
  await flush()
  vi.advanceTimersByTime(4100)
  await flush()
  assert.equal(s.written.filter(l => l === 'heartbeat').length, 2)
  s.child.emit('close', 1, null)
  assert.equal(s.snaps().at(-1).phase, 'error')
})
test('status lines Reconnecting… and Listening pass through as status', async () => {
  const s = setup()
  h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
  const p = h.handlers.get('hermes:live-hud:start')!(s.ev, false)
  await flush()
  s.child.stdout.write(JSON.stringify({ kind: 'ready', text: 'Listening' }) + '\n')
  await p
  s.child.stdout.write(JSON.stringify({ kind: 'status', text: 'Reconnecting…' }) + '\n')
  await flush()
  assert.equal(s.snaps().at(-1).status, 'Reconnecting…')
  assert.equal(s.snaps().at(-1).phase, 'live')
  s.child.stdout.write(JSON.stringify({ kind: 'status', text: 'Listening' }) + '\n')
  await flush()
  assert.equal(s.snaps().at(-1).status, 'Listening')
  s.child.stdout.write(JSON.stringify({ kind: 'closed', text: 'Live session closed' }) + '\n')
  await flush()
  s.child.emit('close', 0, null)
})

test('a public packaged bundle registers no Windwalker handlers', async () => {
  h.app.isPackaged = true
  const wc = sender()
  const win: any = Object.assign(new EventEmitter(), { webContents: wc, isDestroyed: () => false })
  const env = { DISPLAY: ':0', XDG_SESSION_TYPE: 'x11', HUD_QA: '' }
  const saved = { ...process.env }
  Object.assign(process.env, env)
  delete process.env.HUD_QA
  try {
    // A public bundle (no baked flag) registers nothing at all.
    registerLiveHud(
      () => win,
      () => null,
      '/r',
      '/h',
      () => true,
      async () => ({ python: '/p', root: '/x', env: {} })
    )
    assert.equal(h.handlers.size, 0)
  } finally {
    process.env = saved
  }
})

test('internal packaged bundle spawns the resolved payload runtime after consent', async () => {
  h.app.isPackaged = true
  vi.stubGlobal('__HERMES_WINDWALKER_INTERNAL__', true)
  vi.resetModules()
  const saved = { ...process.env }
  delete process.env.HUD_QA
  Object.assign(process.env, { DISPLAY: ':0', XDG_SESSION_TYPE: 'x11' })
  try {
    const mod = await import('./live-hud-probe')
    const wc = sender()
    const win: any = Object.assign(new EventEmitter(), { webContents: wc, isDestroyed: () => false })
    const ev = { sender: wc, senderFrame: wc.mainFrame }
    let runtime: any = null
    mod.registerLiveHud(
      () => win,
      () => null,
      '/r',
      '/h',
      () => true,
      async () => runtime
    )
    await assert.rejects(h.handlers.get('hermes:live-hud:start')!(ev, false), /not available/)
    assert.equal(h.dialog.showMessageBox.mock.calls.length, 0) // no consent asked for a missing worker
    runtime = { python: '/payload/python', root: '/payload/repo', env: { PYTHONPATH: '/payload/repo' } }
    const child: any = new EventEmitter()
    Object.assign(child, {
      stdin: new PassThrough(),
      stdout: new PassThrough(),
      stderr: new PassThrough(),
      kill: vi.fn()
    })
    h.spawn.mockImplementation((cmd: string) => {
      if (cmd === 'dbus-monitor') {
        const mon: any = new EventEmitter()
        mon.stdout = new PassThrough()
        mon.kill = vi.fn()
        return mon
      }
      return child
    })
    h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
    const p = h.handlers.get('hermes:live-hud:start')!(ev, false)
    await flush()
    await flush()
    const [python, args, options] = h.spawn.mock.calls[0]!
    assert.equal(python, '/payload/python')
    assert.deepEqual(args, ['-u', '-m', 'apps.desktop.scripts.live_hud', '--desktop'])
    assert.equal(options.cwd, '/payload/repo')
    assert.equal(options.env.PYTHONPATH, '/payload/repo')
    assert.equal(options.env.HUD_WINDWALKER, '1')
    assert.equal(options.env.HERMES_HOME, '/h')
    child.stdout.write(JSON.stringify({ kind: 'ready', text: 'Listening' }) + '\n')
    await p
    child.stdout.write(JSON.stringify({ kind: 'closed', text: 'Live session closed' }) + '\n')
    await flush()
    child.emit('close', 0, null)
  } finally {
    process.env = saved
    vi.unstubAllGlobals()
  }
})

for (const trigger of ['suspend', 'lock-screen', 'render-process-gone', 'did-start-navigation'] as const) {
  test(`${trigger} stops the live run and never respawns`, async () => {
    const s = setup()
    h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
    const p = h.handlers.get('hermes:live-hud:start')!(s.ev, false)
    await flush()
    s.child.stdout.write(JSON.stringify({ kind: 'ready', text: 'Listening' }) + '\n')
    await p
    if (trigger === 'suspend' || trigger === 'lock-screen') {
      h.power.get(trigger)!()
    } else {
      s.wc.emit('did-start-navigation', { isMainFrame: true, isSameDocument: true })
      assert.ok(!s.written.includes('stop'))
      s.wc.emit(trigger, { isMainFrame: true, isSameDocument: false })
    }
    assert.ok(s.written.includes('stop'))
    assert.equal(s.snaps().at(-1).phase, 'stopping')
    s.child.stdout.write(JSON.stringify({ kind: 'closed', text: 'Live session closed' }) + '\n')
    await flush()
    s.child.emit('close', 0, null)
    assert.equal(s.snaps().at(-1).phase, 'idle')
    assert.equal(s.workerSpawns().length, 1)
  })
}

test('audio-open passes speak/silent mode and holds window unthrottled until close', async () => {
  const s = setup()
  h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
  const p = h.handlers.get('hermes:live-hud:start')!(s.ev, true)
  await flush()
  s.child.stdout.write(JSON.stringify({ kind: 'audio-open', text: 'speak' }) + '\n')
  await flush()
  assert.equal(s.audioHolds.acquired, 1)
  assert.equal(s.audioHolds.released, 0)
  assert.deepEqual(s.audioCalls().at(-1)!.slice(1), ['open', 'private speak'])
  s.child.stdout.write(JSON.stringify({ kind: 'ready', text: 'Listening' }) + '\n')
  await p
  h.handlers.get('hermes:live-hud:stop')!(s.ev)
  assert.equal(s.audioHolds.released, 1)
  s.child.stdout.write(JSON.stringify({ kind: 'closed', text: 'Live session closed' }) + '\n')
  await flush()
  s.child.emit('close', 0, null)
  assert.equal(s.audioHolds.released, 1)

  // Silent mode (speak=false) passes 'private silent' in QA.
  h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
  const p2 = h.handlers.get('hermes:live-hud:start')!(s.ev, false)
  await flush()
  s.child.stdout.write(JSON.stringify({ kind: 'audio-open', text: 'silent' }) + '\n')
  await flush()
  assert.deepEqual(s.audioCalls().at(-1)!.slice(1), ['open', 'private silent'])
  s.child.stdout.write(JSON.stringify({ kind: 'ready', text: 'Listening' }) + '\n')
  await p2
  s.child.stdout.write(JSON.stringify({ kind: 'closed', text: 'Live session closed' }) + '\n')
  await flush()
  s.child.emit('close', 0, null)
})

test('clock starts on ready, not spawn; billing events are never forwarded', async () => {
  const s = setup()
  h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
  const p = h.handlers.get('hermes:live-hud:start')!(s.ev, false)
  const rejected = assert.rejects(p)
  await flush()
  assert.equal(s.snaps().at(-1).startedAt, 0)
  h.handlers.get('hermes:live-hud:stop')!(s.ev)
  s.child.emit('close', 0, null)
  await rejected
  assert.equal(s.snaps().at(-1).phase, 'idle')

  h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
  const p2 = h.handlers.get('hermes:live-hud:start')!(s.ev, false)
  await flush()
  const sentBefore = s.wc.send.mock.calls.length
  s.child.stdout.write(JSON.stringify({ kind: 'billable', text: '' }) + '\n')
  s.child.stdout.write(JSON.stringify({ kind: 'billing-floor', text: '660' }) + '\n')
  await flush()
  assert.equal(s.wc.send.mock.calls.length, sentBefore) // no snapshot, no forwarded event
  assert.equal(s.snaps().at(-1).startedAt, 0)
  assert.equal('minimumSeconds' in s.snaps().at(-1), false)
  s.child.stdout.write(JSON.stringify({ kind: 'ready', text: 'Listening' }) + '\n')
  await p2
  assert.ok(s.snaps().at(-1).startedAt > 0)
  const kinds = s.wc.send.mock.calls.map((c: any) => c[1]?.kind)
  assert.ok(!kinds.includes('billable') && !kinds.includes('billing-floor'))
  s.child.stdout.write(JSON.stringify({ kind: 'closed', text: 'Live session closed' }) + '\n')
  await flush()
  s.child.emit('close', 0, null)
})

test('worker close vs exit: waits for buffered closed line; a requested stop ends idle without closed', async () => {
  const s = setup()
  h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
  const p = h.handlers.get('hermes:live-hud:start')!(s.ev, false)
  await flush()
  s.child.stdout.write(JSON.stringify({ kind: 'ready', text: 'Listening' }) + '\n')
  await p
  h.handlers.get('hermes:live-hud:stop')!(s.ev)
  // 'exit' arrives before stdout drains 'closed', then 'close' arrives after drain.
  s.child.emit('exit', 0, null)
  s.child.stdout.write(JSON.stringify({ kind: 'closed', text: 'Live session closed' }) + '\n')
  await flush()
  s.child.emit('close', 0, null)
  assert.equal(s.snaps().at(-1).phase, 'idle')
  assert.equal(s.snaps().at(-1).status, 'Live session closed')

  // Stop then a silent exit (no 'closed'): no usage warning, the session just ends.
  h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
  const p2 = h.handlers.get('hermes:live-hud:start')!(s.ev, false)
  await flush()
  s.child.stdout.write(JSON.stringify({ kind: 'ready', text: 'Listening' }) + '\n')
  await p2
  h.handlers.get('hermes:live-hud:stop')!(s.ev)
  s.child.emit('close', 0, null)
  assert.equal(s.snaps().at(-1).phase, 'idle')
  assert.equal(s.snaps().at(-1).error, '')

  // An unrequested exit while live is still an error.
  h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
  const p3 = h.handlers.get('hermes:live-hud:start')!(s.ev, false)
  await flush()
  s.child.stdout.write(JSON.stringify({ kind: 'ready', text: 'Listening' }) + '\n')
  await p3
  s.child.emit('close', 1, null)
  assert.equal(s.snaps().at(-1).phase, 'error')
  assert.match(s.snaps().at(-1).error, /exited unexpectedly \(code 1\)/)

  // If 'exit' fires and 'close' never arrives, drain fallback completes teardown.
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
  const p4 = h.handlers.get('hermes:live-hud:start')!(s.ev, false)
  await flush()
  s.child.stdout.write(JSON.stringify({ kind: 'ready', text: 'Listening' }) + '\n')
  await p4
  h.handlers.get('hermes:live-hud:stop')!(s.ev)
  s.child.emit('exit', 1, null)
  assert.equal(s.snaps().at(-1).phase, 'stopping')
  vi.advanceTimersByTime(LIVE_HUD_CLOSE_DRAIN_MS)
  assert.equal(s.snaps().at(-1).phase, 'idle')
})

test('quit shutdown handle awaits confirmed worker settlement', async () => {
  const s = setup()
  assert.equal(s.handle.hasActiveRun(), false)
  h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
  const p = h.handlers.get('hermes:live-hud:start')!(s.ev, false)
  await flush()
  s.child.stdout.write(JSON.stringify({ kind: 'ready', text: 'Listening' }) + '\n')
  await p
  assert.equal(s.handle.hasActiveRun(), true)

  let done = false
  const shuttingDown = s.handle.shutdown().then(() => {
    done = true
  })
  await flush()
  assert.ok(s.written.includes('stop'))
  assert.equal(done, false)
  s.child.stdout.write(JSON.stringify({ kind: 'closed', text: 'Live session closed' }) + '\n')
  await flush()
  s.child.emit('close', 0, null)
  await shuttingDown
  assert.equal(done, true)
  assert.equal(s.handle.hasActiveRun(), false)
  assert.equal(s.snaps().at(-1).phase, 'idle')
})

test('Linux lock detection stops active run via D-Bus signals and cleans up monitors', async () => {
  const hits: number[] = []
  const parse = createLinuxLockParser(() => hits.push(1))
  parse('signal time=1 path=/ScreenSaver; interface=org.freedesktop.ScreenSaver; member=ActiveChanged')
  parse('   boolean false')
  assert.equal(hits.length, 0)
  parse('signal time=2 path=/ScreenSaver; interface=org.gnome.ScreenSaver; member=ActiveChanged')
  parse('   boolean true')
  assert.equal(hits.length, 1)
  parse('signal time=3 path=/org/freedesktop/login1/session/_32; interface=org.freedesktop.login1.Session; member=Lock')
  assert.equal(hits.length, 2)
  parse('signal time=4 interface=org.freedesktop.DBus.Properties; member=PropertiesChanged')
  parse('   string "org.freedesktop.login1.Session"')
  parse('   string "LockedHint"')
  parse('   variant boolean true')
  assert.equal(hits.length, 3)

  const s = setup()
  h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
  const p = h.handlers.get('hermes:live-hud:start')!(s.ev, false)
  await flush()
  s.child.stdout.write(JSON.stringify({ kind: 'ready', text: 'Listening' }) + '\n')
  await p
  assert.equal(s.monitors.length, 2)
  s.monitors[0].stdout.write(
    'signal time=1 path=/ScreenSaver; interface=org.freedesktop.ScreenSaver; member=ActiveChanged\n   boolean true\n'
  )
  await flush()
  assert.ok(s.written.includes('stop'))
  assert.equal(s.snaps().at(-1).phase, 'stopping')
  s.child.stdout.write(JSON.stringify({ kind: 'closed', text: 'Live session closed' }) + '\n')
  await flush()
  s.child.emit('close', 0, null)
  assert.equal(s.monitors[0].kill.mock.calls.length, 1)
  assert.equal(s.monitors[1].kill.mock.calls.length, 1)
})

test('emergency shortcut falls back with explicit user feedback and fails when all are taken', async () => {
  const s = setup()
  h.blockedShortcuts.add('Control+Alt+Escape')
  h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
  const p = h.handlers.get('hermes:live-hud:start')!(s.ev, false)
  await flush()
  const dialogDetail = h.dialog.showMessageBox.mock.calls[0]![0].detail as string
  assert.match(dialogDetail, /Ctrl\+Alt\+Esc is in use by another app/)
  assert.match(dialogDetail, /Ctrl\+Alt\+Shift\+Esc instead/)
  assert.ok(h.shortcuts.has('CommandOrControl+Alt+Shift+Escape'))

  s.child.stdout.write(JSON.stringify({ kind: 'ready', text: 'Listening' }) + '\n')
  await p
  const actions = s.wc.send.mock.calls.filter((c: any) => c[1]?.kind === 'action').map((c: any) => c[1].text)
  assert.ok(actions.some((t: string) => t.includes('Ctrl+Alt+Shift+Esc')))

  h.shortcuts.get('CommandOrControl+Alt+Shift+Escape')!()
  assert.ok(s.written.includes('stop'))
  s.child.stdout.write(JSON.stringify({ kind: 'closed', text: 'Live session closed' }) + '\n')
  await flush()
  s.child.emit('close', 0, null)
  assert.equal(h.shortcuts.size, 0)

  for (const c of emergencyShortcuts('linux')) {
    h.blockedShortcuts.add(c.accelerator)
  }
  await assert.rejects(
    h.handlers.get('hermes:live-hud:start')!(s.ev, false),
    /Ctrl\+Alt\+Esc or Ctrl\+Alt\+Shift\+Esc or Ctrl\+Shift\+F12/
  )
})

test('macOS microphone permission gate blocks denied access and requests when not determined', async () => {
  vi.spyOn(process, 'platform', 'get').mockReturnValue('darwin')
  const saved = { ...process.env }
  delete process.env.HUD_QA
  process.env.HUD_WINDWALKER_DEV = '1'
  process.env.HERMES_DESKTOP_PYTHON = '/py'
  try {
    const s = setup()
    h.systemPreferences.getMediaAccessStatus.mockReturnValueOnce('denied')
    h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
    await assert.rejects(h.handlers.get('hermes:live-hud:start')!(s.ev, false), /System Settings.*Microphone/)
    assert.equal(s.workerSpawns().length, 0)

    h.systemPreferences.getMediaAccessStatus.mockReturnValueOnce('not-determined')
    h.systemPreferences.askForMediaAccess.mockResolvedValueOnce(false)
    h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
    await assert.rejects(h.handlers.get('hermes:live-hud:start')!(s.ev, false), /Microphone access is required/)
    assert.equal(h.systemPreferences.askForMediaAccess.mock.calls.length, 1)
    assert.equal(s.workerSpawns().length, 0)

    h.systemPreferences.getMediaAccessStatus.mockReturnValueOnce('not-determined')
    let resolveMic: ((v: boolean) => void) | null = null
    h.systemPreferences.askForMediaAccess.mockImplementationOnce(
      () =>
        new Promise<boolean>(resolve => {
          resolveMic = resolve
        })
    )
    h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
    const stoppedDuringMic = h.handlers.get('hermes:live-hud:start')!(s.ev, false)
    const stoppedRejection = assert.rejects(stoppedDuringMic, /was not started/)
    await flush()
    await flush()
    h.handlers.get('hermes:live-hud:stop')!(s.ev)
    assert.equal(s.snaps().at(-1).phase, 'idle')
    resolveMic!(true)
    await stoppedRejection
    assert.equal(s.workerSpawns().length, 0)
    assert.equal(s.snaps().at(-1).phase, 'idle')

    h.systemPreferences.getMediaAccessStatus.mockReturnValueOnce('not-determined')
    h.systemPreferences.askForMediaAccess.mockResolvedValueOnce(true)
    h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
    const p = h.handlers.get('hermes:live-hud:start')!(s.ev, false)
    await flush()
    await flush()
    assert.equal(s.workerSpawns().length, 1)
    s.child.stdout.write(JSON.stringify({ kind: 'ready', text: 'Listening' }) + '\n')
    await p
    s.child.stdout.write(JSON.stringify({ kind: 'closed', text: 'Live session closed' }) + '\n')
    await flush()
    s.child.emit('close', 0, null)
  } finally {
    process.env = saved
  }
})

test('specific errors for non-default profile, seat config exit 2, and missing Python runtime', async () => {
  const nonLocal = setup(() => false)
  await assert.rejects(
    h.handlers.get('hermes:live-hud:start')!(nonLocal.ev, false),
    /local default profile/
  )

  const s = setup()
  h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
  const p = h.handlers.get('hermes:live-hud:start')!(s.ev, false)
  const rejected = assert.rejects(p, /display or desktop configuration/)
  await flush()
  s.child.emit('close', 2, null)
  await rejected

  h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
  const p2 = h.handlers.get('hermes:live-hud:start')!(s.ev, false)
  const rejected2 = assert.rejects(p2, /Python runtime was not found/)
  await flush()
  s.child.emit('error', Object.assign(new Error('spawn /py ENOENT'), { code: 'ENOENT' }))
  await rejected2
})

test('exit 42 means GEMINI_API_KEY is missing from the Hermes .env the worker was given', async () => {
  const s = setup()
  h.dialog.showMessageBox.mockResolvedValueOnce({ response: 1 })
  const p = h.handlers.get('hermes:live-hud:start')!(s.ev, false)
  const rejected = assert.rejects(p, /GEMINI_API_KEY/)
  await flush()
  const env = s.workerSpawns().at(-1)![2].env as NodeJS.ProcessEnv
  s.child.emit('close', 42, null)
  await rejected
  const expected = missingKeyError(`${env.HERMES_HOME}${process.platform === 'win32' ? '\\' : '/'}.env`)
  assert.equal(s.snaps().at(-1).phase, 'error')
  assert.equal(s.snaps().at(-1).error, expected)
  assert.match(expected, /Google Gemini API key/)
  assert.doesNotMatch(expected, /Nous|credits|paid plan/i)
  assert.equal(h.shortcuts.size, 0)
})

test('packaged runtime: payload python or source python, never a launcher or a payload without the worker', () => {
  const yes = () => true
  const base = { env: { A: '1' }, bootstrap: false }
  const bundled = {
    ...base,
    kind: 'python',
    command: '/res/agent-payload/bin/hermes',
    args: [],
    root: '/res/agent-payload/repo',
    ticketCommand: '/res/agent-payload/python/bin/python3',
    ticketEnv: { PYTHONPATH: '/res/agent-payload/repo:/sp' }
  }
  assert.deepEqual(liveHudRuntimeFrom(bundled, yes), {
    python: '/res/agent-payload/python/bin/python3',
    root: '/res/agent-payload/repo',
    env: { A: '1', PYTHONPATH: '/res/agent-payload/repo:/sp' }
  })
  const source = {
    ...base,
    kind: 'python',
    command: '/h/hermes-agent/venv/bin/python',
    args: ['-m', 'hermes_cli.main'],
    root: '/h/hermes-agent'
  }
  assert.equal(liveHudRuntimeFrom(source, yes)?.python, '/h/hermes-agent/venv/bin/python')
  assert.equal(liveHudRuntimeFrom({ ...source, args: ['gateway'] }, yes), null) // launcher, not an interpreter
  assert.equal(liveHudRuntimeFrom({ ...source, bootstrap: true }, yes), null)
  const seen: string[] = []
  assert.equal(
    liveHudRuntimeFrom(bundled, f => (seen.push(f), false)),
    null
  ) // public payload: no worker
  assert.match(seen[0]!.replaceAll('\\', '/'), /agent-payload\/repo\/apps\/desktop\/scripts\/live_hud\.py$/)
})

test('consent and approval dialogs present Hermes Windwalker and disclose Google, never Nous billing', () => {
  const shown = [
    LIVE_HUD_CONSENT_TITLE,
    LIVE_HUD_CONSENT_MESSAGE,
    LIVE_HUD_APPROVAL_TITLE,
    LIVE_HUD_APPROVAL_MESSAGE,
    ...(['darwin', 'win32', 'linux'] as const).flatMap(p => [consentDetail(true, undefined, p), consentDetail(false, undefined, p)])
  ]
  assert.match(LIVE_HUD_CONSENT_MESSAGE, /Hermes Windwalker/)
  assert.deepEqual(shown.filter(s => /nous|credits|\$/i.test(s)), [])
  assert.ok(shown.filter(s => s.length > 200).every(s => /Google's Gemini Live API/.test(s)))
})

// --- Direct control: per-session opt-in from the native consent checkbox only ---

const workerEnv = (s: ReturnType<typeof setup>, i = -1) => s.workerSpawns().at(i)![2].env as NodeJS.ProcessEnv

async function liveRun(s: ReturnType<typeof setup>, consent: object, ...args: unknown[]) {
  h.dialog.showMessageBox.mockResolvedValueOnce(consent)
  const p = h.handlers.get('hermes:live-hud:start')!(s.ev, ...args)
  await flush()
  await flush()
  s.child.stdout.write(JSON.stringify({ kind: 'ready', text: 'Listening' }) + '\n')
  await p
}

async function endRun(s: ReturnType<typeof setup>) {
  s.child.stdout.write(JSON.stringify({ kind: 'closed', text: 'Live session closed' }) + '\n')
  await flush()
  s.child.emit('close', 0, null)
  await flush()
}

test('consent offers an unchecked Direct control checkbox with a full disclosure', async () => {
  const s = setup()
  h.dialog.showMessageBox.mockResolvedValueOnce({ response: 0, checkboxChecked: false })
  await assert.rejects(h.handlers.get('hermes:live-hud:start')!(s.ev, false))
  const options = h.dialog.showMessageBox.mock.calls[0]![0]
  assert.equal(options.checkboxLabel, LIVE_HUD_DIRECT_CHECKBOX)
  assert.equal(options.checkboxChecked, false)
  assert.equal(options.cancelId, 0)
  assert.equal(options.defaultId, 0)
  assert.match(options.detail, /skips individual action approvals/)
  assert.match(options.detail, /including this and other Hermes windows/)
  assert.match(options.detail, /shared/)
  assert.match(options.detail, /Credential prompts still restrict input/)
  assert.match(options.detail, /Stop is always available/)
  assert.match(options.detail, /this session only/)
  assert.match(options.detail, /Stop at any time with Ctrl\+Alt\+Esc/)
})

test('consentGrantsDirect requires Share and start plus a ticked checkbox', () => {
  assert.equal(consentGrantsDirect({ response: 1, checkboxChecked: true }), true)
  assert.equal(consentGrantsDirect({ response: 1, checkboxChecked: false }), false)
  assert.equal(consentGrantsDirect({ response: 1 }), false)
  assert.equal(consentGrantsDirect({ response: 1, checkboxChecked: 'true' }), false)
  assert.equal(consentGrantsDirect({ response: 0, checkboxChecked: true }), false)
  assert.equal(consentGrantsDirect(undefined), false)
})

test('cancel with the box ticked never grants or spawns', async () => {
  const s = setup()
  h.dialog.showMessageBox.mockResolvedValueOnce({ response: 0, checkboxChecked: true })
  await assert.rejects(h.handlers.get('hermes:live-hud:start')!(s.ev, true), /not started/)
  assert.equal(s.workerSpawns().length, 0)
  assert.equal(s.snaps().at(-1).phase, 'idle')
})

test('Stop while consent is open with the box ticked never grants or spawns', async () => {
  const s = setup()
  h.dialog.showMessageBox.mockImplementation(
    (o: any) => new Promise((_r, rej) => o.signal.addEventListener('abort', () => rej(new Error('aborted'))))
  )
  const p = h.handlers.get('hermes:live-hud:start')!(s.ev, false)
  await flush()
  h.shortcuts.get('Control+Alt+Escape')!()
  await assert.rejects(p)
  assert.equal(s.workerSpawns().length, 0)
})

test('ticked checkbox spawns HUD_WINDWALKER_DIRECT=1 and keeps the speak setting', async () => {
  const s = setup()
  await liveRun(s, { response: 1, checkboxChecked: true }, true)
  assert.equal(workerEnv(s).HUD_WINDWALKER_DIRECT, '1')
  assert.equal(workerEnv(s).HUD_SPEAK, '1')
  assert.equal(s.snaps().at(-1).speak, true)
  await endRun(s)
})

test('unticked checkbox spawns HUD_WINDWALKER_DIRECT=0 even if the parent env says 1', async () => {
  const saved = process.env.HUD_WINDWALKER_DIRECT
  process.env.HUD_WINDWALKER_DIRECT = '1'
  try {
    const s = setup()
    await liveRun(s, { response: 1, checkboxChecked: false }, false)
    assert.equal(workerEnv(s).HUD_WINDWALKER_DIRECT, '0')
    assert.equal(workerEnv(s).HUD_SPEAK, '0')
    assert.equal(s.snaps().at(-1).speak, false)
    await endRun(s)
  } finally {
    if (saved === undefined) {
      delete process.env.HUD_WINDWALKER_DIRECT
    } else {
      process.env.HUD_WINDWALKER_DIRECT = saved
    }
  }
})

test('the renderer cannot request direct mode through IPC arguments', async () => {
  const s = setup()
  await liveRun(s, { response: 1 }, { direct: true }, { direct: true, HUD_WINDWALKER_DIRECT: '1' })
  assert.equal(workerEnv(s).HUD_WINDWALKER_DIRECT, '0')
  assert.equal(workerEnv(s).HUD_SPEAK, '0') // a non-boolean speak argument stays off too
  await endRun(s)
  await liveRun(s, { response: 1, checkboxChecked: false }, true, true)
  assert.equal(workerEnv(s).HUD_WINDWALKER_DIRECT, '0')
  assert.equal(workerEnv(s).HUD_SPEAK, '1')
  await endRun(s)
})

test('direct control does not carry over a restart; each session asks again', async () => {
  const s = setup()
  await liveRun(s, { response: 1, checkboxChecked: true }, false)
  assert.equal(workerEnv(s).HUD_WINDWALKER_DIRECT, '1')
  await endRun(s)
  assert.equal(s.snaps().at(-1).phase, 'idle')
  await liveRun(s, { response: 1, checkboxChecked: false }, true)
  assert.equal(workerEnv(s).HUD_WINDWALKER_DIRECT, '0')
  assert.equal(workerEnv(s).HUD_SPEAK, '1')
  // Each start showed its own fresh, unchecked checkbox.
  const consents = h.dialog.showMessageBox.mock.calls.filter((c: any) => c[0].checkboxLabel)
  assert.equal(consents.length, 2)
  assert.ok(consents.every((c: any) => c[0].checkboxChecked === false))
  await endRun(s)
  // A cancelled restart after a direct run spawns nothing.
  await liveRun(s, { response: 1, checkboxChecked: true }, false)
  await endRun(s)
  const spawned = s.workerSpawns().length
  h.dialog.showMessageBox.mockResolvedValueOnce({ response: 0, checkboxChecked: true })
  await assert.rejects(h.handlers.get('hermes:live-hud:start')!(s.ev, false))
  assert.equal(s.workerSpawns().length, spawned)
})

test('standard mode still shows the per-action approval dialog', async () => {
  vi.useFakeTimers({ toFake: ['Date'] })
  const s = setup()
  await liveRun(s, { response: 1, checkboxChecked: false }, false)
  h.dialog.showMessageBox.mockImplementationOnce(async () => {
    vi.setSystemTime(Date.now() + 2000)
    return { response: 1 }
  })
  s.child.stdout.write(JSON.stringify({ kind: 'approve', text: 'Click Save', id: UUID }) + '\n')
  await flush()
  await flush()
  const approval = h.dialog.showMessageBox.mock.calls.at(-1)![0]
  assert.equal(approval.title, LIVE_HUD_APPROVAL_TITLE)
  assert.equal(approval.checkboxLabel, undefined)
  assert.ok(s.written.includes(`approve ${UUID}`))
  await endRun(s)
})