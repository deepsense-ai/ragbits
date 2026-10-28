/**
 * Local transcripts — this browser's own turns, kept as they streamed (ADR 0159).
 *
 * An application may rewrite a turn before it is saved (HostApp redacts it), so the server's replay
 * is not always what the writer saw. With the widget's `localTranscripts` on, every turn this
 * browser streams is kept in IndexedDB under the signed-in user, keyed by the turn's run id — the
 * `runId` the client minted for the run, which the agent echoes on `RUN_STARTED` and the server
 * stores with the turn's events. Opening a conversation then folds the server's replay with each
 * turn this browser kept substituted in place: the server still decides which turns exist and in
 * which order; the local copy only replaces the content of a turn it has.
 *
 * Titles too: the title a run streamed (`ragbits.conversation_summary`), or the name the writer
 * typed in a rename here, is kept beside the conversation's bookkeeping, and the conversation list
 * this widget shows ({@link KeptTitlesHistoryClient}) reads it in place of the server's stored one.
 *
 * Nothing here is ever sent anywhere. Every storage failure degrades to the server replay alone.
 */
import {
    HistoryClient,
    replayEntries,
    type ConversationReplay,
    type ConversationListing,
    type ConversationSummary,
    type HistoryClientConfig,
    type LogEntry,
} from '@ragbits/agui'

/** One kept turn: the log entries it streamed, and their approximate size. */
export interface StoredTurn {
    entries: LogEntry[]
    bytes: number
}

/** One kept conversation's bookkeeping — what pruning reads without loading any transcript. */
export interface TranscriptMeta {
    user: string
    conversationId: string
    /** When a turn was last written to it — the TTL runs from here. */
    savedAt: number
    /** When it was last written or opened — the LRU order. */
    usedAt: number
    bytes: number
    /** The title this browser saw stream in, or the name its writer typed here; absent when none. */
    title?: string
}

/** A conversation's kept turns by run id. */
export interface StoredConversation {
    savedAt: number
    turns: Record<string, StoredTurn>
}

/** Where kept transcripts live. IndexedDB in a browser ({@link indexedDbTranscripts}); any
 *  implementation may reject — the policy above it treats every rejection as "nothing kept". */
export interface TranscriptStorage {
    /** The conversation's kept turns, marking it used at `now` — best effort, not awaited, and never
     *  holding the read up; `undefined` when none are kept. */
    read(user: string, conversationId: string, now: number): Promise<StoredConversation | undefined>
    /** Add (or replace) one turn, atomically with the conversation's bookkeeping. */
    putTurn(user: string, conversationId: string, runId: string, turn: StoredTurn, now: number): Promise<void>
    /** Set the conversation's kept title, starting its bookkeeping if no turn of it is kept yet. */
    putTitle(user: string, conversationId: string, title: string, now: number): Promise<void>
    list(): Promise<TranscriptMeta[]>
    remove(keys: ReadonlyArray<readonly [user: string, conversationId: string]>): Promise<void>
    /** Let go of the storage for good: every later call rejects rather than reopening it. */
    close(): void
}

export interface TranscriptLimits {
    /** A conversation not written to for this long is dropped. */
    ttlMs: number
    /** At most this many conversations are kept, least recently used dropped first. */
    maxConversations: number
    /** At most about this many characters of transcript are kept, LRU as above. */
    maxBytes: number
    /** How long an open waits for the local read before folding the server replay alone. */
    readTimeoutMs: number
}

const DAY_MS = 24 * 60 * 60 * 1000

export const DEFAULT_TRANSCRIPT_LIMITS: TranscriptLimits = {
    ttlMs: 30 * DAY_MS,
    maxConversations: 200,
    maxBytes: 50 * 1024 * 1024,
    readTimeoutMs: 1000,
}

/** Who kept transcripts belong to when the server signs nobody in (`authentication.enabled` off). */
export const ANONYMOUS_TRANSCRIPT_USER = '\u0000anonymous'

const NO_TURNS: ReadonlyMap<string, readonly LogEntry[]> = new Map()
const NO_TITLES: ReadonlyMap<string, string> = new Map()

const noop = () => {}

/**
 * The turn a run produced, from the live log: the entry that started it (`USER_MESSAGE` or
 * `CONFIRMATION_RESPONSE`, at `from`) through the end. `null` when the run never started — a
 * refused send has no `RUN_STARTED`, nothing was stored for it, and there is no id to keep it by.
 */
