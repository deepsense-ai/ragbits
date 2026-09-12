/**
 * Inline notice for one entry a turn saved: the `memory.saved` CUSTOM event's face. Shows the
 * stored text rather than hiding it behind a tooltip — the write already happened, so the only
 * useful thing to offer is seeing exactly what landed and being able to undo it.
 */
import { useState } from 'react'
import type { CustomItem } from '@ragbits/agui'
import { boundMemoryClient } from './api'

type State = 'saved' | 'deleting' | 'deleted' | 'failed'

export function MemorySavedNotice({ item }: { item: CustomItem }) {
    const value = (item.data ?? {}) as { memory_id?: unknown; summary?: unknown; action?: unknown }
    const memoryId = typeof value.memory_id === 'string' ? value.memory_id : null
    const summary = typeof value.summary === 'string' ? value.summary : null
    const [state, setState] = useState<State>('saved')
    if (memoryId === null || summary === null) return null

    const remove = async () => {
        const client = boundMemoryClient()
        if (!client) return
        setState('deleting')
        try {
            await client.remove(memoryId)
            setState('deleted')
        } catch {
            setState('failed')
        }
    }
    const label = value.action === 'update' ? 'Updated in your memory' : 'Saved to your memory'

    return (
        <div
            data-testid="memory-saved-notice"
            data-state={state}
            className="my-1 flex w-full items-center gap-2 rounded-md border border-line px-2 py-1 text-xs text-ink-muted"
        >
            <span className="shrink-0 font-medium">{label}:</span>
            <span className="min-w-0 flex-1 break-words">
                {state === 'deleted' ? <span className="line-through">{summary}</span> : summary}
            </span>
            {state === 'deleted' ? (
                <span className="shrink-0">Removed</span>
            ) : (
                <button
                    type="button"
                    className="agui-button"
                    data-variant="light"
                    data-size="sm"
                    disabled={state === 'deleting'}
                    onClick={() => void remove()}
                >
                    {state === 'failed' ? 'Retry' : 'Delete'}
                </button>
            )}
        </div>
    )
}
