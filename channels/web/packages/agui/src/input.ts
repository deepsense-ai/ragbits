import type { AguiFilePart, AguiTextPart } from './events'

/** Actual request parts. Inline bytes require a MIME type, URL references may omit it. */
export type RunInputPart = AguiTextPart | {
    type: AguiFilePart['type']
    source:
        | { type: 'data'; value: string; mimeType: string }
        | { type: 'url'; value: string; mimeType?: string | null }
    metadata?: unknown
}

/** Outgoing messages follow the role-specific AG-UI schema. Replay uses the more permissive AguiMessage. */
export type RunInputMessage = {
    id: string
    name?: string | null
    encryptedValue?: string | null
} & (
    | { role: 'user'; content: string | RunInputPart[] }
    | { role: 'developer' | 'system' | 'reasoning'; content: string }
    | {
        role: 'assistant'
        content?: string | null
        toolCalls?: Array<{
            id: string
            type?: 'function'
            function: { name: string; arguments: string }
            encryptedValue?: string | null
        }> | null
    }
    | { role: 'tool'; content: string; toolCallId: string; error?: string | null }
    | { role: 'activity'; activityType: string; content: Record<string, unknown> }
)

/** The JSON body POSTed to /agui, in the camelCase wire format of ag_ui.core.RunAgentInput. */
export interface RunAgentInput {
    threadId: string
    runId: string
    parentRunId?: string | null
    messages: RunInputMessage[]
    tools: Array<{ name: string; description: string; parameters?: unknown }>
    context: Array<{ description: string; value: string }>
    state: Record<string, unknown>
    forwardedProps: Record<string, unknown>
    /** Answers to the interrupts of the previous RUN_FINISHED, if any. */
    resume?: ResumeEntry[] | null
}

/**
 * A per-interrupt response in the resume array — how the client answers a
 * RUN_FINISHED interrupt outcome (tool confirmation, escalation, …).
 * For tool confirmations the payload is `{ approved: boolean }`, plus `editedArgs` on an approval
 * that changes the call's arguments.
 */
export interface ResumeEntry {
    interruptId: string
    status: 'resolved' | 'cancelled'
    payload?: unknown
}

export function newId(): string {
    if (typeof crypto !== 'undefined' && 'randomUUID' in crypto) {
        return crypto.randomUUID()
    }
    return `id-${Date.now().toString(36)}-${Math.round(Math.random() * 1e9).toString(36)}`
}
