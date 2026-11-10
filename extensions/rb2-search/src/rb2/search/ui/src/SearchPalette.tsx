/**
 * SearchPalette — the dialog behind the "Search" workspace entry and Ctrl/Cmd+K: find a
 * conversation by its title (matched here, over the list the sidebar already holds) or by what
 * was said in it (matched on the server, debounced). One list, keyboard-navigable; picking a
 * row opens the conversation through the widget's own controller — a message row at the
 * message it matched. The dialog is centred over the conversation column, not the viewport, so a
 * rail or a docked panel beside the conversation does not push it off-centre.
 */
import { type CSSProperties, type ReactNode, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { SearchFn, SearchHit } from './api'
import { matchesQuery, normalizeForSearch, queryTerms } from './text'

const SEARCH_DEBOUNCE_MS = 250
const MAX_TITLE_RESULTS = 8
/** A message search needs one word at least this long — shorter words match nearly every message.
 *  Titles still match from the first character. */
const MIN_MESSAGE_QUERY_CHARS = 2
/** The scrim's own side padding (`p-4`), kept beside the column's insets. */
const SCRIM_GUTTER_PX = 16
/** A column narrower than the dialog (`max-w-lg`) plus its gutters cannot hold it centred — a
 *  phone, a wide dock on a small screen — so the dialog falls back to the viewport's centre. */
const MIN_COLUMN_PX = 512 + 2 * SCRIM_GUTTER_PX

export interface SearchConversation {
    conversationId: string
    title: string | null
    updatedAt: string | null
}

interface PaletteItem {
    key: string
    conversationId: string
    title: string
    /** The message a content hit matched; absent for a title row. */
    messageId?: string
    snippet?: string
    /** Who wrote the matched message, or when the conversation was last active. */
    meta?: string
    current?: boolean
}

/** Bold every occurrence of every word of `query` in `text`. Matching ignores markdown, dashes
 *  and case, but the original text is rendered — match ranges map back through the index map. */
export function highlight(text: string, query: string): ReactNode {
    const terms = queryTerms(query)
    if (terms.length === 0) return text
    const { normalized, indexMap } = normalizeForSearch(text)
    // Every occurrence of every term as a normalized range, merged where they overlap.
    const ranges: [number, number][] = []
    for (const term of terms) {
        for (let at = normalized.indexOf(term); at !== -1; at = normalized.indexOf(term, at + term.length)) {
            ranges.push([at, at + term.length])
        }
    }
    ranges.sort((a, b) => a[0] - b[0])
    const merged: [number, number][] = []
    for (const range of ranges) {
        const last = merged[merged.length - 1]
        if (last && range[0] <= last[1]) last[1] = Math.max(last[1], range[1])
        else merged.push([...range])
    }
    const nodes: ReactNode[] = []
    let cursor = 0
    for (const [from, to] of merged) {
        const start = indexMap[from]
        const end = indexMap[to - 1] + 1
        if (start > cursor) nodes.push(text.slice(cursor, start))
        nodes.push(
            <strong key={start} className="font-semibold text-ink">
                {text.slice(start, end)}
            </strong>
        )
        cursor = end
    }
    nodes.push(text.slice(cursor))
    return nodes
}

const RELATIVE_UNITS: [Intl.RelativeTimeFormatUnit, number][] = [
    ['year', 365 * 24 * 3600],
    ['month', 30 * 24 * 3600],
    ['week', 7 * 24 * 3600],
    ['day', 24 * 3600],
    ['hour', 3600],
    ['minute', 60],
]

/** "3 days ago", "yesterday", "just now" — `null` for a missing or unparsable stamp. */
export function relativeTime(iso: string | null | undefined, now: number = Date.now()): string | null {
    if (!iso) return null
    const then = Date.parse(iso)
    if (Number.isNaN(then)) return null
    const seconds = Math.round((then - now) / 1000)
    const format = new Intl.RelativeTimeFormat(undefined, { numeric: 'auto' })
    for (const [unit, size] of RELATIVE_UNITS) {
        if (Math.abs(seconds) >= size) return format.format(Math.round(seconds / size), unit)
    }
    return 'just now'
}

/**
 * The scrim's side padding that centres the dialog over `column` — the space left and right of
 * it — re-measured as the column resizes (the rail dragged or collapsed, a dock opened) and as
 * the window does. `undefined` (the viewport's centre) without a column or with one too narrow.
 */
function useColumnPadding(column: HTMLElement | null | undefined): CSSProperties | undefined {
    const [padding, setPadding] = useState<CSSProperties | undefined>(undefined)
    useLayoutEffect(() => {
        if (!column) {
            setPadding(undefined)
            return
        }
        const measure = () => {
            const rect = column.getBoundingClientRect()
            const viewport = document.documentElement.clientWidth
            setPadding(
                rect.width < MIN_COLUMN_PX
                    ? undefined
                    : {
                          paddingLeft: Math.max(0, rect.left) + SCRIM_GUTTER_PX,
                          paddingRight: Math.max(0, viewport - rect.right) + SCRIM_GUTTER_PX,
                      }
            )
        }
        measure()
        const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure)
        observer?.observe(column)
        window.addEventListener('resize', measure)
        return () => {
            observer?.disconnect()
            window.removeEventListener('resize', measure)
        }
    }, [column])
    return padding
}

