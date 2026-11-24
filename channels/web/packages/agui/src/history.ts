/**
 * HistoryClient — the server-side conversation API.
 *
 * Wraps the endpoints the unified AG-UI server exposes around a conversation:
 *
 *   GET    /api/conversations          → the tenant's conversations, latest first
 *   GET    /api/conversations/replay   → turn-grouped AG-UI event replay + the ratings already given
 *   PATCH  /api/conversations          → rename the conversation (id in the JSON body)
 *   DELETE /api/conversations          → erase the conversation completely (id in the query)
 *   POST   /api/feedback               → rate one assistant message (idempotent: re-voting overwrites)
 *   DELETE /api/feedback?…             → un-rate it
 *   POST   /api/bug-reports            → file a bug report, with or without a conversation attached
 *
 * `load()` flattens the turn-grouped replay back into the flat `LogEntry[]` the fold consumes: each
 * turn's `user` payload becomes a local USER_MESSAGE entry, followed by that turn's wire events.
 * `store.loadLog((await load(id)).entries)` reconstructs the whole conversation.
 *
 * One client, not three: the base URL, the auth headers and `credentials: 'include'` are the same
 * for every one of these calls, and a second fetch wrapper would only duplicate them.
 */
import type { AguiEvent } from './events'
import { newId } from './input'
import { apiErrorDetail, createApiTransport } from './transport'
import type { LogEntry, UserAttachment } from './reducer'

/**
 * Server-side cap on a conversation title (rename and auto-title alike) — must track
 * `MAX_TITLE_LENGTH` in `core/rb2/src/rb2/serve/app.py`. No shared schema exists
 * between the Python server and this TS client, so this is a documented, not enforced, coupling;
 * within the frontend itself it's the one real constant instead of a duplicated literal.
 */
export const MAX_TITLE_LENGTH = 80

/** Thrown by `HistoryClient` methods that need the caller to branch on the HTTP status
 *  (e.g. treating a 404 differently from a validation failure), not just see a message. */
export class HistoryApiError extends Error {
    readonly status: number
    /** Seconds the server asked the caller to wait (`Retry-After`), when it did. */
    readonly retryAfterSeconds?: number

    constructor(status: number, message: string, retryAfterSeconds?: number) {
        super(message)
        this.name = 'HistoryApiError'
        this.status = status
        if (retryAfterSeconds !== undefined) this.retryAfterSeconds = retryAfterSeconds
    }
}

/** What the caller may do with a conversation: view it, or view and reply. Mirrors the server's
 *  `Permission` (ADR 0017); the owner is always `write`. */
export type SharePermission = 'read' | 'write'

export interface ConversationSummary {
    conversationId: string
    title: string | null
    sdk: string | null
    status: string | null
    createdAt: string | null
    updatedAt: string | null
    /** Whether the caller owns this conversation. `false` => shared with them. */
    owned: boolean
    /** The owner's display name when this conversation is shared with the caller; `null` when they own it. */
    sharedBy: string | null
    /** `write` => the caller may reply in it, not just read it. */
    permission: SharePermission
    /** When the caller was given it, on a row shared with them; `null` on their own rows. */
    sharedAt?: string | null
    /** A share addressed to this caller personally that they have never opened — badge it as new.
     *  Always `false` for their own conversations and for ones merely reachable via the org link. */
    unseen: boolean
    /** On the caller's OWN rows: how many people hold this conversation — grants plus invites not
     *  yet claimed. `0` on a private one, and on every row shared *with* the caller (whose reach is
     *  the owner's business, not theirs). */
    sharedWith: number
    /** On the caller's OWN rows: whether the org link is open, which reaches everyone in the tenant
     *  who has the URL — a wider door than any count of people. */
    orgLink: boolean
    /** The conversation this one was started from — its parent (ADR 0261) — or `null`. It may name a
     *  conversation the listing does not carry (erased since, or in another list); the sidebar then
     *  lists this one as if it had none. */
    parentConversationId: string | null
}

/** A row action the sidebar can offer; each still needs the host to enable it (`onDeleted` etc.). */
export const SECTION_ACTIONS = ['delete', 'rename', 'share'] as const
export type SectionAction = (typeof SECTION_ACTIONS)[number]

/** Where a section sits in the scrolling list: right after the caller's own conversations
 *  (`after_owned`) or after those sections (`after_shared`). "Shared with you" is a block of its own
 *  below the list (ADR 0216). */
