/**
 * How the sidebar nests one list's rows: a child conversation under its parent (ADR 0261).
 *
 * Nesting is a property of one list. A row is placed under its parent only when the parent is a row
 * of the same list; a parent erased since, in another section, or not listed at all leaves the child
 * top-level, which is also how a server that predates parents reads (every `parentConversationId` is
 * `null` there).
 */
import type { ConversationSummary } from '@ragbits/agui'

/** One row and the rows nested under it, in the list's own order. */
export interface ConversationThread {
    row: ConversationSummary
    children: ConversationThread[]
}

/** Past this depth a row is indented no further: a long chain of deep dives must not push titles
 *  out of a narrow rail. */
export const MAX_THREAD_INDENT = 4

/**
 * The list's rows as threads: each row whose parent is in the list sits among that parent's
 * children; every other row is a root. Roots keep the list's order (the server's, most recently
 * active first), and so do the children under each parent — newest first. A chain that loops, which
 * the server never produces, is cut: the rows on it list top-level.
 */
export function threadRows(rows: readonly ConversationSummary[]): ConversationThread[] {
    const byId = new Map<string, ConversationSummary>()
    for (const row of rows) if (!byId.has(row.conversationId)) byId.set(row.conversationId, row)
    const listedParent = (row: ConversationSummary): string | null => {
        const parent = row.parentConversationId
        return parent !== null && parent !== row.conversationId && byId.has(parent) ? parent : null
    }
    const parentOf = new Map<string, string | null>()
    for (const row of byId.values()) {
        let parent = listedParent(row)
        const seen = new Set([row.conversationId])
        for (let cursor = parent; cursor !== null; cursor = listedParent(byId.get(cursor)!)) {
            if (seen.has(cursor)) {
                parent = null
                break
            }
            seen.add(cursor)
        }
        parentOf.set(row.conversationId, parent)
    }
    const nodes = new Map<string, ConversationThread>()
    for (const row of byId.values()) nodes.set(row.conversationId, { row, children: [] })
    const roots: ConversationThread[] = []
    for (const [id, node] of nodes) {
        const parent = parentOf.get(id) ?? null
        if (parent === null) roots.push(node)
        else nodes.get(parent)!.children.push(node)
    }
    return roots
}

/** Whether `id` is nested anywhere under `thread`. */
export function threadHolds(thread: ConversationThread, id: string): boolean {
    return thread.children.some((child) => child.row.conversationId === id || threadHolds(child, id))
}

/** How many rows are nested under `thread`, at every depth. */
export function nestedCount(thread: ConversationThread): number {
    return thread.children.reduce((count, child) => count + 1 + nestedCount(child), 0)
}

/** The ids of the rows that have rows nested under them — the ones with a fold to remember. */
export function parentIds(rows: readonly ConversationSummary[]): string[] {
    const ids = new Set<string>()
    const walk = (thread: ConversationThread) => {
        if (thread.children.length === 0) return
        ids.add(thread.row.conversationId)
        thread.children.forEach(walk)
    }
    threadRows(rows).forEach(walk)
    return [...ids]
}
