/**
 * ConversationSidebar — opt-in, self-contained history panel.
 *
 * Purely additive: apps that don't render it lose nothing. Give it a
 * HistoryClient and it lists the server's conversations (latest first),
 * highlights the active one, and reports selection upward — loading the
 * picked conversation into a store stays the host's job:
 *
 *   <ConversationSidebar
 *       client={new HistoryClient({ baseUrl })}
 *       activeId={threadId}
 *       refreshKey={`${threadId}:${status}`}   // refetch when a turn lands
 *       onSelect={(id) => …}
 *       onNew={() => …}
 *   />
 *
 * Styling follows the library contract: semantic `agui-sidebar-*` classes,
 * all visuals in styles/base.css, overridable by themes.
 */
import { useEffect, useState } from 'react'
import { Icon } from './Icon'
import {
    HistoryApiError,
    MAX_TITLE_LENGTH,
    type ConversationSummary,
    type HistoryClient,
} from '@ragbits/agui'

export interface ConversationSidebarProps {
    client: HistoryClient
    /** The conversation currently open (threadId), if any. */
    activeId?: string | null
    /** Change to trigger a refetch (e.g. when a run finishes). */
    refreshKey?: string
    onSelect: (conversationId: string) => void
    onNew?: () => void
    /**
     * Enables the per-item delete action (opt-in, like `onNew`). Called after the
     * server confirmed the erasure — the host resets its store when the deleted
     * conversation is the open one.
     */
    onDeleted?: (conversationId: string) => void
    /**
     * Enables the per-item rename action (opt-in, like `onDeleted`). Called after the
     * server confirmed the rename, in case the host wants to sync the title elsewhere
     * (e.g. the browser tab title).
     */
    onRenamed?: (conversationId: string, title: string) => void
    /**
     * Enables the per-item share action on conversations the caller OWNS (opt-in, like `onRenamed`).
     * The host opens its own share UI for the conversation — the sidebar only surfaces the button.
     * Conversations shared *with* the caller never get it: they are read-only, and the split below
     * lists them separately without any management affordance.
     */
    onShare?: (conversationId: string, title: string | null) => void
}

