import type { CustomItem } from '@ragbits/agui'
import { asPlanEvent } from './api'
import { openCanvas, useCanvasState } from './canvasState'

/** A change to the plan in the transcript: which plan, what changed this turn, and the way into the canvas. */
export function PlanCard({ item }: { item: CustomItem }) {
    const change = asPlanEvent(item.data)
    const open = useCanvasState((state) => state.open)
    if (!change) return null
    const changes = (item.data as { changes?: string[] }).changes ?? [change.change]
    return (
        <div className="planner-card" data-testid="planner-card">
            <span className="planner-card-mark" aria-hidden="true">
                <PlanIcon />
            </span>
            <span className="planner-card-body">
                <span className="planner-card-title">{change.title}</span>
                <span className="planner-card-meta">{changes.join(' · ')}</span>
            </span>
            <button type="button" className="planner-button" disabled={open} onClick={openCanvas}>
                {open ? 'Showing' : 'Open plan'}
            </button>
        </div>
    )
}

export function PlanIcon() {
    return (
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8">
            <rect x="3" y="4" width="18" height="16" rx="2" />
            <path d="M8 9h8M8 13h8M8 17h5" strokeLinecap="round" />
        </svg>
    )
}
