import { useEffect, useState } from 'react'

/** `m:ss`, or `h:mm:ss` from one hour. */
export function formatClock(totalSeconds: number): string {
  const s = Math.max(0, Math.floor(totalSeconds))
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  const ss = String(s % 60).padStart(2, '0')

  return h > 0 ? `${h}:${String(m).padStart(2, '0')}:${ss}` : `${m}:${ss}`
}

/** Human session limit: `2 hours`, `1 hour`, `90 minutes`. */
export function formatLimit(totalSeconds: number): string {
  const minutes = Math.round(totalSeconds / 60)

  if (minutes >= 60 && minutes % 60 === 0) {
    const hours = minutes / 60

    return `${hours} hour${hours === 1 ? '' : 's'}`
  }

  return `${minutes} minute${minutes === 1 ? '' : 's'}`
}

/** `$0.023` below ten cents (sub-cent pricing stays visible), else `$0.12`. */
export function formatUsd(amount: number): string {
  const digits = amount < 0.1 ? 3 : 2

  return `$${amount.toFixed(digits)}`
}

/** Whole seconds since `startedAt`, ticking once a second; 0 when not started. */
export function useElapsedSeconds(startedAt: number | null): number {
  const [now, setNow] = useState(() => Date.now())

  useEffect(() => {
    if (startedAt === null) {
      return
    }

    setNow(Date.now())
    const id = setInterval(() => setNow(Date.now()), 1000)

    return () => clearInterval(id)
  }, [startedAt])

  return startedAt === null ? 0 : Math.max(0, Math.floor((now - startedAt) / 1000))
}
