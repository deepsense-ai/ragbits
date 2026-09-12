/**
 * Priority is how the panel shows an entry's stored `confidence`. The server keeps a 0-1 float
 * because that is what an extractor reports; asking a person for "0.8 confidence" is meaningless,
 * so the panel offers a 1-5 scale and converts at the boundary. Round-tripping is lossy by design.
 */
export const MAX_PRIORITY = 5

export function toPriority(confidence: number): number {
    return Math.min(MAX_PRIORITY, Math.max(1, Math.round(confidence * MAX_PRIORITY)))
}

export function toConfidence(priority: number): number {
    return priority / MAX_PRIORITY
}

/** Order entries for the panel: highest priority first, newest breaking ties. */
export function byPriority(a: { confidence: number; created_at: string }, b: typeof a): number {
    return b.confidence - a.confidence || b.created_at.localeCompare(a.created_at)
}