export type SectionPlacement = 'after_owned' | 'after_shared'

/** A named group of conversations a server extension lifted out of the owned list (the
 *  `sections` of `GET /api/conversations`; see `TurnHooks.augment_conversation_list`). */
export interface ConversationSection {
    id: string
    title: string
    conversations: ConversationSummary[]
    /** The row actions the sidebar may offer on these rows; the server's `actions`, default `['delete']`. */
    actions: SectionAction[]
    /** Extra text in the delete confirmation, e.g. what deleting takes away from other people. */
    deleteHint: string | null
    /** Defaults to `after_owned`. */
    placement: SectionPlacement
    /** Whether the heading folds the rows away. Absent or malformed means `false`. */
    collapsible: boolean
    /** The initial state of a collapsible section, until the reader chooses. Absent or malformed means `false`. */
    collapsed: boolean
    /** Whether conversation search reaches these rows (title and content). Absent or malformed means `false`. */
    searchable: boolean
}

/** `GET /api/conversations`, whole: the flat list `list()` returns plus the sections beside it. */
export interface ConversationListing {
    conversations: ConversationSummary[]
    sections: ConversationSection[]
}

/** One person a conversation is shared with, as the owner's share panel needs them. */
export interface ShareGrant {
    granteeUserId: string
    /** Display name / email where the directory knows them; `null` => show the raw id. */
    name: string | null
    email: string | null
    permission: SharePermission
    /** When they first opened the conversation; `null` until they do. */
    openedAt?: string | null
}

/** The owner of a conversation, as its share panel lists them. */
export interface ShareOwner {
    userId: string
    name: string | null
    email: string | null
}

/** A share addressed to an email that has not signed in yet — it converts to a real grant on that
 *  address's first verified sign-in. Nothing was mailed; there is no token and nothing to relay. */
export interface PendingShare {
    email: string
    permission: SharePermission
}

/** The conversation's org link: anyone in the owner's organization who opens it gets access at
 *  `permission`, with no redemption step. Revoking it withdraws that from everyone at once. */
export interface OrgShareLink {
    token: string
    permission: SharePermission
}

/** The owner's view of who and what can reach a conversation. */
export interface ConversationShares {
    /** The caller, who owns the conversation; `null` from a server that predates the field. */
    owner?: ShareOwner | null
    shares: ShareGrant[]
    pending: PendingShare[]
    /** The live org link, or `null` if none has been minted. */
    link: OrgShareLink | null
}

/** What the owner chose to go with an invite, where the server notifies (`features.shares.notifies`):
 *  whether to tell the recipient at all (default yes), and a note the message carries. */
export interface InviteOptions {
    notify?: boolean
    note?: string
}

/** The result of inviting an email: granted now if they have an account, otherwise parked until
 *  they first sign in. Never a token — nothing about this flow is handed back to the sender. */
export type InviteResult =
    | { status: 'granted'; granteeUserId: string | null; permission: SharePermission }
    | {
          status: 'pending'
          email: string
          permission: SharePermission
          /** The address looks unable to ever join this organization, so the share would wait
           *  forever. Advisory — Workspace domain aliases make this a warning, not a refusal. */
          outsideOrg: boolean
      }

export type Rating = 'up' | 'down'

/** What the user said about one assistant message. */
export interface MessageFeedback {
    rating: Rating
    /** Why (a category the server offered in `/api/config`); null when they didn't say. */
    category: string | null
    comment: string | null
}

/** The owner's 0–5 rating of the whole conversation (ADR 0287) as the replay carries it; 0 is a
 *  rating — an unrated conversation has none (`null`). */
export interface ConversationRating {
    rating: number
    ratedAt: string | null
}

/** The optional extras a rating can carry — a dislike is useful on its own, so both are optional. */
export interface FeedbackDetail {
    category?: string | null
    comment?: string | null
}

/** What `POST /api/bug-reports` answers. `shared_conversation_id` is absent from older servers. */
export interface BugReportFiled {
    id: number
    status?: string
    external_ref?: string | null
    shared_conversation_id?: string | null
}

/** What `POST /api/bug-reports/excerpt-preview` answers, ready for the replay fold: the turns an
 *  excerpt of the selection would hold (ADR 0185) and the log entries `replayEntries` flattens them to. */
export interface ReportExcerptPreview {
    turns: readonly ReplayTurn[]
    entries: LogEntry[]
}

