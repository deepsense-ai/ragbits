/**
 * What an event renderer needs from the chat widget it renders in: the memory client, the widget's
 * pending-proposals store and the open conversation. A renderer gets
 * only its event item, so it reaches these through the plugin context; outside a widget (a test,
 * a host composing the card itself) the caller supplies the client.
 */
import { useMemo, useSyncExternalStore } from 'react'
import type { ChatStore } from '@ragbits/agui'
import { useChatPluginContext } from '@ragbits/chat'
import { createMemoryClient, parseMemoryConfig, type MemoryClient } from './api'
import { ProposalStore, proposalStoreFor } from './pending'

export interface MemoryWidget {
    client: MemoryClient | null
    pending: ProposalStore
    conversationId: string | null
}

const noSubscription = () => () => {}

function useChat<T>(chat: ChatStore | null, select: (chat: ChatStore) => T, fallback: T): T {
    const read = () => (chat ? select(chat) : fallback)
    return useSyncExternalStore(chat ? chat.subscribe : noSubscription, read, read)
}

export function useMemoryWidget(suppliedClient?: MemoryClient): MemoryWidget {
    const ctx = useChatPluginContext('memory')
    const apiUrl = ctx?.apiUrl
    const authHeaders = ctx?.authHeaders
    const onAuthError = ctx?.onAuthError
    const enabled = parseMemoryConfig(ctx?.featureConfig) !== null
    const chat = ctx?.store ?? null
    const client = useMemo(
        () =>
            suppliedClient ??
            (enabled && apiUrl !== undefined && onAuthError ? createMemoryClient(apiUrl, authHeaders, onAuthError) : null),
        [suppliedClient, enabled, apiUrl, authHeaders, onAuthError]
    )
    const pending = useMemo(
        () => (chat ? proposalStoreFor(chat, client) : new ProposalStore(client)),
        [chat, client]
    )
    const threadId = useChat(chat, (store) => store.getState().conversation.threadId ?? null, null)
    const conversationId = ctx?.openedConversation?.id ?? threadId
    return { client, pending, conversationId }
}
