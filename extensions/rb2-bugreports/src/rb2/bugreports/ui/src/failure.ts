/** What a failed report says, by status: never a generic "could not submit". */
import { HistoryApiError } from '@ragbits/agui'
import type { ReportTurn } from './selection'

const LABEL_CHARS = 40

/** "about 5 minutes" for a `Retry-After`, or a plain "a little while". */
export function waitPhrase(seconds: number | undefined): string {
    if (seconds === undefined) return 'a little while'
    if (seconds < 90) return 'a minute'
    if (seconds < 5400) return `about ${Math.round(seconds / 60)} minutes`
    return `about ${Math.round(seconds / 3600)} hours`
}

/** The turn a 404's reason names, when it names one of the selected ids. */
function namedTurn(detail: string, turns: readonly ReportTurn[], selected: readonly string[]): ReportTurn | undefined {
    return turns.find((turn) => selected.includes(turn.id) && detail.includes(turn.id))
}

export interface FailureContext {
    turns: readonly ReportTurn[]
    selected: readonly string[]
}

/** The message for a failed send. The draft is always kept, and the message says so. */
export function describeFailure(error: unknown, { turns, selected }: FailureContext): string {
    if (!(error instanceof HistoryApiError)) {
        return 'Could not reach the server. Your report is kept here: check your connection and send it again.'
    }
    const detail = error.message
    switch (error.status) {
        case 401:
            return 'Your session expired. Sign in again, then send the report: what you wrote is kept.'
        case 403:
            return 'A verified account is required to file a report. Verify your account, then send it again: what you wrote is kept.'
        case 404: {
            const turn = namedTurn(detail, turns, selected)
            if (turn) {
                return `Turn ${turn.number} (“${turn.text.slice(0, LABEL_CHARS)}”) cannot be shared. Go back and deselect it, or send the report without messages.`
            }
            return selected.length > 0
                ? 'One of the selected messages cannot be shared (the conversation may have changed, or the message is too old to include). Go back and deselect it, or send the report without messages.'
                : 'The conversation could not be found. Try again from the conversation, or file the report from a new chat.'
        }
        case 422:
            return 'The server refused this report as invalid: the description may be too long or too many messages may be selected. Adjust it and send again.'
        case 429:
            return `Too many reports were filed recently. Try again in ${waitPhrase(error.retryAfterSeconds)}: what you wrote is kept.`
        default:
            return `The server had a problem (HTTP ${error.status}). Your report is kept here: try again in a moment.`
    }
}

/**
 * What a failed preview says. Nothing is sent without one, so it names what to do. A selected id
 * the server does not hold is no failure (it previews as a missing turn): a 404 is about the
 * conversation, which is gone or no longer the filer's.
 */
export function describePreviewFailure(error: unknown): string {
    if (error instanceof HistoryApiError && error.status === 404) {
        return 'This conversation can no longer be shared: it may have been deleted. Go back and send the report without messages.'
    }
    if (error instanceof HistoryApiError && error.status === 403) {
        return 'A verified account is required to share messages with a report.'
    }
    return 'Could not load what would be shared. Try again, or go back and send the report without messages.'
}
