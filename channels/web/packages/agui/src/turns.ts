/**
 * Turns: the timeline cut at the user's messages.
 *
 * A turn is a user item and everything the conversation shows until the next one — the agent's
 * run, its answer, a compaction marker. A turn's id is its user item's id, which is the id the
 * server stores the message under (`ragbits.user_message`), so a host can name a turn to the
 * server without translating — except when `stored` is false: a replay or snapshot that carried
 * no id gets one made up on the client, and the server knows nothing under it.
 */
import type { TimelineItem } from './reducer'

export interface Turn {
    /** The user item's `id`. */
    id: string
    /** Whether `id` is the id the server stores the message under. `false` for a turn whose id
     *  the client made up; a host must not send it back to the server. */
    stored: boolean
    /** The user item first, then everything up to the next user item. */
    items: TimelineItem[]
}

/**
 * Cut `items` into turns, in order. Items before the first user item (a replay that starts
 * mid-run) belong to no turn, and a compaction item continues the turn it falls in rather than
 * starting one. Pure: the items are the fold's own and are not copied.
 */
export function groupTurns(items: readonly TimelineItem[]): Turn[] {
    const turns: Turn[] = []
    for (const item of items) {
        if (item.kind === 'user') {
            turns.push({ id: item.id, stored: item.stored !== false, items: [item] })
        } else {
            turns[turns.length - 1]?.items.push(item)
        }
    }
    return turns
}

/**
 * The turn an assistant message belongs to: the turn (its user item first) whose items hold the
 * text item with this `messageId`, or `null` when no turn does — an unknown id, or a message
 * before the first user item. A host that starts selection from one answer uses it to pick that
 * answer together with the request it answers, and must leave a turn with `stored: false` alone:
 * the server knows nothing under its id. A message still streaming is found like any other;
 * whether it may be acted on is the caller's to decide. One scan; no other turn is built.
 */
export function turnOfMessage(items: readonly TimelineItem[], messageId: string): Turn | null {
    const at = items.findIndex((item) => item.kind === 'text' && item.messageId === messageId)
    let start = at
    while (start >= 0 && items[start].kind !== 'user') start -= 1
    const head = items[start]
    if (head === undefined || head.kind !== 'user') return null
    let end = at + 1
    while (end < items.length && items[end].kind !== 'user') end += 1
    return { id: head.id, stored: head.stored !== false, items: items.slice(start, end) }
}
