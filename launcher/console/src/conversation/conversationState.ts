/**
 * What the console needs to know about one conversation before it renders it: how to address it,
 * and what to say when there is nothing to show.
 *
 * Kept apart from the page for the same reason the dashboard's state is: these are the decisions
 * worth testing, and none of them need a DOM.
 */

import type { ReplayTurn } from '@ragbits/agui'

/** The launcher's conversation payload — the agent's replay shape, plus what only this copy knows. */
export interface ConversationPayload {
    conversation_id: string
    tenant_id: string
    agent: string
    title: string | null
    sdk: string | null
    /** The channel the conversation was started through (`web`, `slack`); null on older rows. */
    channel: string | null
    status: string | null
    user_id: string | null
    /** The person behind `user_id`, resolved by the project's host — see `listState.ownerLabel`. */
    user_name?: string | null
    user_email?: string | null
    created_at: string | null
    updated_at: string | null
    /** Always `false` here: an operator is never a conversation's owner. */
    owned: boolean
    permission: string
    turns: ReplayTurn[]
    content: { state: string; removed_at?: string | null; removal_reason?: string | null }
    /** Where a stored `/blobs/{sha}` reference resolves — the launcher's own copy of the bytes. */
    asset_base: string
}

/** Which conversation a console URL names. All three parts, because an id alone names nothing. */
export interface ConversationTarget {
    agent: string
    tenantId: string
    conversationId: string
}

export const CONVERSATION_ROUTE = '/admin/conversation'

/**
 * The console URL for one conversation.
 *
 * Query parameters rather than path segments: a conversation id is whatever the client sent as its
 * thread id and may contain a slash (#236), which a path segment cannot carry — and the tenant is
 * part of the address, since the launcher's record is cross-tenant.
 */
export function conversationHref(target: ConversationTarget): string {
    const query = new URLSearchParams({
        agent: target.agent,
        tenant: target.tenantId,
        id: target.conversationId,
    })
    return `${CONVERSATION_ROUTE}?${query}`
}

/** Read a target back out of a console URL's query string, or `null` if it does not name one. */
export function conversationTarget(search: string): ConversationTarget | null {
    const query = new URLSearchParams(search)
    const agent = query.get('agent')
    const tenantId = query.get('tenant')
    const conversationId = query.get('id')
    if (!agent || !tenantId || !conversationId) return null
    return { agent, tenantId, conversationId }
}

/** The launcher route that answers with the transcript. */
export function conversationEndpoint(target: ConversationTarget): string {
    const query = new URLSearchParams({
        tenant_id: target.tenantId,
        conversation_id: target.conversationId,
    })
    return `/api/agents/${encodeURIComponent(target.agent)}/conversation?${query}`
}

export interface StateNotice {
    heading: string
    detail: string
}

/** When a conversation's transcript was removed, and under what policy — both optional. */
export interface RemovalRecord {
    removed_at?: string | null
    removal_reason?: string | null
}

/**
 * " on 25 August 2026 by a retention policy", or as much of it as the record actually knows.
 *
 * Neither half is invented: a marker written before the reason was recorded, or by something that
 * did not name itself, produces the shorter sentence rather than a plausible one.
 */
function describeRemoval(removed?: RemovalRecord): string {
    const at = removed?.removed_at ? new Date(removed.removed_at) : null
    const when = at && !Number.isNaN(at.getTime()) ? ` on ${at.toLocaleString()}` : ''
    const why = removed?.removal_reason === 'retention' ? ' by a retention policy' : ''
    return `${when}${why}`
}

/**
 * What to tell an operator looking at a conversation with no transcript in it.
 *
 * Every state but `readable` lands here, including ones this console does not know: the launcher's
 * state is an open set, so a value added on the server — an encrypted conversation, some later
 * marker — is reported honestly rather than rendered as an empty conversation. Saying "there is
 * nothing here" when the truth is "we cannot show it" is the one mistake this screen exists to
 * avoid.
 *
 * `partial` is the one notice shown *above* a transcript rather than instead of one.
 */
export function stateNotice(state: string, removed?: RemovalRecord): StateNotice {
    switch (state) {
        case 'no-content':
            return {
                heading: 'No messages stored',
                detail:
                    'Nothing was ever stored here, or the messages were removed before the record began saying so. Either way this conversation has no transcript to show.',
            }
        case 'purged':
            return {
                heading: 'Messages removed',
                detail: `This conversation’s messages were removed${describeRemoval(removed)}. The record stays — its usage and its labels outlive its content — but there is no transcript to read.`,
            }
        case 'partial':
            return {
                heading: 'Earlier messages removed',
                detail: `What follows is only part of this conversation: everything before it was removed${describeRemoval(removed)}, and the turns since are all that remain.`,
            }
        case 'erased':
            return {
                heading: 'Erased',
                detail:
                    'This conversation was erased at its owner’s request. Its content is gone from the agent and from this copy, and does not come back.',
            }
        case 'encrypted':
            return {
                heading: 'Encrypted',
                detail:
                    'This conversation’s content is encrypted. What is shown here is everything this console can read without the key.',
            }
        default:
            return {
                heading: 'Content unavailable',
                detail: `The launcher reports this conversation as “${state}”, which this console does not know how to render. Everything it does know is below.`,
            }
    }
}

/**
 * Whether a row the analytics side produced can be opened, and as what.
 *
 * Two conditions, both about honesty rather than taste. The answer has to have come from the
 * project's host (`source === 'host'`), which is the side that holds the transcript; a payload from
 * anything else names a conversation nothing here can open. And the row has to name its tenant: the
 * read model is cross-tenant, so an id without one addresses nothing — better no link than a link
 * that opens somebody else's conversation of the same name.
 */
export function openableConversation(
    agent: string,
    row: Record<string, unknown>,
    source: string | undefined
): ConversationTarget | null {
    if (source !== 'host') return null
    const tenantId = row.tenant_id
    const conversationId = row.conversation_id
    // Strings, not merely present: a pivot that groups conversations aggregates the id column into
    // a *count*, so a row from one carries a number here and names no conversation at all. Reading
    // the type is what keeps an aggregated row from linking to the id `7`.
    if (typeof tenantId !== 'string' || !tenantId) return null
    if (typeof conversationId !== 'string' || !conversationId) return null
    return { agent, tenantId, conversationId }
}
