/**
 * createClient — one configured entry point for a Ragbits server.
 *
 * The feature clients (`HistoryClient`, `ConnectionsClient`, `fetchUiConfig`, `runAgent`) each take
 * the base URL, headers, `fetch` and 401 hook separately. A custom client normally wants the same
 * four for every call, so this facade configures them once and hands out clients that share one
 * transport. The feature clients remain exported and unchanged for callers that need only one.
 */
import { runAgent, type RunAgentHandlers, type RunAgentOptions } from './client'
import { fetchUiConfig, type UiConfig } from './config'
import { ConnectionsClient } from './connections'
import { HistoryClient } from './history'
import { streamAgent, type AgentRequestFields, type AgentStream } from './stream'
import type { RunAgentInput } from './input'
import { apiRequestUrl, createApiTransport } from './transport'

export interface RagbitsClientOptions {
    /**
     * The API base: the server's origin plus any reverse-proxy prefix, without `/api` or `/agui`.
     * `http://localhost:8100`, `https://example.com/assistant`, or `''` for the page's own origin.
     */
    baseUrl: string
    /** Sent with every request, e.g. `{ Authorization: 'Bearer …' }` for a token-authenticated host. */
    headers?: Record<string, string>
    /** Replaces the global `fetch`, e.g. in tests, workers or a server-side runtime. */
    fetchFn?: typeof fetch
    /**
     * Called after any 401 response from any of this client's calls, before the call throws or
     * reports `onError`. Use it to show a sign-in prompt or to mint a new token.
     */
    onAuthError?: () => void
}

/** Per-run options. The client's headers, `fetch` and 401 hook apply; `headers` here add to them. */
export type RagbitsRunOptions = Pick<RunAgentOptions, 'headers' | 'signal'>

export interface RagbitsClient {
    /** The normalized API base, without a trailing slash. */
    readonly baseUrl: string
    /** The AG-UI run endpoint beneath the base, `POST`ed by `run`. */
    readonly aguiUrl: string
    /** Conversations: listing, replay, rename, delete, feedback, sharing and bug reports. */
    readonly history: HistoryClient
    /** The signed-in user's optional connections and their consent flows. */
    readonly connections: ConnectionsClient
    /** The server's `/api/config`, normalized; see `fetchUiConfig` for how failures resolve. */
    configuration(options?: { signal?: AbortSignal }): Promise<UiConfig>
    /**
     * Run one agent turn with a complete `RunAgentInput`, streaming parsed AG-UI events to
     * `handlers`. Same contract as `runAgent`. Returns the cancel function.
     */
    run(input: RunAgentInput, handlers: RunAgentHandlers, options?: RagbitsRunOptions): () => void
    /** Stream text or a complete request with this client's transport. */
    stream(input: string | AgentRequestFields, options?: RagbitsRunOptions & AgentRequestFields): AgentStream
    /**
     * A request beneath the API base, with this client's headers, credentials and 401 hook — for an
     * extension route no feature client covers. `path` is root-relative (`/api/…`). Returns the
     * unconsumed response, errors included; pass it to `requireApiSuccess` for the default errors.
     */
    request(path: string, init?: RequestInit): Promise<Response>
}

/** Per-run headers override the client's, matching names case-insensitively as HTTP does. */
function mergeHeaders(
    base: Record<string, string> | undefined,
    extra: Record<string, string> | undefined,
): Record<string, string> {
    const merged = { ...base }
    for (const [key, value] of Object.entries(extra ?? {})) {
        for (const existing of Object.keys(merged)) {
            if (existing.toLowerCase() === key.toLowerCase()) delete merged[existing]
        }
        merged[key] = value
    }
    return merged
}

/** Create a client for one Ragbits server. Construction makes no request. */
export function createClient(options: RagbitsClientOptions): RagbitsClient {
    const baseUrl = options.baseUrl.replace(/\/$/, '')
    const { headers, fetchFn, onAuthError } = options
    const shared = { baseUrl, headers, fetchFn, onAuthError }
    const aguiUrl = apiRequestUrl(baseUrl, '/agui')

    return {
        baseUrl,
        aguiUrl,
        history: new HistoryClient(shared),
        connections: new ConnectionsClient(shared),
        configuration: ({ signal } = {}) => fetchUiConfig(baseUrl, headers, { signal, fetchFn, onAuthError }),
        run: (input, handlers, runOptions = {}) =>
            runAgent(aguiUrl, input, handlers, {
                signal: runOptions.signal,
                headers: mergeHeaders(headers, runOptions.headers),
                fetchFn,
                onAuthError,
            }),
        stream: (input, runOptions = {}) =>
            streamAgent(aguiUrl, input, {
                ...runOptions,
                headers: mergeHeaders(headers, runOptions.headers),
                fetchFn,
                onAuthError,
            }),
        request: createApiTransport({ apiUrl: baseUrl, headers, fetchFn, onAuthError }),
    }
}
