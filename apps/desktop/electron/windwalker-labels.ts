import { BrowserWindow, screen } from 'electron'

// A label is never a Hermes renderer. No preload, permissions, scripts, links or focus.
export function windwalkerLabels() {
  const labels = new Map<BrowserWindow, ReturnType<typeof setTimeout>>()
  function remove(win: BrowserWindow) {
    clearTimeout(labels.get(win))
    labels.delete(win)
    if (!win.isDestroyed()) {
      win.destroy()
    }
  }
  function clear() {
    for (const win of labels.keys()) {
      remove(win)
    }
  }
  function show(x: number, y: number, text: string) {
    if (
      !Number.isInteger(x) ||
      !Number.isInteger(y) ||
      x < 0 ||
      x > 1000 ||
      y < 0 ||
      y > 1000 ||
      typeof text !== 'string' ||
      !text.trim() ||
      text.length > 120 ||
      /[\p{Cc}\p{Cf}]/u.test(text)
    ) {
      return
    }
    const displays = screen.getAllDisplays().map(d => d.bounds)
    const left = Math.min(...displays.map(d => d.x))
    const top = Math.min(...displays.map(d => d.y))
    const px = left + Math.round((x * (Math.max(...displays.map(d => d.x + d.width)) - left - 1)) / 1000)
    const py = top + Math.round((y * (Math.max(...displays.map(d => d.y + d.height)) - top - 1)) / 1000)
    const b = screen.getDisplayNearestPoint({ x: px, y: py }).bounds
    const width = Math.min(b.width, 352)
    const height = Math.min(b.height, 172)
    const right = px > b.x + b.width / 2
    const above = py > b.y + b.height / 2
    const clamp = (n: number, min: number, max: number) => Math.min(max, Math.max(n, min))
    const win = new BrowserWindow({
      title: 'Windwalker label',
      width,
      height,
      x: clamp(px - (right ? width - 10 : 10), b.x, b.x + b.width - width),
      y: clamp(py - (above ? height - 10 : 10), b.y, b.y + b.height - height),
      transparent: true,
      backgroundColor: '#00000000',
      frame: false,
      focusable: false,
      show: false,
      resizable: false,
      movable: false,
      skipTaskbar: true,
      hasShadow: false,
      alwaysOnTop: true,
      webPreferences: { sandbox: true, contextIsolation: true, nodeIntegration: false, javascript: false }
    })
    win.setIgnoreMouseEvents(true)
    win.setAlwaysOnTop(true, 'floating')
    win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }))
    const safe = text.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;')
    const html = `<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'"><title>Windwalker label</title><style>
      body{margin:0;overflow:hidden;background:transparent;color:white;font:600 17px/1.26 system-ui}
      i,div{position:absolute;${right ? 'right' : 'left'}:3px;${above ? 'bottom' : 'top'}:3px}
      i{width:10px;height:10px;background:#82f6d4;border:2px solid #092e2b;border-radius:50%;box-shadow:0 0 0 3px #83ffdb55}
      div{margin:14px 17px;padding:10px 15px 12px;max-width:282px;overflow-wrap:anywhere;background:#0c191efa;border:1px solid #82f6d4;border-radius:14px;box-shadow:0 4px 10px #0005}
      b{display:block;font:700 10px/1.5 system-ui;letter-spacing:1.8px;color:#82f6d4;margin-bottom:3px}
    </style><i></i><div><b>WINDWALKER</b><span dir="auto">${safe}</span></div>`
    const oldest = labels.keys().next().value
    if (labels.size >= 5 && oldest) {
      remove(oldest)
    }
    labels.set(
      win,
      setTimeout(() => remove(win), 20000)
    )
    win.once('ready-to-show', () => {
      if (labels.has(win)) {
        win.showInactive()
      }
    })
    void win.loadURL('data:text/html;charset=utf-8,' + encodeURIComponent(html)).catch(() => remove(win))
  }
  return { show, clear }
}