export function liveTurn(log: readonly LogEntry[], from: number): { runId: string; entries: LogEntry[] } | null {
    const head = log[from]
    if (head === undefined || (head.type !== 'USER_MESSAGE' && head.type !== 'CONFIRMATION_RESPONSE')) return null
    const entries = log.slice(from)
    const runId = runIdOf(entries)
    return runId === null ? null : { runId, entries }
}

/** Ragbits's cap on a conversation title (`rb2.core._conversations.MAX_TITLE_LENGTH`). */
const MAX_TITLE_LENGTH = 80

/** The server's own title for a conversation whose agent streams none: its first message, cut to
 *  `MAX_TITLE_LENGTH` characters (`rb2.core.runtime`, counted as Python counts them). `null` for
 *  an empty message, which the server leaves untitled too. */
export function firstMessageTitle(content: string): string | null {
    return content === '' ? null : Array.from(content).slice(0, MAX_TITLE_LENGTH).join('')
}

/** The run id a turn's events carry on their `RUN_STARTED`. */
export function runIdOf(events: readonly LogEntry[]): string | null {
    for (const event of events) {
        if (event.type === 'RUN_STARTED' && typeof event.runId === 'string' && event.runId !== '') return event.runId
    }
    return null
}

/**
 * The replay's log with every turn this browser kept substituted in place.
 *
 * Turn order and membership are the server's: a kept turn the replay does not have is ignored, and
 * a replay turn with no kept copy (another device, a scheduled run, someone it was shared with) is
 * the server's. A kept turn's user message keeps the server's id, attachments (stored references
 * rather than the bytes the composer uploaded) and author, with the text as it was typed.
 */
export function mergeReplay(
    replay: Pick<ConversationReplay, 'entries' | 'turns'>,
    local: ReadonlyMap<string, readonly LogEntry[]>
): LogEntry[] {
    if (replay.turns === undefined || local.size === 0) return replay.entries
    const entries: LogEntry[] = []
    for (const turn of replay.turns) {
        const server = replayEntries([turn])
        const runId = runIdOf(turn.events ?? [])
        const kept = runId === null ? undefined : local.get(runId)
        const serverUser = server[0]?.type === 'USER_MESSAGE' ? server[0] : null
        const [head, ...rest] = kept ?? []
        if (kept === undefined || head === undefined) {
            entries.push(...server)
        } else if (serverUser !== null && head.type === 'USER_MESSAGE') {
            entries.push({ ...serverUser, content: head.content }, ...rest)
        } else if (serverUser === null) {
            entries.push(...kept)
        } else {
            // The kept copy does not start where the server's does — not the same turn after all.
            entries.push(...server)
        }
    }
    return entries
}

/** A user message as kept: the uploaded bytes are dropped — the server's stored reference is what
 *  a replay shows, and base64 would dominate the budget. */
function forStorage(entries: readonly LogEntry[]): LogEntry[] {
    return entries.map((entry) =>
        entry.type === 'USER_MESSAGE' && entry.attachments?.length
            ? { ...entry, attachments: entry.attachments.map(({ data: _data, ...attachment }) => attachment) }
            : entry
    )
}

function withTimeout<T>(promise: Promise<T>, ms: number, fallback: T): Promise<T> {
    return new Promise((resolve) => {
        const timer = setTimeout(() => resolve(fallback), ms)
        promise.then(
            (value) => { clearTimeout(timer); resolve(value) },
            () => { clearTimeout(timer); resolve(fallback) }
        )
    })
}

/**
 * One user's kept transcripts. Never rejects and never throws: storage that is missing, full,
 * blocked or broken reads as "nothing kept", which leaves the widget on the server replay.
 */
export class LocalTranscripts {
    private readonly limits: TranscriptLimits
    /** Turns saved this session whose write has not settled, so an open right after a turn finds
     *  it even before IndexedDB has. Dropped once the write lands or fails. */
    private readonly pending = new Map<string, Map<string, StoredTurn>>()
    /** Titles kept this session whose write has not settled, by conversation — the sidebar lists
     *  again the moment a run ends, usually before IndexedDB has the title that run streamed. */
    private readonly pendingTitles = new Map<string, string>()
    /** Conversations forgotten this session. A run still closing on one — stopped by the very
     *  delete that forgot it — must not write it back. */
    private readonly forgotten = new Set<string>()

    constructor(
        private readonly storage: TranscriptStorage,
        readonly user: string,
        limits: Partial<TranscriptLimits> = {},
        private readonly now: () => number = Date.now
    ) {
        this.limits = { ...DEFAULT_TRANSCRIPT_LIMITS, ...limits }
    }