export interface BugReport {
    /** `bug` or `feedback` (a feature idea) — the header report's fork. */
    kind: string
    description: string
    conversationId?: string | null
    /** Consent for a reviewer to read this conversation's log — NOT a copy of it. */
    includeConversation?: boolean
    /** The messages (user or assistant ids) whose turns the filer chose to share instead of the
     *  whole conversation (ADR 0180). Only meaningful with a conversation and consent. */
    messageIds?: string[]
    diagnostics?: Record<string, string | undefined>
}

/** A conversation, as the widget needs it: the foldable log plus the thumbs already given on it.
 *  `owned` is `false` when the conversation was shared with the caller — that gates the owner-only
 *  affordances (rename, delete, feedback). `permission` gates the composer: a `read` share renders
 *  the transcript alone, a `write` share lets the recipient reply into the same conversation. */
export interface ConversationReplay {
    entries: LogEntry[]
    /** The turns `entries` was flattened from, in order — for a caller that substitutes whole turns
     *  (the widget's local transcripts, ADR 0159). Absent on a replay built by hand. */
    turns?: readonly ReplayTurn[]
    feedback: Map<string, MessageFeedback>
    /** The conversation rating, when the feedback extension offers one and the caller owns the
     *  conversation; `null` = unrated (or not the caller's). Absent on a replay built by hand. */
    conversationRating?: ConversationRating | null
    owned: boolean
    permission: SharePermission
    /** The stored title; `null` before the first turn named it (and on a replay built by hand). */
    title?: string | null
    /** On a conversation shared with the caller by a personal grant: who shared it and when. */
    sharedBy?: string | null
    sharedAt?: string | null
}

interface ConversationRow {
    conversation_id?: string
    title?: string | null
    sdk?: string | null
    status?: string | null
    created_at?: string | null
    updated_at?: string | null
    owned?: boolean
    shared_by?: string | null
    permission?: string | null
    shared_at?: string | null
    unseen?: boolean
    shared_with?: number
    org_link?: boolean
    parent_conversation_id?: string | null
}

interface ConversationSectionRow {
    id?: unknown
    title?: unknown
    conversations?: unknown
    actions?: unknown
    delete_hint?: unknown
    placement?: unknown
    collapsible?: unknown
    collapsed?: unknown
    searchable?: unknown
}

interface ReplayAttachment {
    name?: string
    mimeType?: string
    url?: string
    kind?: string
}

/** One turn of a stored conversation, as a replay carries it. */
export interface ReplayTurn {
    turn_index?: number
    user?: {
        message_id?: string
        content?: string
        attachments?: ReplayAttachment[]
        author_user_id?: string
        author_name?: string
    } | null
    events?: AguiEvent[]
}

interface FeedbackRow {
    rating?: string
    category?: string | null
    comment?: string | null
}

/** `conversation_rating` on the replay, narrowed: anything but an integer rating reads as unrated. */
function toConversationRating(raw: unknown): ConversationRating | null {
    if (typeof raw !== 'object' || raw === null) return null
    const row = raw as { rating?: unknown; rated_at?: unknown }
    if (typeof row.rating !== 'number' || !Number.isInteger(row.rating)) return null
    return { rating: row.rating, ratedAt: typeof row.rated_at === 'string' ? row.rated_at : null }
}

/** A server-sent permission, narrowed to the two the UI acts on.
 *
 *  Anything unrecognised degrades to the least privilege that still explains why the row came back —
 *  never `write`, which would render a composer whose posts the server refuses. A server predating
 *  permissions sends nothing at all, so `owned` supplies the answer it would have given. */
function toPermission(raw: string | null | undefined, owned: boolean): SharePermission {
    if (raw === 'write' || raw === 'read') return raw
    return owned ? 'write' : 'read'
}

function toSummary(row: ConversationRow): ConversationSummary {
    return {
        conversationId: row.conversation_id ?? '',
        title: row.title ?? null,
        sdk: row.sdk ?? null,
        status: row.status ?? null,
        createdAt: row.created_at ?? null,
        updatedAt: row.updated_at ?? null,
        // A server that predates sharing omits these; default to owned so nothing regresses.
        owned: row.owned ?? true,
        sharedBy: row.shared_by ?? null,
        permission: toPermission(row.permission, row.owned ?? true),
        sharedAt: row.shared_at ?? null,
        unseen: row.unseen ?? false,
        // Absent on a private conversation, and on a server without the shares extension.
        sharedWith: row.shared_with ?? 0,
        orgLink: row.org_link ?? false,
        // Absent from a server that predates parents (ADR 0261): every row is top-level there.
        parentConversationId:
            typeof row.parent_conversation_id === 'string' && row.parent_conversation_id !== ''
                ? row.parent_conversation_id
                : null,
    }
}

