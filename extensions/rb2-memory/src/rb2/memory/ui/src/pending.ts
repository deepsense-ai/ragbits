/**
 * The proposals still waiting for the user's answer, shared by every place a proposal shows: the
 * card under the reply that produced it, the strip above the composer and the panel's list. One
 * store per chat widget, so answering a proposal anywhere settles it everywhere — and a card a
 * reopened conversation restores from its kept transcript learns the proposal was answered or
 * lapsed instead of offering Save again.
 */
import { ApiResponseError, type ChatStore, type LogEntry } from '@ragbits/agui'
import { COPY } from './copy'
import type { Memory, MemoryClient, MemoryProposal } from './api'

/** How a proposal ended: saved, dismissed, or no longer waiting (answered elsewhere, lapsed, gone). */
export type ProposalOutcome = 'saved' | 'dismissed' | 'closed'

export interface SettledProposal {
    outcome: ProposalOutcome
    /** What to show for a `closed` one. */
    message: string | null
    /** The load sequence when it settled: only a load started later may list it as waiting again. */
    at: number
}

export interface PendingSnapshot {
    /** The open conversation when `waiting` was loaded. */
    conversationId: string | null
    /** The user's waiting proposals, from every conversation; `null` until a load answered. */
    waiting: readonly MemoryProposal[] | null
    /** The sequence of the load `waiting` came from; 0 before any. */
    loadedSequence: number
    /** Proposals this widget saw end. */
    outcomes: ReadonlyMap<string, SettledProposal>
}

const hasStatus = (failure: unknown, ...statuses: number[]): failure is ApiResponseError =>
    failure instanceof ApiResponseError && statuses.includes(failure.status)

export class ProposalStore {
    private snapshot: PendingSnapshot = { conversationId: null, waiting: null, loadedSequence: 0, outcomes: new Map() }
    private readonly listeners = new Set<() => void>()
    private loading: AbortController | null = null
    private started = 0

    constructor(private client: MemoryClient | null) {}

    /** The widget's client changes with its auth headers; the latest one answers. */
    setClient(client: MemoryClient | null): void {
        this.client = client
    }

    readonly subscribe = (listener: () => void): (() => void) => {
        this.listeners.add(listener)
        return () => {
            this.listeners.delete(listener)
        }
    }

    readonly getSnapshot = (): PendingSnapshot => this.snapshot

    /** How many loads have started. A card notes it when it appears: only a load started after
     *  that can tell whether its proposal still waits. */
    sequence(): number {
        return this.started
    }

    /** Load the user's waiting proposals for the open conversation, from every conversation: a
     *  proposal found again elsewhere moves there and stays answerable from every card of it.
     *  `null` forgets the last list. */
    async load(conversationId: string | null): Promise<void> {
        this.loading?.abort()
        if (conversationId === null || !this.client) {
            this.publish({ ...this.snapshot, conversationId, waiting: null })
            return
        }
        if (this.snapshot.conversationId !== conversationId) {
            this.publish({ ...this.snapshot, conversationId, waiting: null })
        }
        const sequence = ++this.started
        const controller = new AbortController()
        this.loading = controller
        try {
            const listed = await this.client.proposals(undefined, controller.signal)
            if (!controller.signal.aborted) this.loaded(conversationId, sequence, listed)
        } catch {
            // Aborted or unreachable: the cards keep offering their answer, and a final failure
            // on Save or Dismiss settles them.
        }
    }

    /** Save a proposal. Throws, with a message for the user, when it cannot be saved now. */
    async accept(proposalId: string): Promise<Memory | null> {
        const client = this.requireClient()
        try {
            const saved = await client.accept(proposalId)
            this.settle(proposalId, 'saved', null)
            return saved
        } catch (failure) {
            throw this.failed(proposalId, failure)
        }
    }

    async dismiss(proposalId: string): Promise<void> {
        const client = this.requireClient()
        try {
            await client.dismiss(proposalId)
            this.settle(proposalId, 'dismissed', null)
        } catch (failure) {
            throw this.failed(proposalId, failure)
        }
    }

    /** What an answer that failed means. Missing or gone (404, 410) is final; being saved (409)
     *  is not: the list is read again and the user may answer once that save ended. */
    private failed(proposalId: string, failure: unknown): unknown {
        if (hasStatus(failure, 404, 410)) {
            const message = failure.status === 410 && failure.message ? failure.message : COPY.proposal.closedDetail
            this.settle(proposalId, 'closed', message)
        } else if (hasStatus(failure, 409)) {
            void this.load(this.snapshot.conversationId)
            return new Error(COPY.proposal.busy)
        }
        return failure
    }

    private requireClient(): MemoryClient {
        if (!this.client) throw new Error(COPY.proposal.failed)
        return this.client
    }

    /** Publish a load's list. A proposal this widget saw end is left out when the load started
     *  before that, and waiting again when the server lists it in a load started after. */
    private loaded(conversationId: string, sequence: number, listed: readonly MemoryProposal[]): void {
        const outcomes = new Map(this.snapshot.outcomes)
        const waiting = listed.filter((proposal) => {
            const settled = outcomes.get(proposal.id)
            if (settled === undefined) return true
            if (sequence > settled.at) {
                outcomes.delete(proposal.id)
                return true
            }
            return false
        })
        this.publish({ ...this.snapshot, conversationId, waiting, loadedSequence: sequence, outcomes })
    }

    private settle(proposalId: string, outcome: ProposalOutcome, message: string | null): void {
        const outcomes = new Map(this.snapshot.outcomes)
        outcomes.set(proposalId, { outcome, message, at: this.started })
        const waiting = this.snapshot.waiting?.filter((proposal) => proposal.id !== proposalId) ?? null
        this.publish({ ...this.snapshot, waiting, outcomes })
    }

    private publish(next: PendingSnapshot): void {
        this.snapshot = next
        for (const listener of this.listeners) listener()
    }
}

const stores = new WeakMap<ChatStore, ProposalStore>()

/** The widget's one pending-proposals store, keyed by its chat store. */
export function proposalStoreFor(chat: ChatStore, client: MemoryClient | null): ProposalStore {
    let pending = stores.get(chat)
    if (!pending) {
        pending = new ProposalStore(client)
        stores.set(chat, pending)
    } else if (client) {
        pending.setClient(client)
    }
    return pending
}

/** The ids of the `memory.proposed` cards in a log. */
export function loggedProposalIds(log: readonly LogEntry[]): ReadonlySet<string> {
    const ids = new Set<string>()
    for (const entry of log) {
        if (entry.type !== 'CUSTOM' || entry.name !== 'memory.proposed') continue
        const id = (entry.value as { proposal_id?: unknown } | undefined)?.proposal_id
        if (typeof id === 'string') ids.add(id)
    }
    return ids
}
