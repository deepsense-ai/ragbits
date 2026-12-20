/**
 * Async-iterable streaming on top of `runAgent`, plus a small typed builder for `RunAgentInput`.
 *
 * `runAgent` stays the single transport: this module only adapts its callbacks to a pull-based
 * iterator. Protocol validation, ID matching, cancellation and HTTP errors are therefore identical.
 */
import type { AguiEvent, RunErrorEvent, RunFinishedEvent, RunInterrupt } from './events'
import type { RunAgentInput, RunInputMessage, RunInputPart } from './input'
import { newId } from './input'
import { runAgent, type RunAgentOptions } from './client'

/** Optional request fields. Anything omitted gets a fresh ID or an empty default. */
export interface AgentRequestFields {
    /** Reuse a conversation. Defaults to a fresh ID; pass `''` to let the server allocate one. */
    threadId?: string
    /** Defaults to a fresh ID. Use a new run ID for every request. */
    runId?: string
    parentRunId?: string | null
    /** With text input, earlier messages sent before the new user message. */
    messages?: RunInputMessage[]
    tools?: RunAgentInput['tools']
    context?: RunAgentInput['context']
    state?: RunAgentInput['state']
    forwardedProps?: RunAgentInput['forwardedProps']
    /** Answers to the interrupts of the previous run's `RUN_FINISHED`. */
    resume?: RunAgentInput['resume']
}

/** A user message with a fresh ID. */
export function userMessage(content: string | RunInputPart[]): RunInputMessage {
    return { id: newId(), role: 'user', content }
}

/**
 * Build a complete `RunAgentInput`.
 *
 * Text becomes one user message appended after `fields.messages`. An object is completed with
 * `fields` taking precedence. Missing IDs are generated, missing lists and maps are empty. A
 * complete `RunAgentInput` passes through with its IDs unchanged.
 */
export function agentRequest(
    inputOrText: string | AgentRequestFields = {},
    fields: AgentRequestFields = {},
): RunAgentInput {
    const base: AgentRequestFields = typeof inputOrText === 'string'
        ? { ...fields, messages: [...(fields.messages ?? []), userMessage(inputOrText)] }
        : { ...inputOrText, ...definedFields(fields) }
    const input: RunAgentInput = {
        threadId: base.threadId ?? newId(),
        runId: base.runId || newId(),
        messages: base.messages ?? [],
        tools: base.tools ?? [],
        context: base.context ?? [],
        state: base.state ?? {},
        forwardedProps: base.forwardedProps ?? {},
    }
    if (base.parentRunId !== undefined) input.parentRunId = base.parentRunId
    if (base.resume !== undefined) input.resume = base.resume
    return input
}

function definedFields(fields: AgentRequestFields): AgentRequestFields {
    return Object.fromEntries(
        Object.entries(fields).filter(([, value]) => value !== undefined),
    ) as AgentRequestFields
}

/** Request fields and transport options in one object. */
export interface StreamAgentOptions extends RunAgentOptions, AgentRequestFields {}

/**
 * One agent run as an async iterable of AG-UI events. Iterate it once.
 *
 * The request starts on the first `next()`. Every validated event is yielded, including
 * `RUN_FINISHED`, `RUN_ERROR` and the events that follow the reply (suggestions, a late save
 * failure), until the server closes the stream. A transport or protocol failure is thrown from
 * the iterator after the events received before it: a `RunAgentError` (an `ApiError`) for HTTP
 * refusals and malformed streams, or the underlying error for a network failure. `cancel()`,
 * the `signal` option or leaving the loop early ends iteration without an error.
 */
export interface AgentStream extends AsyncIterable<AguiEvent> {
    /** The request as sent, with generated IDs filled in. */
    readonly input: RunAgentInput
    /** The requested thread, or the one `RUN_STARTED` assigned when the request sent `''`. */
    readonly threadId: string
    readonly runId: string
    /** The `RUN_FINISHED` event, once received. */
    readonly finished: RunFinishedEvent | undefined
    /** The `RUN_ERROR` event, once received. */
    readonly runError: RunErrorEvent | undefined
    /** Interrupts of an `interrupt` outcome. Answer them with `resume` on the next request. */
    readonly interrupts: RunInterrupt[]
    /** Abort the request. Buffered events are dropped and iteration ends without an error. */
    cancel(): void
}