/** A server-sent section, or `null` when it is malformed — a bad section is dropped, never fatal:
 *  the rest of the list must still render. Unknown actions are ignored; no `actions` at all means
 *  the default, delete only. */
function toSection(raw: unknown): ConversationSection | null {
    if (typeof raw !== 'object' || raw === null) return null
    const row = raw as ConversationSectionRow
    if (typeof row.id !== 'string' || typeof row.title !== 'string') return null
    const actions = Array.isArray(row.actions)
        ? SECTION_ACTIONS.filter((action) => (row.actions as unknown[]).includes(action))
        : (['delete'] as SectionAction[])
    return {
        id: row.id,
        title: row.title,
        conversations: (Array.isArray(row.conversations) ? (row.conversations as ConversationRow[]) : []).map(
            toSummary
        ),
        actions,
        deleteHint: typeof row.delete_hint === 'string' && row.delete_hint ? row.delete_hint : null,
        placement: row.placement === 'after_shared' ? 'after_shared' : 'after_owned',
        collapsible: row.collapsible === true,
        collapsed: row.collapsed === true,
        searchable: row.searchable === true,
    }
}

/** The multimodal part-kinds the composer/reducer understand; anything else is shown as a file. */
const ATTACHMENT_KINDS = ['image', 'audio', 'video', 'document'] as const

function toUserAttachment(att: ReplayAttachment): UserAttachment {
    const kind = ATTACHMENT_KINDS.find((k) => k === att.kind) ?? 'document'
    return {
        name: att.name ?? 'attachment',
        mimeType: att.mimeType ?? 'application/octet-stream',
        kind,
        ...(att.url ? { url: att.url } : {}),
    }
}

/**
 * A stored conversation's turns, flattened into the log `foldLog` takes.
 *
 * Turn grouping is how the server stores a replay; the reducer wants one flat stream, with a turn's
 * input as a `USER_MESSAGE` entry ahead of the events it produced. Exported because the launcher's
 * operator console reads the same replay shape out of its aggregate copy — flattening it a second
 * time there would be a second definition of what a stored conversation looks like.
 */
export function replayEntries(turns: readonly ReplayTurn[]): LogEntry[] {
    const entries: LogEntry[] = []
    for (const turn of turns) {
        if (turn.user?.content !== undefined) {
            const attachments = (turn.user.attachments ?? []).map(toUserAttachment)
            entries.push({
                type: 'USER_MESSAGE',
                id: turn.user.message_id ?? newId(),
                // A turn recorded before message ids existed gets an id here that the server
                // does not know; the timeline marks it so a host never names it back.
                ...(turn.user.message_id === undefined ? { stored: false } : {}),
                content: turn.user.content,
                ...(attachments.length ? { attachments } : {}),
                // Only turns written by someone other than the owner carry an author, so an
                // unattributed turn stays unattributed rather than being labelled with a guess.
                ...(turn.user.author_name ? { authorName: turn.user.author_name } : {}),
            })
        }
        entries.push(...(turn.events ?? []))
    }
    return entries
}

/** A conversation derived from another (e.g. an excerpt), as `HistoryClient.dependentsListing` lists it. */
export interface DependentConversation {
    conversation_id: string
    /** The owning extension's word for the relation. */
    kind: string
    title: string | null
}

/** What `HistoryClient.dependentsListing` returns: the dependents, and what names that set. */
export interface DependentsListing {
    dependents: DependentConversation[]
    /** Names this set; `delete(id, { withDependents: listing })` sends it back. */
    fingerprint: string
}

export interface HistoryClientConfig {
    /** API origin, e.g. `http://localhost:8100` (no trailing `/api`). */
    baseUrl: string
    headers?: Record<string, string>
}

function withQuery(path: string, params: Record<string, string>): string {
    return `${path}?${new URLSearchParams(params)}`
}

export class HistoryClient {
    private readonly request: ReturnType<typeof createApiTransport>

    constructor(config: HistoryClientConfig) {
        this.request = createApiTransport({ apiUrl: config.baseUrl, headers: config.headers })
    }

