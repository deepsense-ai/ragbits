import type { WindowStats, Workflow } from './types'

export function relativeTime(
  iso: string | null,
  now: number = Date.now(),
): string {
  if (!iso) return '—'
  const seconds = Math.max(
    0,
    Math.floor((now - new Date(iso).getTime()) / 1000),
  )
  if (seconds < 60) return `${seconds}s ago`
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return `${minutes}m ago`
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return `${hours}h ago`
  const days = Math.floor(hours / 24)
  if (days < 7) return `${days}d ago`
  return `${Math.floor(days / 7)}w ago`
}

export interface SuccessRate {
  /** null when the window has no success/failure runs to rate. */
  rate: number | null
  /** successful + failed runs in the window. */
  volume: number
}

export function successRate(window: WindowStats): SuccessRate {
  const volume = window.successful + window.failed
  return { rate: volume === 0 ? null : window.successful / volume, volume }
}

/** Status color for a success rate: green >=90%, amber 70-90%, red <70%, grey when no data. */
export function rateColor(
  rate: number | null,
): 'success' | 'warning' | 'danger' | 'default' {
  if (rate === null) return 'default'
  if (rate >= 0.9) return 'success'
  if (rate >= 0.7) return 'warning'
  return 'danger'
}

export function formatRate({ rate, volume }: SuccessRate): string {
  if (rate === null) return '—'
  return `${Math.round(rate * 100)}% · ${volume}`
}

type WindowKey = 'window_24h' | 'window_7d'

/** Sum a stats window across all workflows into a single project-wide window. */
export function aggregateWindow(
  workflows: Workflow[],
  key: WindowKey,
): WindowStats {
  return workflows.reduce(
    (acc, workflow) => ({
      successful: acc.successful + workflow.stats[key].successful,
      failed: acc.failed + workflow.stats[key].failed,
    }),
    { successful: 0, failed: 0 },
  )
}

/** Count workflows whose 24h success rate is in the danger band (<70%). */
export function countFailing(workflows: Workflow[]): number {
  return workflows.filter((workflow) => {
    const { rate } = successRate(workflow.stats.window_24h)
    return rate !== null && rate < 0.7
  }).length
}
