import { type ChildProcessWithoutNullStreams, spawn } from 'node:child_process'
import { createInterface } from 'node:readline'

import { app, type BrowserWindow, globalShortcut, ipcMain } from 'electron'

import { windwalkerLabels } from './windwalker-labels'

// Deliberately unavailable to packaged apps. The external harness owns a private X seat.
export function registerLiveHud(
  main: () => BrowserWindow | null,
  hud: () => BrowserWindow | null,
  root: string,
  home: string,
  local: (id: number) => boolean
) {
  const escape = 'Control+Alt+Escape'
  const python = process.env.HERMES_DESKTOP_PYTHON
  const enabled =
    !app.isPackaged &&
    !!python &&
    !!process.env.HUD_QA &&
    process.env.DISPLAY === ':187' &&
    process.platform === 'linux'
  const labels = windwalkerLabels()
  let paused = false
  let ready = false
  let worker: ChildProcessWithoutNullStreams | undefined
  const owned = (e: Electron.IpcMainEvent | Electron.IpcMainInvokeEvent) =>
    enabled && e.senderFrame === e.sender.mainFrame && [main(), hud()].some(win => win?.webContents === e.sender)
  const notify = (kind: string, text = '') => {
    if (kind === 'ready') {
      ready = true
    }
    if (kind === 'stopped') {
      ready = false
    }
    for (const w of [main(), hud()]) {
      if (w && !w.isDestroyed()) {
        w.webContents.send('hermes:live-hud:event', { kind, text })
      }
    }
  }
  const stop = () => {
    if (!worker) {
      return
    }
    labels.clear()
    paused = false
    const old = worker
    globalShortcut.unregister(escape)
    worker = undefined
    old.kill('SIGTERM')
    notify('stopped')
  }
  ipcMain.on('hermes:live-hud:enabled', e => {
    e.returnValue = enabled
  })
  ipcMain.on('hermes:live-hud:subscribe', e => {
    if (owned(e) && worker && ready) {
      e.sender.send('hermes:live-hud:event', { kind: 'ready', text: 'Listening' })
    }
  })
  ipcMain.handle('hermes:live-hud:start', async (e, speak: boolean = false) => {
    if (!owned(e) || !local(e.sender.id) || !python) {
      throw new Error('Live HUD unavailable')
    }
    if (worker) {
      throw new Error('Windwalker is already running.')
    }
    if (!globalShortcut.register(escape, stop)) {
      throw new Error('Ctrl+Alt+Esc is unavailable. Free the shortcut before starting Windwalker.')
    }
    let child: ChildProcessWithoutNullStreams
    try {
      child = spawn(python, ['-u', '-m', 'apps.desktop.scripts.live_hud', '--desktop'], {
        cwd: root,
        env: {
          ...process.env,
          HERMES_HOME: process.env.HUD_AUTH_HOME || home,
          HUD_SPEAK: speak === true ? '1' : '0',
          HUD_OWNER_PID: String(process.pid)
        },
        stdio: 'pipe',
        windowsHide: true
      })
    } catch (error) {
      globalShortcut.unregister(escape)
      throw error
    }
    worker = child
    child.stdin.on('error', () => {})
    child.stderr.pipe(process.stderr, { end: false })
    const finish = () => {
      if (worker === child) {
        stop()
      }
    }
    child.once('error', finish)
    child.once('exit', code => {
      if (worker !== child) {
        return
      }
      finish()
      if (code === 42) {
        notify('error', 'Live HUD requires a verified paid Nous Portal subscription.')
      } else if (code) {
        notify('error', 'Live HUD could not start or lost its connection.')
      }
    })
    const overlay = hud()
    e.sender.once('destroyed', finish)
    overlay?.once('closed', finish)
    overlay?.once('hide', finish)
    child.once('close', () => {
      e.sender.removeListener('destroyed', finish)
      overlay?.removeListener('closed', finish)
      overlay?.removeListener('hide', finish)
    })
    return new Promise<void>((resolve, reject) => {
      child.once('error', reject)
      child.once('exit', code =>
        reject(
          new Error(
            code === 42
              ? 'Live HUD requires a verified paid Nous Portal subscription.'
              : 'Live HUD stopped before connecting.'
          )
        )
      )
      createInterface({ input: child.stdout }).on('line', line => {
        if (worker !== child) {
          return
        }
        try {
          const msg = JSON.parse(line)
          if (msg.kind === 'label') {
            if (ready && !paused) {
              labels.show(msg.x, msg.y, msg.text)
            }
            return
          }
          if (msg.kind === 'clear' || (msg.kind === 'status' && msg.text?.startsWith('Paused'))) {
            labels.clear()
          }
          if (msg.kind === 'clear') {
            return
          }
          if (msg.kind === 'ready') {
            resolve()
          }
          if (typeof msg.kind === 'string' && typeof msg.text === 'string') {
            notify(msg.kind, msg.text)
          }
        } catch {
          /* non-protocol driver output */
        }
      })
    })
  })
  ipcMain.on('hermes:live-hud:stop', e => {
    if (owned(e)) {
      stop()
    }
  })
  ipcMain.on('hermes:live-hud:pause', (e, value) => {
    if (owned(e) && worker) {
      paused = !!value
      if (paused) {
        labels.clear()
      }
      worker?.stdin.write(paused ? 'pause\n' : 'resume\n')
    }
  })
  app.on('before-quit', stop)
}
