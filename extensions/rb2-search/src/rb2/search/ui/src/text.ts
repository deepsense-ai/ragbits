/**
 * The matcher the palette shares with the server: lower-cased text with inline markdown markers
 * removed, plus the map back to the original so a highlight lands on the original characters.
 * Mirrors `ragbits_search.search.normalize`.
 */
const FORMATTING_CHARS = new Set(['*', '_', '`', '~'])

export interface NormalizedText {
    normalized: string
    /** `indexMap[i]` is the position of the i-th normalized character in the original. */
    indexMap: number[]
}

export function normalizeForSearch(text: string): NormalizedText {
    let normalized = ''
    const indexMap: number[] = []
    for (let i = 0; i < text.length; i++) {
        const char = text[i]
        if (FORMATTING_CHARS.has(char)) continue
        const lowered = char.toLowerCase()
        normalized += lowered
        for (let j = 0; j < lowered.length; j++) indexMap.push(i)
    }
    return { normalized, indexMap }
}

/** True if `query` occurs in `text` ignoring markdown formatting and case. */
export function matchesQuery(text: string, query: string): boolean {
    const needle = normalizeForSearch(query).normalized
    if (!needle) return false
    return normalizeForSearch(text).normalized.includes(needle)
}