    /** The conversation's kept turns by run id; empty when none, expired, or unreadable in time. */
    async turns(conversationId: string): Promise<ReadonlyMap<string, readonly LogEntry[]>> {
        const read = Promise.resolve().then(() => this.storage.read(this.user, conversationId, this.now()))
        const stored = await withTimeout<StoredConversation | undefined>(read, this.limits.readTimeoutMs, undefined)
        const fresh = stored !== undefined && this.now() - stored.savedAt <= this.limits.ttlMs
        const pending = this.pending.get(conversationId)
        if (!fresh && pending === undefined) return NO_TURNS
        const turns = new Map<string, readonly LogEntry[]>()
        if (fresh) for (const [runId, turn] of Object.entries(stored.turns)) turns.set(runId, turn.entries)
        if (pending !== undefined) for (const [runId, turn] of pending) turns.set(runId, turn.entries)
        return turns
    }

    /** Keep one turn. Fire-and-forget: the write, and the pruning after it, never surface. */
    save(conversationId: string, runId: string, entries: readonly LogEntry[]): void {
        if (this.forgotten.has(conversationId)) return
        const kept = forStorage(entries)
        let bytes: number
        try {
            bytes = JSON.stringify(kept).length
        } catch {
            return
        }
        if (bytes > this.limits.maxBytes) return
        const turn: StoredTurn = { entries: kept, bytes }
        const pending = this.pending.get(conversationId) ?? new Map<string, StoredTurn>()
        pending.set(runId, turn)
        this.pending.set(conversationId, pending)
        const settle = () => {
            const current = this.pending.get(conversationId)
            if (current?.get(runId) !== turn) return
            current.delete(runId)
            if (current.size === 0) this.pending.delete(conversationId)
        }
        Promise.resolve()
            .then(() => this.storage.putTurn(this.user, conversationId, runId, turn, this.now()))
            .then(() => {
                settle()
                return LocalTranscripts.retainOnly(this.storage, this.user, this.limits, this.now())
            })
            .catch(settle)
    }

    /** Every title this user keeps, by conversation id; empty when none, or unreadable in time. */
    async titles(): Promise<ReadonlyMap<string, string>> {
        const read = Promise.resolve().then(() => this.storage.list())
        const metas = await withTimeout<TranscriptMeta[]>(read, this.limits.readTimeoutMs, [])
        if (metas.length === 0 && this.pendingTitles.size === 0) return NO_TITLES
        const now = this.now()
        const titles = new Map<string, string>()
        for (const meta of metas) {
            if (
                meta.user === this.user &&
                typeof meta.title === 'string' &&
                now - meta.savedAt <= this.limits.ttlMs &&
                !this.forgotten.has(meta.conversationId)
            ) titles.set(meta.conversationId, meta.title)
        }
        for (const [conversationId, title] of this.pendingTitles) titles.set(conversationId, title)
        return titles
    }

    /** Keep the conversation's title — independent of its turns, which may be kept before it, after
     *  it, or not at all. Fire-and-forget, like {@link save}. */
    saveTitle(conversationId: string, title: string): void {
        if (this.forgotten.has(conversationId) || title === '') return
        this.pendingTitles.set(conversationId, title)
        const settle = () => {
            if (this.pendingTitles.get(conversationId) === title) this.pendingTitles.delete(conversationId)
        }
        Promise.resolve()
            .then(() => this.storage.putTitle(this.user, conversationId, title, this.now()))
            .then(() => {
                settle()
                return LocalTranscripts.retainOnly(this.storage, this.user, this.limits, this.now())
            })
            .catch(settle)
    }

    /** The conversation was deleted: forget everything kept for it, and keep nothing more of it. */
    forget(conversationId: string): void {
        this.forgotten.add(conversationId)
        this.pending.delete(conversationId)
        this.pendingTitles.delete(conversationId)
        Promise.resolve()
            .then(() => this.storage.remove([[this.user, conversationId]]))
            .catch(noop)
    }

    /**
     * Keep only `user`'s conversations — none when `user` is null (signed out) — and of those only
     * the fresh ones that fit: older than the TTL dropped, then least recently used dropped until
     * both the count and the size caps hold. Never rejects.
     */
    static async retainOnly(
        storage: TranscriptStorage,
        user: string | null,
        limits: Partial<TranscriptLimits> = {},
        now: number = Date.now()
    ): Promise<void> {
        const { ttlMs, maxConversations, maxBytes } = { ...DEFAULT_TRANSCRIPT_LIMITS, ...limits }
        try {
            const metas = await storage.list()
            const doomed: TranscriptMeta[] = []
            const kept: TranscriptMeta[] = []
            for (const meta of metas) {
                if (meta.user !== user || now - meta.savedAt > ttlMs) doomed.push(meta)
                else kept.push(meta)
            }
            kept.sort((a, b) => b.usedAt - a.usedAt)
            let count = 0
            let total = 0
            for (const meta of kept) {
                if (count < maxConversations && total + meta.bytes <= maxBytes) {
                    count += 1
                    total += meta.bytes
                } else {
                    doomed.push(meta)
                }
            }
            if (doomed.length > 0) await storage.remove(doomed.map((meta) => [meta.user, meta.conversationId] as const))
        } catch {
            /* unavailable storage keeps nothing worth pruning */
        }
    }
}

