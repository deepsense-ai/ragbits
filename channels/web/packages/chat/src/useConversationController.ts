import { useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { HistoryClient } from '@ragbits/agui'
import { ConversationController } from './conversationController'
import type { ChatPlugin } from './plugins'
import { KeptTitlesHistoryClient, indexedDbTranscripts } from './localTranscripts'

const subscribeToNothing = () => () => {}
const noSnapshot = () => null

/** Resource acquisition belongs to the effect: StrictMode cleanup/setup gets a fresh controller. */
export function useConversationController({
    url, baseUrl, token, variant, hostPlugins, onAuthError, getForwardedProps, localTranscripts = false,
}: {
    url: string
    baseUrl: string
    token?: string
    variant: 'full' | 'embedded'
    hostPlugins: ChatPlugin[]
    onAuthError?: () => void
    getForwardedProps?: (run: { resume: boolean }) => Record<string, unknown>
    /** Keep this browser's own turns in IndexedDB (ADR 0159). */
    localTranscripts?: boolean
}) {
    const latest = useRef({ hostPlugins, onAuthError, getForwardedProps })
    latest.current = { hostPlugins, onAuthError, getForwardedProps }
    const [owner, setOwner] = useState<{
        controller: ConversationController
        historyClient: HistoryClient
        headers?: Record<string, string>
    } | null>(null)

    useEffect(() => {
        const headers = token ? { Authorization: `Bearer ${token}` } : undefined
        // With local transcripts on, the conversation list shows the titles this browser kept.
        const historyClient: HistoryClient = localTranscripts
            ? new KeptTitlesHistoryClient({ baseUrl, headers }, (): ConversationController => controller)
            : new HistoryClient({ baseUrl, headers })
        const controller: ConversationController = new ConversationController({
            url, headers, history: historyClient,
            plugins: latest.current.hostPlugins,
            shareAuth: variant === 'full' ? 'sign-in' : 'expire',
            onAuthError: () => latest.current.onAuthError?.(),
            getForwardedProps: (run) => latest.current.getForwardedProps?.(run) ?? {},
            transcripts: localTranscripts ? indexedDbTranscripts(baseUrl) : null,
        })
        setOwner({ controller, historyClient, headers })
        return () => controller.dispose()
    }, [url, baseUrl, token, variant, localTranscripts])

    const state = useSyncExternalStore(
        owner?.controller.subscribe ?? subscribeToNothing,
        owner?.controller.getState ?? noSnapshot,
        owner?.controller.getState ?? noSnapshot
    )
    return owner && state ? { ...owner, state } : null
}
