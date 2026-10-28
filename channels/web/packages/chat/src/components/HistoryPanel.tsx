/**
 * HistoryPanel — conversation history for the embedded variants.
 *
 * The same self-contained ConversationSidebar the full app renders in its aside, dressed as a
 * widget-height panel that replaces the conversation area while browsing. Opening a conversation
 * is asynchronous (the replay loads from the server): the panel closes only after the load
 * succeeded — a slow load keeps it open (marked busy), a failed load keeps it open and shows the
 * error, so a selection can never strand the user on the previous chat. Deleting keeps the panel
 * open (clearing several chats in a row is the common case); starting a new chat closes it.
 */
import { useState, type ComponentProps } from 'react'
import type { HistoryClient } from '@ragbits/agui'
import { ConversationSidebar, type ConversationTitleRenderer } from '@ragbits/agui-react'

export function HistoryPanel({
    client,
    activeId,
    refreshKey,
    busyIds,
    onOpen,
    onNew,
    onDeleted,
    onRenamed,
    onShare,
    onDone,
    describeDependents,
    Title,
}: {
    client: HistoryClient
    activeId: string | null
    refreshKey?: string
    /** Conversations answering off-screen — passed straight through to the list. */
    busyIds?: readonly string[]
    /** Loads the picked conversation; false means it failed or was superseded and keeps the panel open. */
    onOpen: (conversationId: string) => Promise<void | boolean> | void
    onNew: () => void
    onDeleted: (conversationId: string) => void
    /** Enables the per-row rename action (opt-in, like in the sidebar). Renaming, like
     *  deleting, keeps the panel open. */
    onRenamed?: (conversationId: string, title: string) => void
    /** Enables the per-row share action on owned conversations (opt-in). */
    onShare?: (conversationId: string, title: string | null) => void
    onDone: () => void
    /** The words of the "also delete the related conversations?" question
     *  (`AguiRenderers.describeDependents`). */
    describeDependents?: ComponentProps<typeof ConversationSidebar>['describeDependents']
    /** How a conversation title reads (`AguiRenderers.conversationTitle`). */
    Title?: ConversationTitleRenderer
}) {
    const [opening, setOpening] = useState(false)
    const [error, setError] = useState<string | null>(null)

    const handleSelect = async (conversationId: string) => {
        if (opening) return // one load at a time; a second tap must not race the first
        setOpening(true)
        setError(null)
        try {
            const opened = await onOpen(conversationId)
            if (opened !== false) onDone()
        } catch (err: unknown) {
            setError(err instanceof Error ? err.message : String(err))
        } finally {
            setOpening(false)
        }
    }

    return (
        <div
            className="agui-history-panel min-h-0 flex-1 overflow-y-auto px-4 py-4"
            aria-busy={opening || undefined}
        >
            {error !== null && (
                <p className="agui-sidebar-error">
                    Could not open the conversation: {error}
                </p>
            )}
            <ConversationSidebar
                client={client}
                activeId={activeId}
                refreshKey={refreshKey}
                busyIds={busyIds}
                onSelect={(id) => void handleSelect(id)}
                onNew={() => {
                    onNew()
                    onDone()
                }}
                onDeleted={onDeleted}
                onRenamed={onRenamed}
                onShare={onShare}
                describeDependents={describeDependents}
                Title={Title}
            />
        </div>
    )
}
