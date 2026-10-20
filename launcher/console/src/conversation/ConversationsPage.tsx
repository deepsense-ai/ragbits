/**
 * Every conversation the launcher's copy holds, per project — the way into a transcript that does
 * not depend on something else having mentioned its id.
 *
 * Before this the console could reach exactly two conversations: whichever one the pulse named on
 * a project card, and whichever ones an analytics row happened to list. A project whose
 * registration had been deleted was unreachable altogether, though its record was still here. The
 * project picker is fed by the record rather than the registry for that reason, and says which of
 * its projects no longer run.
 */
import { useEffect, useMemo, useState } from 'react'
import { timeAgo } from '../console/format'
import { RangePicker } from '../console/RangePicker'
import { EMPTY_RANGE, type TimeRange, rangeIsSet } from '../console/timeRange'
import { type ConversationTarget } from './conversationState'
import {
    ownerHint,
    ownerLabel,
    PAGE_SIZE,
    type ConversationListing,
    type ConversationRow,
    type ProjectRow,
    type SortDirection,
    contentLabel,
    conversationsEndpoint,
    initialProject,
    orderedPage,
    pageSummary,
    projectsEndpoint,
} from './listState'
import './conversation.css'

/** The project last looked at, kept for the session so a round trip does not lose the operator's
 *  place. Module state, like the dashboard's: it must outlive this component's unmount. */
let remembered = ''

type Load<T> = { kind: 'loading' } | { kind: 'failed'; message: string } | { kind: 'ok'; value: T }

async function read<T>(url: string): Promise<T> {
    const response = await fetch(url)
    if (!response.ok) throw new Error((await response.text()).trim() || `${response.status}`)
    return (await response.json()) as T
}

/** A value that settles once typing stops — one request per pause, not one per keystroke. */
function useDebounced(value: string, delay: number): string {
    const [settled, setSettled] = useState(value)
    useEffect(() => {
        const timer = setTimeout(() => setSettled(value), delay)
        return () => clearTimeout(timer)
    }, [value, delay])
    return settled
}

function useRead<T>(url: string | null): Load<T> {
    const [load, setLoad] = useState<Load<T>>({ kind: 'loading' })
    useEffect(() => {
        if (!url) return
        let cancelled = false
        setLoad({ kind: 'loading' })
        read<T>(url).then(
            (value) => !cancelled && setLoad({ kind: 'ok', value }),
            (error: unknown) => !cancelled && setLoad({ kind: 'failed', message: (error as Error).message })
        )
        return () => {
            cancelled = true
        }
    }, [url])
    return load
}

