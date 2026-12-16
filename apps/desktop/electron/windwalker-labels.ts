import { BrowserWindow, screen } from 'electron'

type Rect = { x: number; y: number; width: number; height: number }

// Worker coordinates are 0..1000 over the captured virtual desktop. Electron's display
// bounds are DIP; on X11 one global scale factor applies, so mapping over the DIP union
// is exact. Result is always inside a real display (gaps snap to the nearest one).
export function labelPoint(x: number, y: number, displays: Rect[]) {
  const left = Math.min(...displays.map(d => d.x))
  const top = Math.min(...displays.map(d => d.y))
  const right = Math.max(...displays.map(d => d.x + d.width))
  const bottom = Math.max(...displays.map(d => d.y + d.height))
  const px = left + Math.round((x * (right - left - 1)) / 1000)
  const py = top + Math.round((y * (bottom - top - 1)) / 1000)
  const inside = displays.find(d => px >= d.x && px < d.x + d.width && py >= d.y && py < d.y + d.height)
  if (inside) {
    return { x: px, y: py }
  }
  const dist = (d: Rect) =>
    Math.hypot(Math.max(d.x - px, 0, px - (d.x + d.width - 1)), Math.max(d.y - py, 0, py - (d.y + d.height - 1)))
  const d = displays.reduce((a, b) => (dist(b) < dist(a) ? b : a))
  return {
    x: Math.min(d.x + d.width - 1, Math.max(d.x, px)),
    y: Math.min(d.y + d.height - 1, Math.max(d.y, py))
  }
}

// Which displays the worker's 0..1000 space covers. X11 captures the whole root (every
// monitor); the native macOS/Windows lane captures only the primary display, so mapping
// over the union would drift labels onto the wrong monitor.
export function labelSpace(platform: string, all: Rect[], primary: Rect): Rect[] {
  return platform === 'linux' && all.length ? all : [primary]
}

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
    const displays = labelSpace(
      process.platform,
      screen.getAllDisplays().map(d => d.bounds),
      screen.getPrimaryDisplay().bounds
    )
    if (!displays.length || displays.some(d => d.width <= 0 || d.height <= 0)) {
      return
    }
    const { x: px, y: py } = labelPoint(x, y, displays)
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
      minimizable: false,
      maximizable: false,
      fullscreenable: false,
      closable: false,
      webPreferences: {
        sandbox: true,
        contextIsolation: true,
        nodeIntegration: false,
        javascript: false,
        devTools: false,
        spellcheck: false,
        partition: 'windwalker-labels' // in-memory; never the app session
      }
    })
    win.webContents.session.setPermissionRequestHandler((_wc, _p, cb) => cb(false))
    win.webContents.session.setPermissionCheckHandler(() => false)
    win.webContents.on('will-navigate', e => e.preventDefault())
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