export function ConversationSidebar({
    client,
    activeId,
    refreshKey,
    onSelect,
    onNew,
    onDeleted,
    onRenamed,
    onShare,
}: ConversationSidebarProps) {
    const [conversations, setConversations] = useState<ConversationSummary[]>(
        []
    )
    const [error, setError] = useState<string | null>(null)
    // Two-step confirm: the first click arms this id, the second deletes.
    // Leaving the row disarms, so a stray click never destroys anything.
    const [confirmingId, setConfirmingId] = useState<string | null>(null)
    // Rename has no confirm step (not destructive) — editingId just tracks which row's
    // title is currently an editable input, draftTitle its in-progress value.
    const [editingId, setEditingId] = useState<string | null>(null)
    const [draftTitle, setDraftTitle] = useState('')

    const startEditing = (conversation: ConversationSummary) => {
        setConfirmingId(null) // starting a rename abandons any pending delete confirmation
        setEditingId(conversation.conversationId)
        setDraftTitle(conversation.title ?? '')
    }

    const commitRename = async (conversationId: string) => {
        const trimmed = draftTitle.trim()
        const current = conversations.find(
            (row) => row.conversationId === conversationId
        )?.title
        // Blank or unchanged: drop silently, no round trip — nothing was optimistically
        // changed, so the row already shows the untouched title.
        if (!trimmed || trimmed === (current ?? '')) {
            setEditingId(null)
            return
        }
        try {
            const { title } = await client.rename(conversationId, trimmed)
            setEditingId(null)
            setError(null)
            setConversations((rows) =>
                rows.map((row) =>
                    row.conversationId === conversationId
                        ? { ...row, title }
                        : row
                )
            )
            onRenamed?.(conversationId, title)
        } catch (err: unknown) {
            if (err instanceof HistoryApiError && err.status === 404) {
                // The conversation was deleted elsewhere while being renamed — treat it like
                // delete does: it's gone, drop the row rather than erroring on a dead one.
                setEditingId(null)
                setError(null)
                setConversations((rows) =>
                    rows.filter((row) => row.conversationId !== conversationId)
                )
                return
            }
            // Any other failure (e.g. over the length cap): keep the editor open with the
            // typed value intact so the user can fix it instead of retyping from scratch.
            setError(err instanceof Error ? err.message : String(err))
        }
    }

    const handleDelete = async (conversationId: string) => {
        if (confirmingId !== conversationId) {
            setConfirmingId(conversationId)
            return
        }
        setConfirmingId(null)
        try {
            await client.delete(conversationId)
            // A success must also retire any banner from an earlier failed attempt —
            // same contract as commitRename above.
            setError(null)
            setConversations((rows) =>
                rows.filter((row) => row.conversationId !== conversationId)
            )
            onDeleted?.(conversationId)
        } catch (err: unknown) {
            setError(err instanceof Error ? err.message : String(err))
        }
    }

    useEffect(() => {
        let cancelled = false
        client
            .list()
            .then((rows) => {
                if (!cancelled) {
                    setConversations(rows)
                    setError(null)
                }
            })
            .catch((err: unknown) => {
                if (!cancelled) {
                    setError(err instanceof Error ? err.message : String(err))
                }
            })
        return () => {
            cancelled = true
        }
    }, [client, refreshKey])

    // Split what the caller owns from what's shared with them: the two get different affordances —
    // owned rows can be renamed/deleted/shared, shared rows cannot (any management action on them
    // would 404 server-side, so the UI must not offer it). Note that a shared row may still be
    // *writable* — @nb/adr/0022 separated "can reply" from "owns"; only management follows ownership.
    const owned = conversations.filter((c) => c.owned)
    const shared = conversations.filter((c) => !c.owned)
    // Shares addressed to this person that they have never opened. Conversations merely reachable
    // through the org link never count — the server leaves `unseen` false for those, because an
    // org-wide door is a standing affordance, not something addressed to anyone.
    const unseenCount = shared.filter((c) => c.unseen).length

    const renderOwnedRow = (conversation: ConversationSummary) => (
        <li
            key={conversation.conversationId}
            className="agui-sidebar-row"
            onMouseLeave={() => {
                if (confirmingId === conversation.conversationId) {
                    setConfirmingId(null)
                }
            }}
        >
            {editingId === conversation.conversationId ? (
                <input
                    className="agui-sidebar-item-input"
                    autoFocus
                    aria-label={`Rename ${conversation.title ?? conversation.conversationId}`}
                    maxLength={MAX_TITLE_LENGTH}
                    value={draftTitle}
                    placeholder={conversation.conversationId}
                    onChange={(e) => setDraftTitle(e.target.value)}
                    onBlur={() => void commitRename(conversation.conversationId)}
                    onKeyDown={(e) => {
                        if (e.key === 'Enter') {
                            e.currentTarget.blur()
                        } else if (e.key === 'Escape') {
                            // Just close — unmounting a focused input via a React
                            // state update does not fire onBlur (verified: it does
                            // not follow the same path as an imperative DOM removal),
                            // so there's no follow-up commit to guard against here.
                            e.stopPropagation()
                            setEditingId(null)
                        }
                    }}
                />
            ) : (
                <button
                    type="button"
                    className="agui-sidebar-item"
                    data-active={
                        conversation.conversationId === activeId || undefined
                    }
                    onClick={() => onSelect(conversation.conversationId)}
                    title={conversation.conversationId}
                >
                    <span className="agui-sidebar-item-title">
                        {conversation.title ?? conversation.conversationId}
                    </span>
                    {conversation.updatedAt && (
                        <span className="agui-sidebar-item-date">
                            {new Date(
                                conversation.updatedAt
                            ).toLocaleDateString()}
                        </span>
                    )}
                </button>
            )}
            {onShare && editingId !== conversation.conversationId && (
                <button
                    type="button"
                    className="agui-sidebar-share"
                    aria-label={`Share ${conversation.title ?? conversation.conversationId}`}
                    onClick={() =>
                        onShare(
                            conversation.conversationId,
                            conversation.title
                        )
                    }
                >
                    <Icon name="share" />
                </button>
            )}
            {onRenamed && editingId !== conversation.conversationId && (
                <button
                    type="button"
                    className="agui-sidebar-rename"
                    aria-label={`Rename ${conversation.title ?? conversation.conversationId}`}
                    onClick={() => startEditing(conversation)}
                >
                    <Icon name="pencil" />
                </button>
            )}
            {onDeleted && editingId !== conversation.conversationId && (
                <button
                    type="button"
                    className="agui-sidebar-delete"
                    data-confirming={
                        confirmingId === conversation.conversationId ||
                        undefined
                    }
                    aria-label={
                        confirmingId === conversation.conversationId
                            ? `Confirm deleting ${conversation.title ?? conversation.conversationId}`
                            : `Delete ${conversation.title ?? conversation.conversationId}`
                    }
                    onClick={() =>
                        void handleDelete(conversation.conversationId)
                    }
                >
                    {confirmingId === conversation.conversationId ? (
                        'sure?'
                    ) : (
                        <Icon name="trash" />
                    )}
                </button>
            )}
        </li>
    )

    // "shared by Alice · you can reply" — the subtitle carries both facts a recipient needs before
    // opening: who gave it to them, and whether they can do more than read.
    const sharedSubtitle = (conversation: ConversationSummary) => {
        const by = conversation.sharedBy
            ? `shared by ${conversation.sharedBy}`
            : 'shared'
        return conversation.permission === 'write' ? `${by} \u00b7 you can reply` : by
    }

    const renderSharedRow = (conversation: ConversationSummary) => (
        <li key={conversation.conversationId} className="agui-sidebar-row">
            <button
                type="button"
                className="agui-sidebar-item"
                data-active={
                    conversation.conversationId === activeId || undefined
                }
                data-unseen={conversation.unseen || undefined}
                onClick={() => onSelect(conversation.conversationId)}
                title={conversation.conversationId}
            >
                <span className="agui-sidebar-item-title">
                    {conversation.unseen && (
                        // A dot rather than a count: the row IS the one thing that is new, so a
                        // number here would only ever read "1".
                        <span
                            className="agui-sidebar-unseen"
                            aria-label="new share"
                            role="img"
                        >
                            &#9679;
                        </span>
                    )}
                    {conversation.title ?? conversation.conversationId}
                </span>
                <span className="agui-sidebar-item-date">
                    {sharedSubtitle(conversation)}
                </span>
            </button>
        </li>
    )

    return (
        <nav className="agui-sidebar" aria-label="Conversations">
            <div className="agui-sidebar-header">
                <span className="agui-eyebrow">conversations</span>
                {onNew && (
                    <button
                        type="button"
                        onClick={onNew}
                        className="agui-sidebar-new"
                    >
                        + New
                    </button>
                )}
            </div>
            {error !== null && <p className="agui-sidebar-error">{error}</p>}
            {error === null && conversations.length === 0 && (
                <p className="agui-sidebar-empty">No conversations yet.</p>
            )}
            {owned.length > 0 && (
                <ul className="agui-sidebar-list">
                    {owned.map(renderOwnedRow)}
                </ul>
            )}
            {shared.length > 0 && (
                <>
                    <span className="agui-eyebrow agui-sidebar-section">
                        shared with you
                        {unseenCount > 0 && (
                            <span className="agui-sidebar-unseen-count">
                                {unseenCount}
                            </span>
                        )}
                    </span>
                    <ul className="agui-sidebar-list">
                        {shared.map(renderSharedRow)}
                    </ul>
                </>
            )}
        </nav>
    )
}
