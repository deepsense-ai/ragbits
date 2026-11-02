/**
 * The matcher the palette shares with the server: lower-cased text with inline markdown markers
 * and dashes removed, plus the map back to the original so a highlight lands on the original
 * characters. A query is a set of words, every one of which must occur. Mirrors
 * `ragbits_search.search.normalize` and `query_terms`.
 */
const IGNORED_CHARS = new Set(['*', '_', '`', '~', '-', '\u2010', '\u2013', '\u2014'])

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
        if (IGNORED_CHARS.has(char)) continue
        const lowered = char.toLowerCase()
        normalized += lowered
        for (let j = 0; j < lowered.length; j++) indexMap.push(i)
    }
    return { normalized, indexMap }
}

/** The query's normalized words. */
export function queryTerms(query: string): string[] {
    return normalizeForSearch(query).normalized.split(/\s+/).filter(Boolean)
}

/** True if every word of `query` occurs in `text`, in any order, ignoring markdown, dashes and case. */
export function matchesQuery(text: string, query: string): boolean {
    const terms = queryTerms(query)
    if (terms.length === 0) return false
    const haystack = normalizeForSearch(text).normalized
    return terms.every((term) => haystack.includes(term))
}
