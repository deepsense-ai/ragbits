/**
 * AG-UI transport: POST a RunAgentInput, stream back parsed AG-UI events.
 * fetch + SSE only — no RxJS, no protocol SDK.
 */
import type { AguiEvent } from './events'
import type { RunAgentInput } from './input'
import { SseParser } from './sse'
import { isWireEvent } from './wire'
import { ApiError, apiErrorDetail, fetchApiResponse } from './transport'

export interface RunAgentHandlers {
    onEvent: (event: AguiEvent) => void
    /** Transport-level failure (network, HTTP status, malformed stream). */
    onError: (error: Error) => void
    /** Stream ended (normally or after abort). Always called exactly once. */
    onClose: () => void
}

export interface RunAgentOptions {
    headers?: Record<string, string>
    signal?: AbortSignal
    fetchFn?: typeof fetch
    /** Called on a 401 response, before `onError` receives the `RunAgentError`. */
    onAuthError?: () => void
}

/** A transport failure carrying the HTTP status, so callers can tell e.g. a 401 (expired auth) from
 *  a generic failure. `status` is undefined for a network error (no response at all). */
export class RunAgentError extends ApiError {
    constructor(message: string, status?: number, response?: Response, detail: string | null = null) {
        super(message, status, response, detail)
        this.name = 'RunAgentError'
    }
}

// Keep unknown event types visible to plugins. Validate the fields the live fold relies on
// independently of the more permissive event shapes used for replay.
function parseEvent(payload: string, runId: string, threadId: string): AguiEvent {
    let event: AguiEvent
    try {
        event = JSON.parse(payload) as AguiEvent
    } catch {
        throw new RunAgentError('Malformed AG-UI event data')
    }
    if (!isWireEvent(event)) throw new RunAgentError('Malformed AG-UI wire event')
    const invalid = () => new RunAgentError(`Malformed AG-UI ${event.type} event`)
    switch (event.type) {
        case 'RUN_STARTED':
        case 'RUN_FINISHED':
        case 'RUN_ERROR':
            // Legacy servers omit IDs. In particular RUN_ERROR can be the sole frame of a refusal.
            if (('runId' in event && event.runId !== runId) ||
                ('threadId' in event && (typeof event.threadId !== 'string' || (threadId && event.threadId !== threadId)))) {
                throw new RunAgentError(`AG-UI ${event.type} does not match the requested run or thread`)
            }
            if (event.type === 'RUN_ERROR' && (typeof event.message !== 'string' ||
                (event.code != null && typeof event.code !== 'string'))) throw invalid()
            if (event.type === 'RUN_FINISHED' && event.outcome != null) {
                const { type, interrupts } = event.outcome
                if (type !== 'success' && type !== 'interrupt') throw invalid()
                if (type === 'interrupt' && (!Array.isArray(interrupts) || !interrupts.length ||
                    interrupts.some(i => !i || typeof i.id !== 'string' || typeof i.reason !== 'string'))) throw invalid()
            }
            break
        case 'TEXT_MESSAGE_CONTENT':
        case 'REASONING_MESSAGE_CONTENT':
        case 'THINKING_TEXT_MESSAGE_CONTENT':
        case 'TOOL_CALL_ARGS':
            if (typeof event.delta !== 'string') throw invalid()
            break
        case 'TEXT_MESSAGE_CHUNK':
            if (event.delta != null && typeof event.delta !== 'string') throw invalid()
            break
        case 'STATE_DELTA':
            if (!Array.isArray(event.delta)) throw invalid()
            break
        case 'ACTIVITY_DELTA':
            if (!Array.isArray(event.patch)) throw invalid()
            break
        case 'CUSTOM':
            if (typeof event.name !== 'string') throw invalid()
            break
    }
    return event
}

/**
 * Run an agent turn. Returns a cancel function that aborts the stream
 * (onClose still fires; no onError for a deliberate abort).
 */
export function runAgent(
    url: string,
    input: RunAgentInput,
    handlers: RunAgentHandlers,
    options: RunAgentOptions = {}
): () => void {
    const controller = new AbortController()
    const signals = [controller.signal, options.signal].filter(
        (s): s is AbortSignal => s !== undefined
    )
    const signal = signals.length > 1 ? AbortSignal.any(signals) : signals[0]

    const { runId } = input
    let threadId = input.threadId
    let closed = false
    const close = () => {
        if (!closed) {
            closed = true
            handlers.onClose()
        }
    }

    void (async () => {
        let reader: ReadableStreamDefaultReader<Uint8Array> | undefined
        const cancelReader = () => { void reader?.cancel?.().catch(() => {}) }
        try {
            const response = await fetchApiResponse(url, {
                method: 'POST',
                headers: options.headers,
                body: JSON.stringify(input),
                signal,
            }, {
                fetchFn: options.fetchFn,
                onAuthError: options.onAuthError,
                headers: { 'content-type': 'application/json', accept: 'text/event-stream' },
            })
            if (!response.ok) {
                // Surface FastAPI's HTTPException(detail=…) — the server's actual reason (e.g. the
                // "request body too large" 413 or a throttle's retry message) — rather than a bare
                // status line. Defensive parse: a non-JSON error body falls back to the status text.
                const detail = await apiErrorDetail(response)
                throw new RunAgentError(
                    detail ??
                        `AG-UI endpoint responded ${response.status} ${response.statusText}`,
                    response.status, response, detail
                )
            }
            const mediaType = response.headers?.get('content-type')?.split(';')[0].trim().toLowerCase()
            if (mediaType && mediaType !== 'text/event-stream') {
                throw new RunAgentError('AG-UI endpoint did not return text/event-stream')
            }
            if (!response.body) {
                throw new RunAgentError('AG-UI endpoint returned no response body')
            }

            const parser = new SseParser()
            const decoder = new TextDecoder()
            reader = response.body.getReader()
            signal.addEventListener('abort', cancelReader, { once: true })
            let started = false
            let terminal = false
            const emit = (payload: string) => {
                // A single read can contain many frames. onEvent can synchronously cancel the run.
                signal.throwIfAborted()
                const event = parseEvent(payload, runId, threadId)
                // An empty request threadId asks the runtime to allocate one. Pin that ID
                // for the rest of the stream, just as if the client had supplied it.
                if (event.type === 'RUN_STARTED') {
                    if (started) throw new RunAgentError('AG-UI stream contains multiple run starts')
                    started = true
                    if (!threadId && event.threadId) threadId = event.threadId
                }
                if (terminal && (event.type === 'RUN_STARTED' || event.type === 'RUN_FINISHED')) {
                    throw new RunAgentError('AG-UI stream contains another run after its terminal event')
                }
                if (event.type === 'RUN_FINISHED' || event.type === 'RUN_ERROR') {
                    terminal = true
                }
                handlers.onEvent(event)
            }

            for (;;) {
                signal.throwIfAborted()
                const { done, value } = await reader.read()
                if (done) break
                for (const payload of parser.push(
                    decoder.decode(value, { stream: true })
                )) {
                    emit(payload)
                }
            }
            for (const payload of parser.push(decoder.decode())) emit(payload)
            for (const payload of parser.end()) emit(payload)
            if (!terminal) throw new RunAgentError('AG-UI stream ended before RUN_FINISHED or RUN_ERROR')
        } catch (error) {
            if (signal?.aborted) return
            if (!(error instanceof RunAgentError && error.response)) controller.abort()
            handlers.onError(error instanceof Error ? error : new Error(String(error)))
        } finally {
            signal.removeEventListener('abort', cancelReader)
            reader?.releaseLock?.()
            close()
        }
    })()

    return () => controller.abort()
}
