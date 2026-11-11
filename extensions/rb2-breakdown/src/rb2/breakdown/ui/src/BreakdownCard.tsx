import type { CustomItem } from '@ragbits/agui'
import { asBreakdownEvent } from './api'
import { openCanvas, useCanvasState } from './canvasState'

/** A change to a breakdown in the transcript: which one, what changed this turn, and the way into the canvas. */
export function BreakdownCard({ item }: { item: CustomItem }) {
    const change = asBreakdownEvent(item.data)
    const open = useCanvasState((state) => state.open)
    if (!change) return null
    const changes = (item.data as { changes?: string[] }).changes ?? [change.change]
    return (
        <div className="breakdown-card" data-testid="breakdown-card">
            <span className="breakdown-card-mark" aria-hidden="true">
                <BreakdownIcon />
            </span>
            <span className="breakdown-card-body">
                <span className="breakdown-card-title">{change.title}</span>
                <span className="breakdown-card-meta">{changes.join(' · ')}</span>
            </span>
            <button type="button" className="breakdown-button" disabled={open} onClick={openCanvas}>
                {open ? 'Showing' : 'Open breakdown'}
            </button>
        </div>
    )
}

export function BreakdownIcon() {
    return (
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
            <rect x="3" y="3" width="18" height="6" rx="1.5" />
            <path d="M7 9v4h-2.5M17 9v4h2.5M12 9v8" strokeLinecap="round" />
            <rect x="2" y="13" width="5" height="4" rx="1" />
            <rect x="9.5" y="17" width="5" height="4" rx="1" />
            <rect x="17" y="13" width="5" height="4" rx="1" />
        </svg>
    )
}
