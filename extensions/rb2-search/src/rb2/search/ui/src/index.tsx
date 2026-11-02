/**
 * The search extension's frontend plugin: the search trigger at the top of the screen (the
 * widget header's centre slot), its "Search" workspace-entry fallback where the header has no
 * room, Ctrl/Cmd+K, and the palette. Lives with the extension that owns `/api/search`;
 * `ragbits-ui build` compiles it into the app bundle, and the server enables it by listing
 * `search` in `ui.plugins`.
 *
 * Titles come from the same listing the sidebar shows (`HistoryClient.listWithSections`: the flat
 * list plus the rows of each section marked `searchable`, the set `/api/search` scans) and are
 * matched in the browser; message content is matched by the server. Picking a result opens the conversation
 * through the widget's controller (`ctx.openConversation`), so the open is authorized exactly as a
 * history-list click is.
 */
import { useCallback, useEffect, useMemo, useState } from 'react'
import { createPortal } from 'react-dom'
import { HistoryApiError, HistoryClient } from '@ragbits/agui'
import { Icon, Presence } from '@ragbits/agui-react'
import { WorkspaceItem, WorkspacePortal, type ChatPlugin, type ChatPluginUiContext } from '@ragbits/chat'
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
            .listWithSections()
            .then(({ conversations: rows, sections }) => {
                if (cancelled) return
                const searchable = sections.filter((section) => section.searchable).flatMap((section) => section.conversations)
                // Keyed by id: a row a section copied rather than moved is offered once.
                const byId = new Map<string, SearchConversation>()
                for (const row of [...rows, ...searchable]) {
                    if (!byId.has(row.conversationId)) {
                        byId.set(row.conversationId, { conversationId: row.conversationId, title: row.title, updatedAt: row.updatedAt })
                    }
                }
                setConversations([...byId.values()])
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
    // The trigger lives in the header's centre while the widget mounts that slot (the full
    // variant, ≥640px). Where it does not — the embedded header, a phone — the entry falls back
    // to the workspace list, so search is reachable at every width without two ways in at once.
    const headerCenter = ctx.slots.headerCenter
    return (
        <>
            {headerCenter ? (
                createPortal(<SearchTrigger onOpen={() => setOpen(true)} />, headerCenter)
            ) : (
                <WorkspacePortal ctx={ctx}>
                    <WorkspaceItem
                        icon="search"
                        label="Search"
                        testId="search-workspace-entry"
                        onPress={() => setOpen(true)}
                    />
                </WorkspacePortal>
            )}
            <Presence show={open}>
                <SearchPalette
                    conversations={conversations}
                    search={search}
                    reach={config.conversationLimit}
                    notice={listFailed ? 'Recent conversations could not load. Close and reopen search to retry.' : undefined}
                    onSelect={(id) => void ctx.openConversation?.(id)}
                    onClose={close}
                />
            </Presence>
        </>
    )
}

/** The keyboard hint on the trigger, in the platform's spelling. */
function shortcutLabel(): string {
    const platform = typeof navigator === 'undefined' ? '' : navigator.platform
    return /mac|iphone|ipad/i.test(platform) ? '⌘K' : 'Ctrl K'
}

/**
 * The top-of-screen trigger: reads as a search field (glyph, placeholder, shortcut hint) but is a
 * button — typing happens in the palette, which owns the results, the keyboard and the focus, so
 * there is one search UI whichever way it was opened.
 */
function SearchTrigger({ onOpen }: { onOpen: () => void }) {
    return (
        <button
            type="button"
            onClick={onOpen}
            aria-label="Search conversations"
            aria-keyshortcuts="Control+K Meta+K"
            title="Search conversations (Ctrl+K)"
            data-testid="search-trigger"
            className="flex h-8 w-full min-w-0 items-center gap-2 rounded-md border border-line bg-surface px-3 text-left text-sm text-ink-muted transition-colors hover:border-ink-faint hover:text-ink focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
        >
            <Icon name="search" />
            <span className="min-w-0 flex-1 truncate">Search conversations</span>
            <kbd
                aria-hidden
                className="hidden shrink-0 rounded border border-line px-1.5 font-mono text-[10px] leading-4 text-ink-faint md:inline"
            >
                {shortcutLabel()}
            </kbd>
        </button>
    )
}

const plugin: ChatPlugin = { name: 'search', Ui: SearchUi }
export default plugin

export { SearchPalette, highlight } from './SearchPalette'
export type { SearchConversation } from './SearchPalette'
export { createSearch, parseSearchConfig } from './api'
export type { SearchFn, SearchHit } from './api'
export { matchesQuery, normalizeForSearch } from './text'
