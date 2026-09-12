/**
 * The search extension's frontend plugin: the "Search" workspace entry, Ctrl/Cmd+K, and the
 * palette. Lives with the extension that owns `/api/search`; `ragbits-ui build` compiles it into the
 * app bundle, and the server enables it by listing `search` in `ui.plugins`.
 *
 * Titles come from the same listing the sidebar shows (`HistoryClient.list`) and are matched in
 * the browser; message content is matched by the server. Picking a result opens the conversation
 * through the widget's controller (`ctx.openConversation`), so the open is authorized exactly as a
 * history-list click is.
 */
import { useCallback, useEffect, useMemo, useState } from 'react'
import { createPortal } from 'react-dom'
import { HistoryApiError, HistoryClient } from '@ragbits/agui'
import { Icon } from '@ragbits/agui-react'
import type { ChatPlugin, ChatPluginUiContext } from '@ragbits/chat'
import { createSearch, parseSearchConfig } from './api'
import { SearchPalette, type SearchConversation } from './SearchPalette'

function SearchUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const config = useMemo(() => parseSearchConfig(ctx.featureConfig), [ctx.featureConfig])
    const history = useMemo(
        () => new HistoryClient({ baseUrl: ctx.apiUrl, headers: ctx.authHeaders }),
        [ctx.apiUrl, ctx.authHeaders]
    )
    const search = useMemo(
        () => createSearch(ctx.apiUrl, ctx.authHeaders, ctx.onAuthError),
        [ctx.apiUrl, ctx.authHeaders, ctx.onAuthError]
    )
    const [open, setOpen] = useState(false)
    const [conversations, setConversations] = useState<SearchConversation[]>([])
    const [listFailed, setListFailed] = useState(false)
    const close = useCallback(() => setOpen(false), [])

    // Global Ctrl/Cmd+K opens the palette while the feature is on.
    useEffect(() => {
        if (!config) return
        const onKey = (event: KeyboardEvent) => {
            if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
                event.preventDefault()
                setOpen(true)
            }
        }
        window.addEventListener('keydown', onKey)
        return () => window.removeEventListener('keydown', onKey)
    }, [config])

    // The title list is fetched on open, not on mount: the sidebar's own list is not shared with
    // plugins, and a fetch per open keeps it fresh without polling.
    useEffect(() => {
        if (!open) return
        let cancelled = false
        setListFailed(false)
        history
            .list()
            .then((rows) => {
                if (cancelled) return
                setConversations(
                    rows.map((row) => ({ conversationId: row.conversationId, title: row.title, updatedAt: row.updatedAt }))
                )
            })
            .catch((error: unknown) => {
                if (cancelled) return
                if (error instanceof HistoryApiError && error.status === 401) ctx.onAuthError()
                setListFailed(true)
            })
        return () => {
            cancelled = true
        }
    }, [open, history, ctx.onAuthError])

    if (!config) return null
    const slot = ctx.slots.sidebar ?? ctx.slots.menu
    return (
        <>
            {slot &&
                createPortal(
                    <button
                        type="button"
                        className="agui-button w-full justify-start"
                        data-variant="light"
                        onClick={() => setOpen(true)}
                        title="Search conversations (Ctrl+K)"
                    >
                        <Icon name="search" />
                        <span>Search</span>
                    </button>,
                    slot
                )}
            {open && (
                <SearchPalette
                    conversations={conversations}
                    search={search}
                    reach={config.conversationLimit}
                    notice={listFailed ? 'Recent conversations could not load. Close and reopen search to retry.' : undefined}
                    onSelect={(id) => void ctx.openConversation?.(id)}
                    onClose={close}
                />
            )}
        </>
    )
}

const plugin: ChatPlugin = { name: 'search', Ui: SearchUi }
export default plugin

export { SearchPalette, highlight } from './SearchPalette'
export type { SearchConversation } from './SearchPalette'
export { createSearch, parseSearchConfig } from './api'
export type { SearchFn, SearchHit } from './api'
export { matchesQuery, normalizeForSearch } from './text'
