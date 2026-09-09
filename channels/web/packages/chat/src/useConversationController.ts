import { useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { HistoryClient } from '@ragbits/agui'
import { ConversationController } from './conversationController'
import type { ChatPlugin } from './plugins'

const subscribeToNothing = () => () => {}
const noSnapshot = () => null

/** Resource acquisition belongs to the effect: StrictMode cleanup/setup gets a fresh controller. */
export function useConversationController({
    url, baseUrl, token, variant, hostPlugins, onAuthError, getForwardedProps,
}: {
    url: string
    baseUrl: string
    token?: string
    variant: 'full' | 'embedded'
    hostPlugins: ChatPlugin[]
    onAuthError?: () => void
    getForwardedProps?: () => Record<string, unknown>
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
        const historyClient = new HistoryClient({ baseUrl, headers })
        const controller = new ConversationController({
            url, headers, history: historyClient,
            plugins: latest.current.hostPlugins,
            shareAuth: variant === 'full' ? 'sign-in' : 'expire',
            onAuthError: () => latest.current.onAuthError?.(),
            getForwardedProps: () => latest.current.getForwardedProps?.() ?? {},
        })
        setOwner({ controller, historyClient, headers })
        return () => controller.dispose()
    }, [url, baseUrl, token, variant])

    const state = useSyncExternalStore(
        owner?.controller.subscribe ?? subscribeToNothing,
        owner?.controller.getState ?? noSnapshot,
        owner?.controller.getState ?? noSnapshot
    )
    return owner && state ? { ...owner, state } : null
}
