/**
 * The feedback seam ConversationView renders against.
 *
 * Note what is NOT in here: the ratings themselves. `FeedbackApi` holds only things whose identity
 * is stable for the life of a conversation (callbacks, the server's category vocabulary), so a
 * single stable object can be handed to every memoized row. The ratings travel separately, as a
 * map ConversationView indexes per row — that way rating a message re-renders that message's row
 * and not the other two hundred.
 *
 * Omit the whole thing (a read-only replay, an event-browser view) and no feedback UI renders.
 */
import type { FeedbackDetail, Rating } from '@ragbits/agui'

export interface FeedbackApi {
    /** Which thumbs the server enabled (`/api/config`) — it validates what it advertises. */
    allowUp: boolean
    allowDown: boolean
    /** Reasons offered next to a thumbs-down; empty → free text only. Comes from `/api/config`. */
    categories: readonly string[]
    /**
     * `null` un-rates. `detail` carries the optional category/comment of a thumbs-down.
     *
     * Omitting `detail` means "rate it, keep any note I already wrote" — the server preserves the
     * stored category/comment. Passing it (even with nulls) overwrites them.
     */
    onRate: (
        messageId: string,
        rating: Rating | null,
        detail?: FeedbackDetail
    ) => void
}
