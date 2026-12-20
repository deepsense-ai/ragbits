/**
 * AG-UI transport: POST a RunAgentInput, stream back parsed AG-UI events.
 * fetch + SSE only — no RxJS, no protocol SDK.
 */
import type { AguiEvent } from './events'
import type { RunAgentInput } from './input'
import { SseParser } from './sse'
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
}

/** A transport failure carrying the HTTP status, so callers can tell e.g. a 401 (expired auth) from
 *  a generic failure. `status` is undefined for a network error (no response at all). */
export class RunAgentError extends ApiError {
    constructor(message: string, status?: number, response?: Response, detail: string | null = null) {
        super(message, status, response, detail)
        this.name = 'RunAgentError'
    }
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

    let closed = false
    const close = () => {
        if (!closed) {
            closed = true
            handlers.onClose()
        }
    }

    void (async () => {
        try {
            const response = await fetchApiResponse(url, {
                method: 'POST',
                headers: options.headers,
                body: JSON.stringify(input),
                signal,
            }, {
                fetchFn: options.fetchFn,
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
            if (!response.body) {
                throw new RunAgentError('AG-UI endpoint returned no response body')
            }

            const parser = new SseParser()
            const decoder = new TextDecoder()
            const reader = response.body.getReader()

            let terminal = false
            const emit = (payload: string) => {
                let event: AguiEvent
                try {
                    event = JSON.parse(payload) as AguiEvent
                } catch {
                    throw new RunAgentError('Malformed AG-UI event data')
                }
                if (!event || typeof event.type !== 'string' || !event.type) {
                    throw new RunAgentError('AG-UI event has no type')
                }
                if (event.type === 'RUN_FINISHED' || event.type === 'RUN_ERROR') {
                    terminal = true
                }
                handlers.onEvent(event)
            }

            for (;;) {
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
            close()
        }
    })()

    return () => controller.abort()
}