export function ConversationsPage({
    preferred,
    openConversation,
}: {
    /** The console's current project — where the listing starts unless one was already looked at. */
    preferred?: string
    openConversation: (e: React.MouseEvent | undefined, target: ConversationTarget) => void
}) {
    const projects = useRead<{ projects: ProjectRow[] }>(projectsEndpoint())
    const known = projects.kind === 'ok' ? projects.value.projects : []
    const [project, setProject] = useState(remembered)
    const [search, setSearch] = useState('')
    const [range, setRange] = useState<TimeRange>(EMPTY_RANGE)
    const [direction, setDirection] = useState<SortDirection>('newest')
    const [offset, setOffset] = useState(0)
    // Every keystroke would otherwise ask the launcher to read the project's whole index.
    const query = useDebounced(search, 300)

    // Settle on a project as soon as the record names one, preferring the last one looked at.
    useEffect(() => {
        if (!known.length) return
        const chosen = initialProject(known, project || remembered || preferred || '')
        if (chosen !== project) setProject(chosen)
        remembered = chosen
    }, [known, project])

    const listing = useRead<ConversationListing>(
        project ? conversationsEndpoint(project, range, query, offset) : null
    )
    // A filter changes what the pages *are*, so staying on page four of the old set would show a
    // window into something that no longer exists.
    useEffect(() => setOffset(0), [project, query, range])
    const rows = useMemo(
        () => (listing.kind === 'ok' ? orderedPage(listing.value.conversations, direction) : []),
        [listing, direction]
    )
    const total = listing.kind === 'ok' ? listing.value.total : 0
    const unregistered = known.find((row) => row.name === project && !row.registered)

    return (
        <main>
            <header>
                <div>
                    <p className="eyebrow">Project · Conversations</p>
                    <h1>Conversations</h1>
                    <p>Every conversation this project has had. Opens even when the project is stopped.</p>
                </div>
            </header>

            <section className="panel">
                <div className="panelHead">
                    <div>
                        <h2>{project || 'Conversations'}</h2>
                        <p>Newest first. Click one to read it.</p>
                    </div>
                    {/* The console is one project's; the picker only earns its place once the
                        record names more than one (a removed project still counts). */}
                    {known.length > 1 && <label className="conversationField">
                        <small>Project</small>
                        <select
                            aria-label="Project"
                            value={project}
                            onChange={(e) => {
                                remembered = e.target.value
                                setProject(e.target.value)
                            }}
                        >
                            {known.map((row) => (
                                <option key={row.name} value={row.name}>
                                    {row.name}
                                    {row.registered ? '' : ' (removed)'}
                                </option>
                            ))}
                        </select>
                    </label>}
                </div>
                <div className="filterBar">
                    <input
                        className="accessSearch"
                        placeholder="Search id, title or owner"
                        value={search}
                        onChange={(e) => setSearch(e.target.value)}
                        aria-label="Search conversations"
                    />
                    <RangePicker range={range} onChange={setRange} label="Active" />
                </div>

                {projects.kind === 'failed' && (
                    <div className="empty">
                        <b>Cannot list projects</b>
                        <p>{projects.message}</p>
                    </div>
                )}
                {unregistered && (
                    <p className="reportNotice">
                        This project has been removed from the launcher. Nothing is running, but its
                        conversations are still here to read.
                    </p>
                )}


                {projects.kind === 'ok' && !known.length ? (
                    <div className="empty">
                        <b>No conversations yet</b>
                        <p>Once someone talks to this project, it will show up here.</p>
                    </div>
                ) : listing.kind === 'loading' ? (
                    <div className="empty">loading…</div>
                ) : listing.kind === 'failed' ? (
                    <div className="empty">
                        <b>Cannot list conversations</b>
                        <p>{listing.message}</p>
                    </div>
                ) : !rows.length ? (
                    <div className="empty">
                        <b>{search || rangeIsSet(range) ? 'Nothing matches' : 'No conversations'}</b>
                        <p>
                            {search || rangeIsSet(range)
                                ? 'Nothing matches the current filters.'
                                : 'Nobody has talked to this project yet.'}
                        </p>
                    </div>
                ) : (
                    <table className="reportTable">
                        <thead>
                            <tr>
                                <th>
                                    <button
                                        type="button"
                                        className="sortHeader"
                                        onClick={() =>
                                            setDirection(
                                                direction === 'newest' ? 'oldest' : 'newest'
                                            )
                                        }
                                        aria-label={`Last activity, ${direction} first — click to reverse`}
                                    >
                                        Last activity {direction === 'newest' ? '↓' : '↑'}
                                    </button>
                                </th>
                                <th>Conversation</th>
                                <th>Tenant</th>
                                <th>Owner</th>
                                <th>Channel</th>
                                <th>State</th>
                            </tr>
                        </thead>
                        <tbody>
                            {rows.map((row) => (
                                <Row
                                    key={`${row.tenant_id} ${row.conversation_id}`}
                                    project={project}
                                    row={row}
                                    openConversation={openConversation}
                                />
                            ))}
                        </tbody>
                    </table>
                )}

                {listing.kind === 'ok' && total > 0 && (
                    <div className="pager">
                        <span>{pageSummary(listing.value)}</span>
                        <button
                            type="button"
                            disabled={offset === 0}
                            onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
                        >
                            ← newer
                        </button>
                        <button
                            type="button"
                            disabled={offset + rows.length >= total}
                            onClick={() => setOffset(offset + PAGE_SIZE)}
                        >
                            older →
                        </button>
                    </div>
                )}
            </section>
        </main>
    )
}

function Row({
    project,
    row,
    openConversation,
}: {
    project: string
    row: ConversationRow
    openConversation: (e: React.MouseEvent | undefined, target: ConversationTarget) => void
}) {
    const target: ConversationTarget = {
        agent: project,
        tenantId: row.tenant_id,
        conversationId: row.conversation_id,
    }
    const label = contentLabel(row.content)
    return (
        <tr>
            <td title={row.updated_at ?? ''}>
                {row.updated_at ? timeAgo(row.updated_at, new Date()) : '—'}
            </td>
            <td>
                <button
                    type="button"
                    className="reportSummary"
                    onClick={(e) => openConversation(e, target)}
                >
                    {row.title || row.conversation_id}
                </button>
            </td>
            <td>{row.tenant_id}</td>
            {/* The name where the directory knows one and the operator may be told, the id where
                either is missing — see `ownerLabel`. The id stays in the title, because it is what
                an operator pastes into a query when they need it. */}
            <td title={row.user_id ?? ''}>
                <span className="conversationOwner">
                    <b>{ownerLabel(row)}</b>
                    {ownerHint(row) && <small>{ownerHint(row)}</small>}
                </span>
            </td>
            <td>{row.channel ?? '—'}</td>
            <td>{label && <span className="reportKind">{label}</span>}</td>
        </tr>
    )
}
