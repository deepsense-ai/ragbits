/**
 * Interrupt responses — how a client answers a confirmation card.
 *
 * `ChatStore.respondToConfirmation(id, response)` takes one of these. Each kind maps to one resume
 * payload on the wire, the same payloads the positional `(id, confirmed, editedArgs, answer)` form
 * has always sent, so servers and replayed logs see no difference.
 */
import type { QuestionnaireAnswer } from './events'

/** Run the tool call with the arguments it proposed. Resume payload: `{ approved: true }`. */
export interface ApproveInterruptResponse {
    kind: 'approve'
}

/** Decline the tool call. Resume payload: `{ approved: false }`. */
export interface RejectInterruptResponse {
    kind: 'reject'
}

/**
 * Run the tool call with these arguments instead of the proposed ones. Resume payload:
 * `{ approved: true, editedArgs }` (the AG-UI `editedArgs` payload); the server decides whether it
 * accepts them.
 */
export interface ApproveEditedInterruptResponse {
    kind: 'approveEdited'
    editedArgs: Record<string, unknown>
}

/**
 * Answer a questionnaire card. `answer` is the resume payload verbatim, and the card becomes
 * `answered`, neither approved nor declined.
 */
export interface AnswerInterruptResponse {
    kind: 'answer'
    answer: QuestionnaireAnswer
}

/** One answer to a confirmation card, discriminated by `kind`. */
export type InterruptResponse =
    | ApproveInterruptResponse
    | RejectInterruptResponse
    | ApproveEditedInterruptResponse
    | AnswerInterruptResponse

const INTERRUPT_RESPONSE_KINDS: ReadonlySet<string> = new Set([
    'approve',
    'reject',
    'approveEdited',
    'answer',
])

const isPlainRecord = (value: unknown): value is Record<string, unknown> =>
    typeof value === 'object' && value !== null && !Array.isArray(value)

/**
 * The typed response for the positional arguments `(confirmed, editedArgs, answer)`.
 *
 * `answer` wins over `confirmed`; `editedArgs` only counts on an approval.
 */
export function interruptResponseOf(
    confirmed: boolean,
    editedArgs?: Record<string, unknown>,
    answer?: QuestionnaireAnswer
): InterruptResponse {
    if (answer != null) return { kind: 'answer', answer }
    if (!confirmed) return { kind: 'reject' }
    return editedArgs !== undefined ? { kind: 'approveEdited', editedArgs } : { kind: 'approve' }
}

/** The `payload` of the resume entry that carries `response`. */
export function resumePayloadOf(response: InterruptResponse): Record<string, unknown> {
    switch (response.kind) {
        case 'approve':
            return { approved: true }
        case 'reject':
            return { approved: false }
        case 'approveEdited':
            return { approved: true, editedArgs: response.editedArgs }
        case 'answer':
            return response.answer
    }
}

/**
 * `response` itself, after checking its shape at runtime — a caller without TypeScript can pass
 * anything. Throws `TypeError` naming the problem before any state changes.
 */
export function checkedInterruptResponse(response: unknown): InterruptResponse {
    if (!isPlainRecord(response) || typeof response.kind !== 'string' || !INTERRUPT_RESPONSE_KINDS.has(response.kind)) {
        throw new TypeError(
            'respondToConfirmation: response must be an InterruptResponse with kind ' +
                '"approve", "reject", "approveEdited" or "answer"'
        )
    }
    if (response.kind === 'approveEdited' && !isPlainRecord(response.editedArgs)) {
        throw new TypeError('respondToConfirmation: an "approveEdited" response needs an editedArgs object')
    }
    if (response.kind === 'answer' && !isPlainRecord(response.answer)) {
        throw new TypeError('respondToConfirmation: an "answer" response needs an answer object')
    }
    return response as unknown as InterruptResponse
}