// ---------------------------------------------------------------------------
// IndexedDB
// ---------------------------------------------------------------------------

const DB_PREFIX = 'ragbits-transcripts'
const DB_VERSION = 1
const META = 'meta'
const DATA = 'data'

type Key = [string, string]

function failed(request: { error: DOMException | null }): Error {
    return request.error ?? new Error('IndexedDB request failed')
}

/** The database for one server: its base URL taken as the prefix API paths are appended to, on
 *  this origin, and stripped to origin and path — so `/api`, `/api/` and `https://host/api` from
 *  `https://host` are one server, and `''` is the same database on every route of the page. */
export function transcriptsDbName(baseUrl: string): string {
    let server = baseUrl
    try {
        // A prefix the API paths are appended to (`apiRequestUrl`), not a URL relative to the page:
        // `''` is this origin whatever route the page is on, so a reload on a deep link finds the
        // same database the turn was kept in.
        const prefix = baseUrl.replace(/\/+$/, '')
        const url = new URL(`${prefix}/`, typeof location === 'undefined' ? undefined : location.origin)
        server = url.origin + url.pathname.replace(/\/+$/, '')
    } catch {
        /* unresolvable here: the URL as given still names the server */
    }
    return `${DB_PREFIX}:${server}`
}

/**
 * Kept transcripts in this origin's IndexedDB, one database per server (`baseUrl`) — two widgets
 * on one page talking to different servers neither read nor prune each other's users. A `meta`
 * store pruning reads on its own, and a `data` store holding each conversation's turns, both keyed
 * `[user, conversationId]` and always written in one transaction. `null` where the browser has no
 * IndexedDB; an open that fails (private mode, blocked, disabled) makes every call reject, which
 * the policy reads as "nothing kept".
 */
