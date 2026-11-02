/**
 * SearchPalette — the dialog behind the "Search" workspace entry and Ctrl/Cmd+K: find a
 * conversation by its title (matched here, over the list the sidebar already holds) or by what
 * was said in it (matched on the server, debounced). One list, keyboard-navigable; picking a
 * row opens the conversation through the widget's own controller.
 */
import { type ReactNode, useEffect, useMemo, useRef, useState } from 'react'
import type { SearchFn, SearchHit } from './api'
import { matchesQuery, normalizeForSearch } from './text'

const SEARCH_DEBOUNCE_MS = 250
const MAX_TITLE_RESULTS = 8

export interface SearchConversation {
    conversationId: string
    title: string | null
    updatedAt: string | null
}

interface PaletteItem {
    key: string
    conversationId: string
    title: string
    snippet?: string
}

/** Split `text` around every occurrence of `query`, bolding the matches. Matching ignores markdown
 *  and case, but the original text is rendered — match ranges map back through the index map. */
export function highlight(text: string, query: string): ReactNode {
    const needle = normalizeForSearch(query.trim()).normalized
    if (!needle) return text
    const { normalized, indexMap } = normalizeForSearch(text)
    const nodes: ReactNode[] = []
    let cursor = 0
    let searchFrom = 0
    for (;;) {
        const at = normalized.indexOf(needle, searchFrom)
        if (at === -1) {
            nodes.push(text.slice(cursor))
            break
        }
        const start = indexMap[at]
        const end = indexMap[at + needle.length - 1] + 1
        if (start > cursor) nodes.push(text.slice(cursor, start))
        nodes.push(
            <strong key={start} className="font-semibold text-ink">
                {text.slice(start, end)}
            </strong>
        )
        cursor = end
        searchFrom = at + needle.length
    }
    return nodes
}

