/**
 * RunAgentInput — the request body POSTed to the AG-UI run endpoint.
 * Camelcase wire format, mirroring `ag_ui.core.RunAgentInput`.
 */
import type { AguiMessage } from './events'

export interface RunAgentInput {
    threadId: string
    runId: string
    messages: AguiMessage[]
    tools: unknown[]
    context: unknown[]
    state: Record<string, unknown>
    forwardedProps: Record<string, unknown>
    /** Answers to the interrupts of the previous RUN_FINISHED, if any. */
    resume?: ResumeEntry[]
}

/**
 * A per-interrupt response in the resume array — how the client answers a
 * RUN_FINISHED interrupt outcome (tool confirmation, escalation, …).
 * For tool confirmations the payload is `{ approved: boolean }`, plus `editedArgs` on an approval
 * that changes the call's arguments (ADR 0217).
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