function hitMeta(hit: SearchHit): string {
    const author = hit.role !== 'user' ? 'Assistant' : hit.by_caller ? 'You' : (hit.author_name ?? 'User')
    const when = relativeTime(hit.timestamp)
    return when ? `${author} · ${when}` : author
}

export function SearchPalette({
    conversations,
    search,
    onSelect,
    onClose,
    notice,
    reach,
    currentId,
    column,
}: {
    conversations: SearchConversation[]
    search: SearchFn
    /** Open a conversation; `messageId` when a message row was picked, to land on that message. */
    onSelect: (conversationId: string, messageId?: string) => void
    onClose: () => void
    /** The conversation on screen, marked in the list. */
    currentId?: string | null
    /** A line above the results — "the list could not load", say. */
    notice?: string
    /** How many recent conversations a content search reaches, for the hint under the input. */
    reach?: number
    /** The widget's conversation column (`ctx.conversationColumn`) the dialog centres over. */
    column?: HTMLElement | null
}) {
    const [query, setQuery] = useState('')
    const [hits, setHits] = useState<SearchHit[]>([])
    const [searching, setSearching] = useState(false)
    const [failed, setFailed] = useState(false)
    const [active, setActive] = useState(0)
    const padding = useColumnPadding(column)

    // Debounced content search against the server; a superseded request never publishes.
    const messageQuery = queryTerms(query).some((term) => term.length >= MIN_MESSAGE_QUERY_CHARS)
    useEffect(() => {
        const trimmed = query.trim()
        setHits([])
        setFailed(false)
        if (!messageQuery) {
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
    }, [query, messageQuery, search])

    const titleItems = useMemo<PaletteItem[]>(() => {
        const trimmed = query.trim()
        const matches = trimmed
            ? conversations.filter((c) => matchesQuery(c.title ?? '', trimmed))
            : [...conversations].sort((a, b) => (b.updatedAt ?? '').localeCompare(a.updatedAt ?? ''))
        return matches.slice(0, MAX_TITLE_RESULTS).map((c) => ({
            key: `chat-${c.conversationId}`,
            conversationId: c.conversationId,
            title: c.title ?? c.conversationId,
            meta: relativeTime(c.updatedAt) ?? undefined,
            current: c.conversationId === currentId,
        }))
    }, [conversations, query, currentId])

    const messageItems = useMemo<PaletteItem[]>(() => {
        const shown = new Set(titleItems.map((item) => item.conversationId))
        return hits
            // A conversation already shown under "Chats" is not repeated here.
            .filter((hit) => !shown.has(hit.conversation_id))
            .map((hit) => ({
                key: `msg-${hit.conversation_id}`,
                conversationId: hit.conversation_id,
                title: hit.title ?? hit.conversation_id,
                messageId: hit.message_id,
                snippet: hit.snippet,
                meta: hitMeta(hit),
                current: hit.conversation_id === currentId,
            }))
    }, [hits, titleItems, currentId])

    const items = useMemo(() => [...titleItems, ...messageItems], [titleItems, messageItems])
    useEffect(() => {
        setActive((index) => (items.length === 0 ? 0 : Math.min(index, items.length - 1)))
    }, [items.length])

    const pick = (item: PaletteItem) => {
        onSelect(item.conversationId, item.messageId)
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
            if (item) pick(item)
        } else if (event.key === 'Escape') {
            onClose()
        }
    }

    const hasQuery = query.trim().length > 0
    return (
        <div
            className="agui-scrim fixed inset-0 z-50 flex items-start justify-center bg-ink/30 p-4 pt-[10vh]"
            style={padding}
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
                            {hasQuery
                                ? messageQuery
                                    ? 'No matches found'
                                    : `Type at least ${MIN_MESSAGE_QUERY_CHARS} characters to search messages`
                                : 'No conversations yet'}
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
    onSelect: (item: PaletteItem) => void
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
                        onClick={() => onSelect(item)}
                        aria-selected={isActive}
                        aria-current={item.current ? 'page' : undefined}
                        className={
                            'flex w-full flex-col items-start gap-0.5 rounded-md px-3 py-2 text-left ' +
                            (isActive ? 'bg-surface' : '')
                        }
                        data-testid={`search-result-${item.conversationId}`}
                    >
                        <span className="flex w-full min-w-0 items-baseline gap-2">
                            <span className="min-w-0 flex-1 truncate text-sm">{highlight(item.title, query)}</span>
                            {item.current && (
                                <span className="shrink-0 rounded border border-line px-1 text-[10px] uppercase leading-4 text-ink-muted">
                                    Current
                                </span>
                            )}
                            {item.meta && !item.snippet && (
                                <span className="shrink-0 text-xs text-ink-faint">{item.meta}</span>
                            )}
                        </span>
                        {item.snippet && (
                            <span className="w-full truncate text-xs text-ink-muted">
                                {item.meta && <span className="text-ink-faint">{item.meta} — </span>}
                                {highlight(item.snippet, query)}
                            </span>
                        )}
                    </button>
                )
            })}
            {trailing}
        </div>
    )
}
