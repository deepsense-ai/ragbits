import { useEffect, useState } from 'react'

const TABLES = {
    conversations: 'Conversations', turns: 'Conversation turns', llm_calls: 'Model calls',
    tool_calls: 'Tool calls', agui_events: 'AG-UI events', messages: 'Messages',
    blobs: 'Attachments', conversation_blobs: 'Conversation attachments',
    claude_sessions: 'Claude sessions', memory_journal: 'Memory journal',
}
type Page = { source: string; rows: { key: unknown[]; value: unknown }[]; next?: unknown[] | null }

/** Primary history records are cursor-paged independently of the dashboard's sampled fact tables. */
export function HistoryBrowser() {
    const [project, setProject] = useState('')
    const [table, setTable] = useState('turns')
    const [open, setOpen] = useState(false)
    const [cursors, setCursors] = useState<(unknown[] | null)[]>([null])
    const [page, setPage] = useState<Page | null>(null)
    const [error, setError] = useState('')
    const [loading, setLoading] = useState(false)
    useEffect(() => {
        const select = (event: Event) => {
            setProject((event as CustomEvent<string>).detail)
            setCursors([null])
        }
        document.addEventListener('ragbits-analytics-project', select)
        return () => document.removeEventListener('ragbits-analytics-project', select)
    }, [])
    useEffect(() => {
        if (!open || !project) return
        const controller = new AbortController()
        setLoading(true); setError(''); setPage(null)
        const query = new URLSearchParams({ limit: '100' })
        const cursor = cursors[cursors.length - 1]
        if (cursor) query.set('after', JSON.stringify(cursor))
        void fetch(`/ragbits/api/agents/${encodeURIComponent(project)}/analytics/tables/${table}?${query}`, { signal: controller.signal })
            .then(async response => {
                if (!response.ok) throw new Error(`Table unavailable (HTTP ${response.status})`)
                return await response.json() as Page
            })
            .then(result => { if (!controller.signal.aborted) setPage(result) })
            .catch(cause => { if (!controller.signal.aborted) setError(String(cause.message ?? cause)) })
            .finally(() => { if (!controller.signal.aborted) setLoading(false) })
        return () => controller.abort()
    }, [open, project, table, cursors])
    return <section className="history-browser" aria-label="History table browser">
        <button type="button" className="analytics-button" onClick={() => setOpen(!open)} aria-expanded={open}>
            {open ? 'Close history browser' : 'Browse original history records'}
        </button>
        {open && <>
            <label>History table <select value={table} onChange={event => { setTable(event.target.value); setCursors([null]) }}>
                {Object.entries(TABLES).map(([name, label]) => <option key={name} value={name}>{label}</option>)}
            </select></label>
            <p>Primary history tables, 100 source records per page. Tool calls are extracted from AG-UI events; a page can have no matches. Indexes are represented by their source tables.</p>
            {loading && <p aria-live="polite">Loading records…</p>}
            {error && <p role="alert">{error}</p>}
            {page && <>
                <p>{page.source === 'aggregate' ? 'Launcher aggregate' : 'Live instance'} · page {cursors.length} · {page.rows.length} records</p>
                <div className="history-records">
                    {page.rows.length === 0 && <p>No records on this page.</p>}
                    {page.rows.map(row => <details key={JSON.stringify(row.key)}>
                        <summary>{row.key.map(String).join(' / ')}</summary>
                        <pre>{JSON.stringify(row.value, null, 2)}</pre>
                    </details>)}
                </div>
            </>}
            <button type="button" disabled={loading || cursors.length === 1} onClick={() => setCursors(cursors.slice(0, -1))}>Previous page</button>
            <button type="button" disabled={loading || !page?.next} onClick={() => setCursors([...cursors, page!.next!])}>Next page</button>
        </>}
    </section>
}
