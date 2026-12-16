import { useEffect, useState } from 'react'

/** `m:ss`. */
export function formatClock(totalSeconds: number): string {
  const s = Math.max(0, Math.floor(totalSeconds))

  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`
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