export function indexedDbTranscripts(
    baseUrl: string,
    factory: IDBFactory | undefined = typeof indexedDB === 'undefined' ? undefined : indexedDB
): TranscriptStorage | null {
    if (factory === undefined) return null
    const name = transcriptsDbName(baseUrl)
    let opened: Promise<IDBDatabase> | null = null
    let closed = false
    const open = (): Promise<IDBDatabase> => {
        if (closed) return Promise.reject(new Error('IndexedDB transcripts closed'))
        opened ??= new Promise<IDBDatabase>((resolve, reject) => {
            const request = factory.open(name, DB_VERSION)
            request.onupgradeneeded = () => {
                const db = request.result
                if (!db.objectStoreNames.contains(META)) db.createObjectStore(META, { keyPath: ['user', 'conversationId'] })
                if (!db.objectStoreNames.contains(DATA)) db.createObjectStore(DATA)
            }
            request.onsuccess = () => {
                const db = request.result
                // Another tab upgrading the schema must not wait on this one; the next call reopens.
                db.onversionchange = () => {
                    db.close()
                    opened = null
                }
                resolve(db)
            }
            request.onerror = () => reject(failed(request))
            request.onblocked = () => reject(new Error('IndexedDB open blocked'))
        })
        return opened
    }
    const run = async <T>(
        mode: IDBTransactionMode,
        body: (tx: IDBTransaction, set: (value: T) => void) => void
    ): Promise<T> => {
        const db = await open()
        return new Promise<T>((resolve, reject) => {
            // Throws once the database is closed — by `close`, or by another tab's upgrade.
            const tx = db.transaction([META, DATA], mode)
            let value: T
            tx.oncomplete = () => resolve(value)
            tx.onerror = () => reject(failed(tx))
            tx.onabort = () => reject(failed(tx))
            body(tx, (next) => { value = next })
        })
    }
    return {
        read: async (user, conversationId, now) => {
            const key: Key = [user, conversationId]
            const stored = await run<StoredConversation | undefined>('readonly', (tx, set) => {
                const data = tx.objectStore(DATA).get(key)
                data.onsuccess = () => set(data.result as StoredConversation | undefined)
            })
            // Marked used in a write of its own, so an open never queues behind another tab's
            // writes; a mark that fails costs only LRU order.
            if (stored !== undefined) {
                void run<void>('readwrite', (tx) => {
                    const meta = tx.objectStore(META).get(key)
                    meta.onsuccess = () => {
                        const row = meta.result as TranscriptMeta | undefined
                        if (row !== undefined) tx.objectStore(META).put({ ...row, usedAt: now })
                    }
                }).catch(noop)
            }
            return stored
        },
        putTurn: (user, conversationId, runId, turn, now) =>
            run<void>('readwrite', (tx) => {
                const key: Key = [user, conversationId]
                const data = tx.objectStore(DATA).get(key)
                const meta = tx.objectStore(META).get(key)
                // Requests answer in order: the data row is in by the time the meta row is.
                meta.onsuccess = () => {
                    const stored = data.result as StoredConversation | undefined
                    const { title } = (meta.result as TranscriptMeta | undefined) ?? {}
                    const turns = { ...(stored?.turns ?? {}), [runId]: turn }
                    const bytes = Object.values(turns).reduce((sum, kept) => sum + kept.bytes, 0)
                    tx.objectStore(DATA).put({ savedAt: now, turns } satisfies StoredConversation, key)
                    tx.objectStore(META).put({
                        user, conversationId, savedAt: now, usedAt: now, bytes,
                        ...(title === undefined ? {} : { title }),
                    } satisfies TranscriptMeta)
                }
            }),
        putTitle: (user, conversationId, title, now) =>
            run<void>('readwrite', (tx) => {
                const meta = tx.objectStore(META).get([user, conversationId] satisfies Key)
                meta.onsuccess = () => {
                    const row = meta.result as TranscriptMeta | undefined
                    tx.objectStore(META).put({
                        user, conversationId, usedAt: now, bytes: 0, ...row, savedAt: now, title,
                    } satisfies TranscriptMeta)
                }
            }),
        list: () =>
            run<TranscriptMeta[]>('readonly', (tx, set) => {
                const all = tx.objectStore(META).getAll()
                all.onsuccess = () => set(all.result as TranscriptMeta[])
            }),
        remove: (keys) =>
            run<void>('readwrite', (tx) => {
                for (const [user, conversationId] of keys) {
                    const key: Key = [user, conversationId]
                    tx.objectStore(META).delete(key)
                    tx.objectStore(DATA).delete(key)
                }
            }),
        close: () => {
            closed = true
            opened?.then((db) => db.close(), noop)
        },
    }
}

// ---------------------------------------------------------------------------
// The conversation list
// ---------------------------------------------------------------------------

/** Where {@link KeptTitlesHistoryClient} reads kept titles and keeps renames — the controller. */
export interface KeptTitleSource {
    /** This browser's titles for the user it keeps them for; empty when none. Never rejects. */
    keptTitles(): Promise<ReadonlyMap<string, string>>
    /** Keep `title` for the conversation; false when nothing is kept (no user named yet). */
    keepTitle(conversationId: string, title: string): boolean
}

/**
 * The history client the widget hands its sidebar, history panel and plugins when local
 * transcripts are on: `list()` shows each conversation this browser kept a title for under that
 * title — the server's list still decides which conversations exist — and a rename here keeps the
 * name as typed. The kept titles are read beside the server's list, bounded by the read timeout,
 * and any failure leaves the server's titles. A rename made on another device shows here only
 * while this browser keeps no title of its own for that conversation.
 */
export class KeptTitlesHistoryClient extends HistoryClient {
    constructor(
        config: HistoryClientConfig,
        private readonly source: () => KeptTitleSource | null
    ) {
        super(config)
    }

    override async listWithSections(): Promise<ConversationListing> {
        const [listing, titles] = await Promise.all([
            super.listWithSections(),
            this.source()?.keptTitles() ?? Promise.resolve(NO_TITLES),
        ])
        if (titles.size === 0) return listing
        const retitled = (rows: ConversationSummary[]) =>
            rows.map((row) => {
                const title = titles.get(row.conversationId)
                return title === undefined ? row : { ...row, title }
            })
        return {
            conversations: retitled(listing.conversations),
            sections: listing.sections.map((section) => ({
                ...section,
                conversations: retitled(section.conversations),
            })),
        }
    }

    override async rename(conversationId: string, title: string): Promise<{ title: string }> {
        const renamed = await super.rename(conversationId, title)
        // The server's copy may be rewritten (redacted) on save; this browser shows what was typed,
        // trimmed as the server trims it (`rename_conversation`).
        const typed = title.trim()
        return this.source()?.keepTitle(conversationId, typed) ? { title: typed } : renamed
    }
}