/**
 * Stream an agent run as an async iterable.
 *
 * ```ts
 * const run = streamAgent('/agui', 'Where is my order?')
 * for await (const event of run) console.log(event.type)
 * const next = streamAgent('/agui', 'And the invoice?', { threadId: run.threadId })
 * ```
 */
export function streamAgent(
    url: string,
    inputOrText: string | AgentRequestFields,
    options: StreamAgentOptions = {},
): AgentStream {
    const { headers, signal, fetchFn, onAuthError, ...fields } = options
    const input = agentRequest(inputOrText, fields)
    return new AgentEventStream(url, input, { headers, signal, fetchFn, onAuthError })
}

class AgentEventStream implements AgentStream {
    readonly input: RunAgentInput
    finished: RunFinishedEvent | undefined
    runError: RunErrorEvent | undefined
    private assignedThreadId: string | undefined
    private readonly queue: AguiEvent[] = []
    private failure: Error | undefined
    private closed = false
    private cancelled = false
    private started = false
    private iterated = false
    private abort: (() => void) | undefined
    private wake: (() => void) | undefined

    constructor(
        private readonly url: string,
        input: RunAgentInput,
        private readonly options: RunAgentOptions,
    ) {
        this.input = input
    }

    get threadId(): string {
        return this.input.threadId || this.assignedThreadId || ''
    }

    get runId(): string {
        return this.input.runId
    }

    get interrupts(): RunInterrupt[] {
        const outcome = this.finished?.outcome
        return outcome?.type === 'interrupt' ? outcome.interrupts ?? [] : []
    }

    cancel(): void {
        if (this.cancelled) return
        this.cancelled = true
        this.queue.length = 0
        this.abort?.()
        this.notify()
    }

    [Symbol.asyncIterator](): AsyncIterator<AguiEvent> {
        if (this.iterated) throw new TypeError('An agent stream can be iterated only once.')
        this.iterated = true
        // Keep one reader waiting on the transport even when a caller pipelines next() calls.
        let pending = Promise.resolve()
        return {
            next: () => {
                const result = pending.then(() => this.next())
                pending = result.then(() => undefined, () => undefined)
                return result
            },
            return: async () => {
                this.cancel()
                return { done: true, value: undefined }
            },
        }
    }

    private start(): void {
        this.started = true
        if (this.cancelled) return
        this.abort = runAgent(this.url, this.input, {
            onEvent: event => {
                if (this.cancelled) return
                if (event.type === 'RUN_STARTED' && event.threadId) this.assignedThreadId ??= event.threadId
                if (event.type === 'RUN_FINISHED') this.finished = event
                if (event.type === 'RUN_ERROR') this.runError = event
                this.queue.push(event)
                this.notify()
            },
            onError: error => {
                this.failure = error
                this.notify()
            },
            onClose: () => {
                this.closed = true
                this.notify()
            },
        }, this.options)
    }

    private notify(): void {
        const wake = this.wake
        this.wake = undefined
        wake?.()
    }

    private async next(): Promise<IteratorResult<AguiEvent>> {
        if (!this.started) this.start()
        for (;;) {
            // An aborted signal drops buffered events, as runAgent does for its own delivery.
            if (this.options.signal?.aborted) this.cancel()
            if (this.cancelled) return { done: true, value: undefined }
            const event = this.queue.shift()
            if (event) return { done: false, value: event }
            if (this.failure) {
                const failure = this.failure
                this.failure = undefined
                this.cancelled = true
                throw failure
            }
            if (this.closed) return { done: true, value: undefined }
            await new Promise<void>(resolve => { this.wake = resolve })
        }
    }
}
