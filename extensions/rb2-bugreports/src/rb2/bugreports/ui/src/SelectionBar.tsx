/**
 * The bar above the composer while the reader picks the turns to report. The checkboxes are the
 * transcript's own (the widget's selection seam); this is where the set is counted, bulk-changed,
 * and where the flow moves on or is called off.
 */
import { useEffect, useRef } from 'react'
import { MAX_SELECTED } from './selection'

export interface SelectionBarProps {
    count: number
    /** Some turns of the conversation cannot be included. */
    hasUnselectable: boolean
    onAll: () => void
    onLast: () => void
    onNone: () => void
    onCancel: () => void
    onNext: () => void
}

const QUICK = [
    ['All', 'onAll'],
    ['Last', 'onLast'],
    ['None', 'onNone'],
] as const

export function SelectionBar(props: SelectionBarProps) {
    const { count, hasUnselectable, onCancel, onNext } = props
    const regionRef = useRef<HTMLElement>(null)
    // Focus lands on the bar when selecting starts or the reader comes back from the panel, so a
    // keyboard or screen-reader user is told where they are and Tab reaches the controls.
    useEffect(() => regionRef.current?.focus(), [])
    // Esc leaves the mode, unless something else (an open menu) already took the key.
    useEffect(() => {
        const onKeyDown = (event: KeyboardEvent) => {
            if (event.key === 'Escape' && !event.defaultPrevented) onCancel()
        }
        document.addEventListener('keydown', onKeyDown)
        return () => document.removeEventListener('keydown', onKeyDown)
    }, [onCancel])

    return (
        <section
            ref={regionRef}
            tabIndex={-1}
            aria-label="Choose the messages to report"
            data-testid="bugreports-selection-bar"
            className="rounded-lg border border-accent bg-surface px-3 py-2.5 text-sm shadow-sm focus-visible:outline-2 focus-visible:outline-accent"
        >
            <p className="text-ink">
                Select the messages to include <span className="text-ink-muted">(optional)</span>
                <span className="text-ink-muted" role="status">
                    {'\u00a0·\u00a0'}
                    {count === 1 ? '1 selected' : `${count} selected`}
                </span>
            </p>
            {hasUnselectable && (
                <p className="mt-0.5 text-xs text-ink-muted">
                    Older messages with an unavailable checkbox cannot be included.
                </p>
            )}
            {count >= MAX_SELECTED && (
                <p className="mt-0.5 text-xs text-ink-muted">A report can include up to {MAX_SELECTED} messages.</p>
            )}
            <div className="mt-2 flex flex-wrap items-center gap-2">
                <div className="flex gap-1.5" role="group" aria-label="Quick selection">
                    {QUICK.map(([label, action]) => (
                        <button
                            key={label}
                            type="button"
                            onClick={() => props[action]()}
                            className="agui-button"
                            data-variant="bordered"
                            data-size="sm"
                        >
                            {label}
                        </button>
                    ))}
                </div>
                <div className="ml-auto flex gap-2">
                    <button type="button" onClick={onCancel} className="agui-button" data-variant="light" data-size="sm">
                        Cancel
                    </button>
                    <button type="button" onClick={onNext} className="agui-button" data-variant="solid" data-size="sm">
                        Next
                    </button>
                </div>
            </div>
        </section>
    )
}
