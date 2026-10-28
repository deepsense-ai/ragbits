/**
 * Inline notice for one entry a turn saved: the `memory.saved` CUSTOM event's face. Shows the
 * stored text rather than hiding it behind a tooltip — the write already happened, so the only
 * useful thing to offer is seeing exactly what landed and being able to undo it. An entry already
 * gone when Delete is pressed (removed in the panel, or a restored notice) reads as removed.
 */
import { useState } from 'react'
import { ApiResponseError, type CustomItem } from '@ragbits/agui'
import { COPY } from './copy'
import type { MemoryClient } from './api'
import { useMemoryWidget } from './widget'

type State = 'saved' | 'deleting' | 'deleted' | 'failed'

export function MemorySavedNotice({ item, client: suppliedClient }: { item: CustomItem; client?: MemoryClient }) {
    const { client } = useMemoryWidget(suppliedClient)
    const value = (item.data ?? {}) as { memory_id?: unknown; summary?: unknown; action?: unknown }
    const memoryId = typeof value.memory_id === 'string' ? value.memory_id : null
    const summary = typeof value.summary === 'string' ? value.summary : null
    const [state, setState] = useState<State>('saved')
    if (memoryId === null || summary === null) return null

    const remove = async () => {
        if (!client) return
        setState('deleting')
        try {
            await client.remove(memoryId)
            setState('deleted')
        } catch (failure) {
            setState(failure instanceof ApiResponseError && failure.status === 404 ? 'deleted' : 'failed')
        }
    }
    const label = value.action === 'update' ? COPY.saved.updated : COPY.saved.created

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
                <span className="shrink-0">{COPY.saved.removed}</span>
            ) : (
                <button
                    type="button"
                    className="agui-button"
                    data-variant="light"
                    data-size="sm"
                    disabled={!client || state === 'deleting'}
                    onClick={() => void remove()}
                >
                    {state === 'failed' ? COPY.saved.retry : COPY.saved.delete}
                </button>
            )}
        </div>
    )
}
