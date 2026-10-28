/**
 * The type a composer sends for a file, when the browser's own is missing or wrong.
 *
 * `File.type` comes from the operating system's extension table, not from the bytes: many systems
 * have no entry for `.md`, `.toml` or `.rs` (an empty type), and some read `.ts` as an MPEG
 * transport stream (`video/mp2t`) or `.csv` as a spreadsheet. The server judges the declared type
 * against its allowlist, so a file it accepts must be declared in a spelling it lists. A browser
 * type the server allows is kept; otherwise the extension's spellings are tried in order and the
 * first the server allows is sent.
 */

/** Extension → the MIME spellings servers use for it, most common first. */
const EXTENSION_TYPES: Readonly<Record<string, readonly string[]>> = {
    md: ['text/markdown', 'text/x-markdown'],
    markdown: ['text/markdown', 'text/x-markdown'],
    txt: ['text/plain'],
    csv: ['text/csv'],
    tsv: ['text/tab-separated-values'],
    json: ['application/json'],
    ndjson: ['application/x-ndjson'],
    jsonl: ['application/x-ndjson'],
    html: ['text/html'],
    htm: ['text/html'],
    xml: ['application/xml', 'text/xml'],
    yaml: ['application/x-yaml', 'text/yaml'],
    yml: ['application/x-yaml', 'text/yaml'],
    toml: ['application/toml'],
    py: ['text/x-python'],
    c: ['text/x-c'],
    h: ['text/x-c'],
    cpp: ['text/x-c++'],
    cc: ['text/x-c++'],
    hpp: ['text/x-c++'],
    java: ['text/x-java'],
    go: ['text/x-go'],
    rs: ['text/x-rust'],
    js: ['text/javascript', 'application/javascript'],
    mjs: ['text/javascript', 'application/javascript'],
    ts: ['text/x-typescript', 'application/typescript'],
    tsx: ['text/x-typescript', 'application/typescript'],
    pdf: ['application/pdf'],
    png: ['image/png'],
    jpg: ['image/jpeg'],
    jpeg: ['image/jpeg'],
    webp: ['image/webp'],
    docx: ['application/vnd.openxmlformats-officedocument.wordprocessingml.document'],
    xlsx: ['application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'],
    pptx: ['application/vnd.openxmlformats-officedocument.presentationml.presentation'],
}

const extensionOf = (name: string): string => {
    const dot = name.lastIndexOf('.')
    return dot > 0 ? name.slice(dot + 1).toLowerCase() : ''
}

/**
 * The MIME type to declare for `file`, or `null` when the server's allowlist admits none of its
 * spellings. An empty allowlist admits everything: the browser's type is kept, and only an empty one
 * is filled from the extension.
 */
export function declaredType(file: Pick<File, 'name' | 'type'>, allowed: readonly string[]): string | null {
    const candidates = EXTENSION_TYPES[extensionOf(file.name)] ?? []
    if (!allowed.length) return file.type || candidates[0] || 'application/octet-stream'
    if (allowed.includes(file.type)) return file.type
    return candidates.find((type) => allowed.includes(type)) ?? null
}

/**
 * The file picker's `accept` list: the allowed types, plus the extensions that resolve to one of
 * them, so the picker does not grey out a file the browser has no type for.
 */
export function acceptList(allowed: readonly string[]): string {
    const extensions = Object.entries(EXTENSION_TYPES)
        .filter(([, types]) => types.some((type) => allowed.includes(type)))
        .map(([extension]) => `.${extension}`)
    return [...allowed, ...extensions].join(',')
}