export function SearchPalette({
    conversations,
    search,
    onSelect,
    onClose,
    notice,
    reach,
}: {
    conversations: SearchConversation[]
    search: SearchFn
    onSelect: (conversationId: string) => void
    onClose: () => void
    /** A line above the results — "the list could not load", say. */
    notice?: string
    /** How many recent conversations a content search reaches, for the hint under the input. */
    reach?: number
}) {
    const [query, setQuery] = useState('')
    const [hits, setHits] = useState<SearchHit[]>([])
    const [searching, setSearching] = useState(false)
    const [failed, setFailed] = useState(false)
    const [active, setActive] = useState(0)

    // Debounced content search against the server; a superseded request never publishes.
    useEffect(() => {
        const trimmed = query.trim()
        setHits([])
        setFailed(false)
        if (!trimmed) {
            setSearching(false)
            return
        }
        const controller = new AbortController()
        setSearching(true)
        const handle = setTimeout(() => {
            search(trimmed, controller.signal)
                .then((results) => {
                    if (!controller.signal.aborted) setHits(results)
                })
                .catch(() => {
                    if (!controller.signal.aborted) setFailed(true)
                })
                .finally(() => {
                    if (!controller.signal.aborted) setSearching(false)
                })
        }, SEARCH_DEBOUNCE_MS)
        return () => {
            controller.abort()
            clearTimeout(handle)
        }
    }, [query, search])

    const titleItems = useMemo<PaletteItem[]>(() => {
        const trimmed = query.trim()
        const matches = trimmed
            ? conversations.filter((c) => matchesQuery(c.title ?? '', trimmed))
            : [...conversations].sort((a, b) => (b.updatedAt ?? '').localeCompare(a.updatedAt ?? ''))
        return matches.slice(0, MAX_TITLE_RESULTS).map((c) => ({
            key: `chat-${c.conversationId}`,
            conversationId: c.conversationId,
            title: c.title ?? c.conversationId,
        }))
    }, [conversations, query])

    const messageItems = useMemo<PaletteItem[]>(() => {
        const shown = new Set(titleItems.map((item) => item.conversationId))
        return hits
            // A conversation already shown under "Chats" is not repeated here.
            .filter((hit) => !shown.has(hit.conversation_id))
            .map((hit) => ({
                key: `msg-${hit.conversation_id}`,
                conversationId: hit.conversation_id,
                title: hit.title ?? hit.conversation_id,
                snippet: hit.snippet,
            }))
    }, [hits, titleItems])

    const items = useMemo(() => [...titleItems, ...messageItems], [titleItems, messageItems])
    useEffect(() => {
        setActive((index) => (items.length === 0 ? 0 : Math.min(index, items.length - 1)))
    }, [items.length])

    const pick = (conversationId: string) => {
        onSelect(conversationId)
        onClose()
    }

    const onKeyDown = (event: React.KeyboardEvent) => {
        if (event.key === 'ArrowDown') {
            event.preventDefault()
            setActive((index) => Math.min(index + 1, Math.max(items.length - 1, 0)))
        } else if (event.key === 'ArrowUp') {
            event.preventDefault()
            setActive((index) => Math.max(index - 1, 0))
        } else if (event.key === 'Enter') {
            event.preventDefault()
            const item = items[active]
            if (item) pick(item.conversationId)
        } else if (event.key === 'Escape') {
            onClose()
        }
    }

    const hasQuery = query.trim().length > 0
    return (
        <div
            className="agui-scrim fixed inset-0 z-50 flex items-start justify-center bg-ink/30 p-4 pt-[10vh]"
            onClick={(event) => {
                if (event.target === event.currentTarget) onClose()
            }}
        >
            <div
                role="dialog"
                aria-modal="true"
                aria-label="Search conversations"
                className="agui-pop flex max-h-[75dvh] w-full max-w-lg flex-col rounded-lg border border-line bg-paper shadow-lg"
                data-testid="conversation-search"
            >
                <div className="border-b border-line px-4 py-3">
                    <input
                        autoFocus
                        type="search"
                        aria-label="Search conversations"
                        placeholder="Search conversations"
                        value={query}
                        onChange={(event) => setQuery(event.target.value)}
                        onKeyDown={onKeyDown}
                        className="w-full rounded-md border border-line bg-surface px-3 py-2 text-sm"
                    />
                    <p className="mt-1 text-xs text-ink-muted">
                        Titles match as you type; messages are searched across your{' '}
                        {reach ? `${reach} most recent ` : ''}conversations.
                    </p>
                </div>
                <div className="flex-1 overflow-y-auto p-1" data-testid="conversation-search-results">
                    {notice && (
                        <p role="status" className="px-3 py-2 text-xs text-ink-muted">
                            {notice}
                        </p>
                    )}
                    {failed && (
                        <p role="alert" className="px-3 py-2 text-xs text-alert">
                            Message search failed. Change the query to retry.
                        </p>
                    )}
                    {items.length === 0 && !searching && (
                        <p className="px-3 py-6 text-center text-sm text-ink-muted">
                            {hasQuery ? 'No matches found' : 'No conversations yet'}
                        </p>
                    )}
                    {titleItems.length > 0 && (
                        <Section
                            label={hasQuery ? 'Chats' : 'Recent'}
                            items={titleItems}
                            query={query}
                            active={active}
                            offset={0}
                            onHover={setActive}
                            onSelect={pick}
                        />
                    )}
                    {hasQuery && (messageItems.length > 0 || searching) && (
                        <Section
                            label="Messages"
                            items={messageItems}
                            query={query}
                            active={active}
                            offset={titleItems.length}
                            onHover={setActive}
                            onSelect={pick}
                            trailing={searching ? <p className="px-3 py-2 text-xs text-ink-muted">Searching messages…</p> : null}
                        />
                    )}
                </div>
            </div>
        </div>
    )
}

function Section({
    label,
    items,
    query,
    active,
    offset,
    onHover,
    onSelect,
    trailing,
}: {
    label: string
    items: PaletteItem[]
    query: string
    active: number
    offset: number
    onHover: (index: number) => void
    onSelect: (conversationId: string) => void
    trailing?: ReactNode
}) {
    const activeRef = useRef<HTMLButtonElement>(null)
    useEffect(() => {
        activeRef.current?.scrollIntoView?.({ block: 'nearest' })
    })
    return (
        <div className="mb-1">
            <p className="px-3 pb-1 pt-2 text-xs font-semibold uppercase text-ink-muted">{label}</p>
            {items.map((item, i) => {
                const index = offset + i
                const isActive = index === active
                return (
                    <button
                        key={item.key}
                        ref={isActive ? activeRef : undefined}
                        type="button"
                        onMouseEnter={() => onHover(index)}
                        onClick={() => onSelect(item.conversationId)}
                        aria-selected={isActive}
                        className={
                            'flex w-full flex-col items-start gap-0.5 rounded-md px-3 py-2 text-left ' +
                            (isActive ? 'bg-surface' : '')
                        }
                        data-testid={`search-result-${item.conversationId}`}
                    >
                        <span className="w-full truncate text-sm">{highlight(item.title, query)}</span>
                        {item.snippet && (
                            <span className="w-full truncate text-xs text-ink-muted">{highlight(item.snippet, query)}</span>
                        )}
                    </button>
                )
            })}
            {trailing}
        </div>
    )
}