    /** The caller's conversations, latest first: their own plus any shared with them (`owned:false`).
     *  Rows a server extension moved into a named section are not here; see `listWithSections()`. */
    async list(): Promise<ConversationSummary[]> {
        return (await this.listWithSections()).conversations
    }

    /** `list()` plus the named sections the server contributed (empty against a server with none).
     *  This is the method that fetches, and `list()` reads it, never the reverse: the sidebar and the
     *  search palette call it directly, so a subclass that reshapes the listing overrides this one,
     *  not `list()` (an override of `list()` alone would be bypassed by both). */
    async listWithSections(): Promise<ConversationListing> {
        const payload = (await this.get('/api/conversations')) as {
            conversations?: ConversationRow[]
            sections?: unknown
        }
        const sections = Array.isArray(payload.sections) ? payload.sections.map(toSection) : []
        return {
            conversations: (payload.conversations ?? []).map(toSummary),
            sections: sections.filter((section): section is ConversationSection => section !== null),
        }
    }

    /** When one conversation last changed — a single row read, cheap enough to poll. */
    async activity(conversationId: string, signal?: AbortSignal): Promise<{ updatedAt: string | null }> {
        const payload = (await this.get(
            withQuery('/api/conversations/activity', { conversation_id: conversationId }),
            signal
        )) as { updated_at?: string | null }
        return { updatedAt: payload.updated_at ?? null }
    }

    /** One conversation's replay: a foldable log, plus the ratings to re-light its thumbs. */
    async load(conversationId: string, signal?: AbortSignal): Promise<ConversationReplay> {
        const path = withQuery('/api/conversations/replay', {
            conversation_id: conversationId,
        })
        const payload = (await this.get(path, signal)) as {
            turns?: ReplayTurn[]
            feedback?: Record<string, FeedbackRow>
            conversation_rating?: unknown
            owned?: boolean
            permission?: string | null
            title?: string | null
            shared_by?: string | null
            shared_at?: string | null
        }

        const turns = payload.turns ?? []
        const entries = replayEntries(turns)

        const feedback = new Map<string, MessageFeedback>()
        for (const [messageId, row] of Object.entries(payload.feedback ?? {})) {
            if (row.rating === 'up' || row.rating === 'down') {
                feedback.set(messageId, {
                    rating: row.rating,
                    category: row.category ?? null,
                    comment: row.comment ?? null,
                })
            }
        }
        const owned = payload.owned ?? true
        return {
            entries,
            turns,
            feedback,
            conversationRating: toConversationRating(payload.conversation_rating),
            owned,
            permission: toPermission(payload.permission, owned),
            title: payload.title ?? null,
            sharedBy: payload.shared_by ?? null,
            sharedAt: payload.shared_at ?? null,
        }
    }

    /**
     * Rate one assistant message. Idempotent — re-rating overwrites rather than stacking.
     *
     * A 404 surfaces immediately. This used to retry once, because the server wrote a conversation's
     * row only after the stream ended and a thumb clicked the instant a first reply landed could
     * arrive before the conversation existed. The row is now written at turn start,
     * so that window is gone and every remaining 404 means the conversation genuinely isn't the
     * caller's — waiting 700ms to fail cannot turn that into a save.
     */
    async rate(
        conversationId: string,
        messageId: string,
        rating: Rating,
        detail?: FeedbackDetail
    ): Promise<void> {
        // Omitting category/comment entirely is meaningful: it tells the server to set the rating
        // and LEAVE ANY EXISTING NOTE ALONE. Sending them (even as null) overwrites. That is what
        // makes a bare thumb press safe to fire while a note save is already in flight — the two
        // writes commute, so their arrival order stops mattering.
        const body = {
            conversation_id: conversationId,
            message_id: messageId,
            rating,
            ...(detail === undefined
                ? {}
                : {
                      category: detail.category ?? null,
                      comment: detail.comment ?? null,
                  }),
        }
        await this.expectOk(await this.send('POST', '/api/feedback', body), 'POST /api/feedback')
    }

    /**
     * Un-rate a message. Idempotent: clearing a rating that isn't there still succeeds.
     *
     * The ids go in the query string rather than the path — a conversation id is whatever the host
     * passed as `threadId` and may contain a `/`, which no path segment would match.
     */
    async clearRating(conversationId: string, messageId: string): Promise<void> {
        const path = withQuery('/api/feedback', {
            conversation_id: conversationId,
            message_id: messageId,
        })
        await this.expectOk(await this.send('DELETE', path), 'DELETE /api/feedback')
    }

