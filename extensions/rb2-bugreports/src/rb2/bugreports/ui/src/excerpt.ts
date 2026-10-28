/**
 * The excerpt preview: what the reviewers will receive, as the server computes it.
 *
 * The server's excerpt policy is the truth (the share and the preview run the same code), so the
 * client never filters anything itself: it asks, folds the answer with the same replay fold that
 * opens a conversation, and shows it.
 */
import { useEffect, useMemo, useState } from 'react'
import {
    foldLog,
    groupTurns,
    HistoryApiError,
    replayEntries,
    type HistoryClient,
    type ReplayTurn,
    type TimelineItem,
    type Turn,
} from '@ragbits/agui'

/** Where the preview comes from. The default calls the route; tests hand in a fake. */
export interface ExcerptPreviewSource {
    /** The turns the server's excerpt of `messageIds` would hold, in `read_conversation` shape. */
    preview(
        conversationId: string,
        messageIds: readonly string[],
        signal?: AbortSignal
    ): Promise<readonly ReplayTurn[]>
}

/** The preview through the history client (`previewReportExcerpt`), and a rejected credential into
 *  the widget's auth-expiry flow like every other call the plugin makes. */
export function historyExcerptPreview(
    client: Pick<HistoryClient, 'previewReportExcerpt'>,
    onAuthError?: () => void
): ExcerptPreviewSource {
    return {
        async preview(conversationId, messageIds, signal) {
            try {
                return (await client.previewReportExcerpt(conversationId, [...messageIds], signal)).turns
            } catch (error) {
                if (error instanceof HistoryApiError && error.status === 401) onAuthError?.()
                throw error
            }
        },
    }
}

/** The timeline items of previewed turns, folded by the replay code that opens a conversation. */
export function foldPreview(turns: readonly ReplayTurn[]): TimelineItem[] {
    return foldLog(replayEntries(turns)).items
}

export type PreviewState =
    | { status: 'idle' }
    | { status: 'loading' }
    | { status: 'error'; error: unknown }
    | { status: 'ready'; items: TimelineItem[]; turns: Turn[] }

/**
 * Fetch the preview of `messageIds` while there are any; a new selection cancels the request in
 * flight, and an answer that arrives after all is dropped, so it cannot overwrite the newer one.
 * `retry` asks again after a failure. With no `source` (the app shares no excerpts) it stays idle.
 */
export function useExcerptPreview(
    source: ExcerptPreviewSource | null,
    conversationId: string | null,
    messageIds: readonly string[]
): { state: PreviewState; retry: () => void } {
    const key =
        source === null || conversationId === null || messageIds.length === 0
            ? ''
            : `${conversationId}\n${messageIds.join('\n')}`
    const [attempt, setAttempt] = useState(0)
    const [result, setResult] = useState<{ key: string; attempt: number; state: PreviewState }>()

    useEffect(() => {
        if (key === '' || source === null || conversationId === null) return
        const controller = new AbortController()
        source
            .preview(conversationId, messageIds, controller.signal)
            .then((turns) => {
                if (controller.signal.aborted) return
                const items = foldPreview(turns)
                setResult({ key, attempt, state: { status: 'ready', items, turns: groupTurns(items) } })
            })
            .catch((error: unknown) => {
                if (!controller.signal.aborted) setResult({ key, attempt, state: { status: 'error', error } })
            })
        return () => controller.abort()
        // `messageIds` is covered by `key`; a new array with the same ids must not refetch.
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [source, conversationId, key, attempt])

    const state = useMemo<PreviewState>(() => {
        if (key === '') return { status: 'idle' }
        // An answer for another selection is stale: show loading, never the old excerpt.
        if (result?.key === key && result.attempt === attempt) return result.state
        return { status: 'loading' }
    }, [key, result, attempt])

    return { state, retry: () => setAttempt((n) => n + 1) }
}

/** What an item of the preview is beyond the messages themselves, in words; `null` for the
 *  messages and for the run's own lifecycle, which says nothing the messages do not. */
function extraOf(item: TimelineItem): string | null {
    switch (item.kind) {
        case 'user':
            return item.attachments?.length ? 'attachments' : null
        case 'text':
        case 'step':
        case 'compaction':
            return null
        case 'tool':
            return 'tool names'
        case 'error':
            return 'error messages'
        case 'reasoning':
            return 'reasoning'
        case 'image':
        case 'artifact':
            return 'generated files'
        case 'reference':
            return 'sources'
        default:
            return 'other details of the agent’s work'
    }
}

/**
 * The sentence under the preview, written from what the preview actually holds: the default
 * excerpt is text only, and an app that widens it is told as much to the person consenting.
 */
export function describeExcerpt(items: readonly TimelineItem[]): string {
    const extras = [...new Set(items.map(extraOf).filter((extra): extra is string => extra !== null))]
    if (extras.length === 0) {
        return 'Only the messages are shared: no reasoning, tool details, files or attachments.'
    }
    return `The messages are shared, and also ${extras.join(', ')}. Nothing else from the conversation is.`
}
