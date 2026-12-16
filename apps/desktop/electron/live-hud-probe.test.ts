import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import { PassThrough } from 'node:stream'

import { afterEach, beforeEach, test, vi } from 'vitest'

const h = vi.hoisted(() => {
  const handlers = new Map<string, (...a: any[]) => any>()
  return {
    handlers,
    dialog: { showMessageBox: vi.fn() },
    spawn: vi.fn(),
    shortcuts: new Map<string, () => void>()
  }
})

vi.mock('electron', () => ({
  app: { isPackaged: false, on: vi.fn() },
  BrowserWindow: Object.assign(vi.fn(), { fromWebContents: () => null }),
  screen: { getAllDisplays: () => [], getDisplayNearestPoint: () => ({ bounds: { x: 0, y: 0, width: 1, height: 1 } }) },
  dialog: h.dialog,
  globalShortcut: {
    register: (k: string, f: () => void) => (h.shortcuts.set(k, f), true),
    unregister: (k: string) => h.shortcuts.delete(k)
  },
  ipcMain: {
    on: (c: string, f: any) => h.handlers.set(c, f),
    handle: (c: string, f: any) => h.handlers.set(c, f)
  }
}))
vi.mock('node:child_process', () => ({ spawn: h.spawn }))

import { isApprovalId, liveHudEnabled, registerLiveHud } from './live-hud-probe'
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

function setup() {
  const wc = sender()
  const win: any = Object.assign(new EventEmitter(), { webContents: wc, isDestroyed: () => false })
  registerLiveHud(
    () => win,
    () => null,
    '/r',
    '/h',
    () => true
  )
  const ev = { sender: wc, senderFrame: wc.mainFrame }
  const child: any = new EventEmitter()
  child.stdin = new PassThrough()
  child.stdout = new PassThrough()
  child.stderr = new PassThrough()
  child.kill = vi.fn()
  const written: string[] = []
  child.stdin.on('data', (d: Buffer) => written.push(...d.toString().trim().split('\n')))
  h.spawn.mockReturnValue(child)
  const snaps = () =>
    wc.send.mock.calls.filter((c: any) => c[1].kind === 'snapshot').map((c: any) => JSON.parse(c[1].text))
  return { wc, ev, child, written, snaps }
}

const flush = () => new Promise(r => setImmediate(r))

beforeEach(() => {
  Object.assign(process.env, seat)
  vi.spyOn(process, 'platform', 'get').mockReturnValue('linux')
  h.handlers.clear()
  h.shortcuts.clear()
  h.spawn.mockReset()
  h.dialog.showMessageBox.mockReset()
})
afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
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
  vi.advanceTimersByTime(4000)
  assert.deepEqual(s.child.kill.mock.calls[0], ['SIGTERM'])
  vi.advanceTimersByTime(2000)
  assert.deepEqual(s.child.kill.mock.calls[1], ['SIGKILL'])
  s.child.emit('exit', null)
  assert.equal(s.snaps().at(-1).phase, 'error')
  assert.match(s.snaps().at(-1).error, /check usage/)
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
  s.child.emit('exit', 1)
  assert.equal(s.snaps().at(-1).phase, 'error')
})