    /**
     * File a bug report. `conversationId` is optional — not every bug happens inside a conversation.
     * Answers the report's id, the tracker handle a delivery produced, and the conversation a
     * delivery shared for it (`null` when none did).
     */
    async reportBug(report: BugReport): Promise<BugReportFiled> {
        const response = await this.send('POST', '/api/bug-reports', {
            kind: report.kind,
            description: report.description,
            conversation_id: report.conversationId ?? null,
            include_conversation: report.includeConversation ?? false,
            // Left out when empty so a server that predates selections, which forbids unknown
            // fields, still takes every report that selects nothing.
            ...(report.messageIds?.length ? { message_ids: report.messageIds } : {}),
            diagnostics: report.diagnostics ?? null,
        })
        if (!response.ok) {
            // The filer is told why (not signed in, throttled, a message that cannot be shared),
            // so the status travels with the error rather than being flattened into a message.
            const wait = Number(response.headers.get('Retry-After'))
            throw new HistoryApiError(
                response.status,
                (await apiErrorDetail(response)) ?? `POST /api/bug-reports failed: HTTP ${response.status}`,
                Number.isFinite(wait) && wait > 0 ? wait : undefined
            )
        }
        return (await response.json()) as BugReportFiled
    }

    /**
     * What reviewers would receive for a selection, computed by the server from the same code the
     * share uses (ADR 0185). Writes nothing. Throws `HistoryApiError` (404) when the conversation is
     * not the caller's or the server shares no excerpts; an id the log does not hold selects nothing.
     * `signal` cancels the request, for a selection that changed while it was in flight.
     */
    async previewReportExcerpt(
        conversationId: string,
        messageIds: string[],
        signal?: AbortSignal
    ): Promise<ReportExcerptPreview> {
        const payload = (await this.postJsonOrThrow(
            '/api/bug-reports/excerpt-preview',
            { conversation_id: conversationId, message_ids: messageIds },
            signal
        )) as { turns?: ReplayTurn[] }
        const turns = payload.turns ?? []
        return { turns, entries: replayEntries(turns) }
    }

