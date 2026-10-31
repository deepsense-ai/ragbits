import { useEffect, useRef, useState, type ReactNode } from 'react'
import type { DocumentSourceItem } from '@ragbits/agui'
import { ShellSurface, type ShellSurfaces } from '../extension/surfaces'

export interface DocumentSourceContext {
    /** Aborted on close, replacement, retry, or conversation/session change. */
    signal: AbortSignal
    apiUrl: string
    authHeaders?: Record<string, string>
}

/** Fetch a document on demand and return its display content (or a React viewer component). */
export type DocumentSourceRenderer = (
    source: DocumentSourceItem,
    context: DocumentSourceContext,
) => ReactNode | Promise<ReactNode>

type LoadState = { status: 'loading' } | { status: 'ready'; content: ReactNode } | { status: 'error' }

export function DocumentSourcePanel({
    source, renderDocumentSource, shell, apiUrl, authHeaders, onClose,
}: {
    source: DocumentSourceItem
    renderDocumentSource: DocumentSourceRenderer
    shell: ShellSurfaces
    apiUrl: string
    authHeaders?: Record<string, string>
    onClose: () => void
}) {
    const [attempt, setAttempt] = useState(0)
    const [state, setState] = useState<LoadState>({ status: 'loading' })
    // Inline host callbacks may change identity on every streamed token. Read the latest one
    // when opening or retrying, without restarting a document fetch for unrelated renders.
    const loader = useRef({ renderDocumentSource, apiUrl, authHeaders })
    loader.current = { renderDocumentSource, apiUrl, authHeaders }
    useEffect(() => {
        const controller = new AbortController()
        setState({ status: 'loading' })
        const { renderDocumentSource, apiUrl, authHeaders } = loader.current
        void (async () => {
            try {
                const content = await renderDocumentSource(source, {
                    signal: controller.signal, apiUrl, authHeaders,
                })
                if (!controller.signal.aborted) setState({ status: 'ready', content })
            } catch {
                if (!controller.signal.aborted) setState({ status: 'error' })
            }
        })()
        return () => controller.abort()
    }, [source, attempt])

    return (
        <ShellSurface shell={shell} kind="panel" id="document-source.panel" open onClose={onClose} title={source.title}>
            {state.status === 'loading' && <p role="status">Loading document…</p>}
            {state.status === 'ready' && state.content}
            {state.status === 'error' && (
                <div>
                    <p role="alert">Could not load this document.</p>
                    <button type="button" className="agui-button" onClick={() => setAttempt((value) => value + 1)}>
                        Retry
                    </button>
                </div>
            )}
        </ShellSurface>
    )
}