    /**
     * Rename one conversation server-side. Unlike `delete`, a 404 here is a real error
     * (there's no "already gone == success" equivalence for a rename) and is thrown like
     * any other failure. Resolves with the server-stored (stripped) title.
     */
    async rename(conversationId: string, title: string): Promise<{ title: string }> {
        const path = '/api/conversations'
        const response = await this.request(path, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ conversation_id: conversationId, title }),
        })
        if (!response.ok) {
            // FastAPI's HTTPException(detail=...) is the server's actual reason (e.g. "title
            // must be at most 80 characters") — surface it instead of a bare status code. Falls
            // back to a generic message when the body isn't JSON (e.g. an empty 500 body).
            const detail = await apiErrorDetail(response)
            throw new HistoryApiError(
                response.status,
                detail ?? `PATCH ${path} failed: HTTP ${response.status}`
            )
        }
        const payload = (await response.json()) as { title?: string }
        return { title: payload.title ?? title }
    }

    /**
     * Erase one conversation server-side (both histories, annotations, registry row —
     * see the erasure entry in the domain glossary). Resolves once it is gone; a 404
     * counts as gone (a repeated delete must not surface as an error).
     *
     * `withDependents` — the listing `dependentsListing` returned, i.e. what the owner was shown —
     * is the owner's opt-in to erase, in the same server transaction, the conversations extensions
     * derived from this one. The client never names them: the server resolves them itself and
     * erases only if what it finds is exactly that listing's set.
     *
     * Any failure throws a `HistoryApiError` carrying the server's reason — a refused erase (409:
     * a dependent the owner does not own, too many, or a set that changed since it was listed)
     * erased nothing. With `withDependents`, a 404 throws too: the source is already gone, so the
     * dependents the owner chose to erase were not, and can no longer be found through it.
     */
    async delete(conversationId: string, options: { withDependents?: DependentsListing } = {}): Promise<void> {
        const path = withQuery('/api/conversations', {
            conversation_id: conversationId,
            ...(options.withDependents
                ? { dependents: 'true', fingerprint: options.withDependents.fingerprint }
                : {}),
        })
        const response = await this.request(path, {
            method: 'DELETE',
        })
        if (response.ok || (response.status === 404 && !options.withDependents)) return
        const detail = await apiErrorDetail(response)
        throw new HistoryApiError(response.status, detail ?? `DELETE ${path} failed: HTTP ${response.status}`)
    }

    /**
     * The conversations derived from this one that `delete(id, { withDependents: listing })` would
     * erase too — what to ask the owner about before deleting — and the `fingerprint` of that set,
     * so the delete erases nothing else. Owner only: a conversation the caller does not own (or
     * that is gone) throws `HistoryApiError` (404); a set the erase would refuse (a dependent of
     * another owner, more than one erase takes along), 409 — a plain `delete(id)` still works.
     */
    async dependentsListing(conversationId: string): Promise<DependentsListing> {
        const path = withQuery('/api/conversations/dependents', {
            conversation_id: conversationId,
        })
        return (await this.get(path)) as DependentsListing
    }

    // --- sharing (ADR 0017): owner management + opening a shared link ----------

    /** Who and what can reach this conversation (owner only): grantees, addresses still waiting for
     *  a first sign-in, and the org link if one is live. */
    async listShares(conversationId: string): Promise<ConversationShares> {
        const path = withQuery('/api/conversations/shares', {
            conversation_id: conversationId,
        })
        const payload = (await this.get(path)) as {
            owner?: { user_id?: string; name?: string | null; email?: string | null } | null
            shares?: {
                grantee_user_id?: string
                name?: string | null
                email?: string | null
                permission?: string | null
                opened_at?: string | null
            }[]
            pending?: { email?: string; permission?: string | null }[]
            link?: { token?: string; permission?: string | null } | null
        }
        return {
            owner: payload.owner
                ? {
                      userId: payload.owner.user_id ?? '',
                      name: payload.owner.name ?? null,
                      email: payload.owner.email ?? null,
                  }
                : null,
            shares: (payload.shares ?? []).map((s) => ({
                granteeUserId: s.grantee_user_id ?? '',
                name: s.name ?? null,
                email: s.email ?? null,
                permission: toPermission(s.permission, false),
                openedAt: s.opened_at ?? null,
            })),
            pending: (payload.pending ?? []).map((p) => ({
                email: p.email ?? '',
                permission: toPermission(p.permission, false),
            })),
            link: payload.link
                ? {
                      token: payload.link.token ?? '',
                      permission: toPermission(payload.link.permission, false),
                  }
                : null,
        }
    }

    /**
     * Invite a collaborator by email at `read` or `write`. A known same-tenant user is granted
     * immediately (`{status:'granted'}`); one who has never signed in is parked until they do
     * (`{status:'pending'}`). Either way nothing is mailed and no token comes back — there is
     * nothing for the sender to relay. A cross-tenant address throws `HistoryApiError` (400)
     * carrying the server's reason.
     */
    async invite(
        conversationId: string,
        email: string,
        permission: SharePermission = 'read',
        options: InviteOptions = {}
    ): Promise<InviteResult> {
        const path = '/api/conversations/invites'
        const payload = (await this.postJsonOrThrow(path, {
            conversation_id: conversationId,
            email,
            permission,
            ...(options.notify === undefined ? {} : { notify: options.notify }),
            ...(options.note ? { note: options.note } : {}),
        })) as {
            status?: string
            email?: string
            grantee_user_id?: string | null
            permission?: string | null
            outside_org?: boolean
        }
        const granted = toPermission(payload.permission, false)
        return payload.status === 'pending'
            ? {
                  status: 'pending',
                  email: payload.email ?? email,
                  permission: granted,
                  outsideOrg: payload.outside_org ?? false,
              }
            : { status: 'granted', granteeUserId: payload.grantee_user_id ?? null, permission: granted }
    }

    /** Move an existing grantee between read and can-reply. 404s if they hold no grant. */
    async setSharePermission(
        conversationId: string,
        granteeUserId: string,
        permission: SharePermission
    ): Promise<void> {
        const path = '/api/conversations/shares'
        await this.expectOk(
            await this.send('PATCH', path, {
                conversation_id: conversationId,
                grantee_user_id: granteeUserId,
                permission,
            }),
            `PATCH ${path}`
        )
    }

    /** Revoke a grantee's access. Idempotent — a 404/204 both mean "they no longer have access". */
    async revokeShare(conversationId: string, granteeUserId: string): Promise<void> {
        const path = withQuery('/api/conversations/shares', {
            conversation_id: conversationId,
            grantee_user_id: granteeUserId,
        })
        const response = await this.send('DELETE', path)
        if (!response.ok && response.status !== 404) {
            throw new Error(`DELETE ${path} failed: HTTP ${response.status}`)
        }
    }

    /** Withdraw an invite still waiting for its recipient's first sign-in. Idempotent. */
    async cancelPendingShare(conversationId: string, email: string): Promise<void> {
        const path = withQuery('/api/conversations/pending-shares', {
            conversation_id: conversationId,
            email,
        })
        const response = await this.send('DELETE', path)
        if (!response.ok && response.status !== 404) {
            throw new Error(`DELETE ${path} failed: HTTP ${response.status}`)
        }
    }

    /** Mint the conversation's org link, or re-permission the one it already has. The token is kept
     *  across a read↔write change, so a URL already circulating keeps working; the caller builds the
     *  URL from its own origin. */
    async createShareLink(
        conversationId: string,
        permission: SharePermission = 'read'
    ): Promise<OrgShareLink> {
        const path = '/api/conversations/share-links'
        const payload = (await this.postJsonOrThrow(path, {
            conversation_id: conversationId,
            permission,
        })) as {
            token?: string
            permission?: string | null
        }
        return { token: payload.token ?? '', permission: toPermission(payload.permission, false) }
    }

    /** Revoke the org link (idempotent). Because the link *is* the grant, this withdraws it from
     *  everyone reaching the conversation through it; per-person grants are unaffected. */
    async revokeShareLink(conversationId: string, token: string): Promise<void> {
        const path = withQuery('/api/conversations/share-links', {
            conversation_id: conversationId,
            token,
        })
        const response = await this.send('DELETE', path)
        if (!response.ok && response.status !== 404) {
            throw new Error(`DELETE ${path} failed: HTTP ${response.status}`)
        }
    }

    /**
     * Resolve a shared URL's token to the conversation it opens. Grants nothing on its own — the
     * subsequent `load()` is what admits the caller, via the same live link. A 404 (unknown, revoked,
     * or another organization's) throws `HistoryApiError`, as does the 401 that means "sign in first",
     * which the widget distinguishes so it can keep the token across the OAuth round-trip.
     */
    async resolveShareLink(token: string, signal?: AbortSignal): Promise<{ conversationId: string }> {
        const payload = (await this.get(`/api/share-links/${encodeURIComponent(token)}`, signal)) as {
            conversation_id?: string
        }
        return { conversationId: payload.conversation_id ?? '' }
    }

    /** GET that surfaces the status (and FastAPI's `detail`) as a `HistoryApiError` — callers here
     *  branch on 401 vs 404, which a bare `Error` can't express. */
    private async get(path: string, signal?: AbortSignal): Promise<unknown> {
        const response = await this.request(path, {
            ...(signal ? { signal } : {}),
        })
        if (!response.ok) {
            const detail = await apiErrorDetail(response)
            throw new HistoryApiError(
                response.status,
                detail ?? `GET ${path} failed: HTTP ${response.status}`
            )
        }
        return response.json()
    }

    private send(
        method: 'POST' | 'PATCH' | 'DELETE',
        path: string,
        body?: unknown,
        signal?: AbortSignal
    ): Promise<Response> {
        return this.request(path, {
            method,
            headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
            body: body === undefined ? undefined : JSON.stringify(body),
            ...(signal ? { signal } : {}),
        })
    }

    private async expectOk(response: Response, what: string): Promise<void> {
        if (!response.ok) {
            throw new Error(`${what} failed: HTTP ${response.status}`)
        }
    }

    /**
     * POST that surfaces FastAPI's `HTTPException(detail=…)` as a `HistoryApiError` (like `rename`),
     * so the sharing flows can show the server's actual reason — the invited email, the wrong org,
     * an expired link — rather than a bare status code. Returns the parsed JSON body.
     */
    private async postJsonOrThrow(path: string, body: unknown, signal?: AbortSignal): Promise<unknown> {
        const response = await this.send('POST', path, body, signal)
        if (!response.ok) {
            const detail = await apiErrorDetail(response)
            throw new HistoryApiError(
                response.status,
                detail ?? `POST ${path} failed: HTTP ${response.status}`
            )
        }
        return response.json()
    }
}
