/**
 * The form's view of a `SKILL.md`: the fields it owns read out of the frontmatter and written
 * back in place, every other line of the head kept byte for byte.
 *
 * Not a YAML parser. The head is a list of lines; an owned key is one `key: scalar` line, and
 * that is all the form ever rewrites — a value that is not a scalar on one line (a block, a list,
 * a mapping) makes the file one the form cannot edit, and the caller falls back to the text. The
 * format's two rules apply as documented: frontmatter only when `---` is the first line, and
 * an unquoted line read with its trailing ` # comment` dropped.
 *
 * Two owned keys live inside `metadata`: `works_in` and `tags` (one comma-separated string). They
 * are one indented `key: scalar` line each in a `metadata:` block; the block's other keys are kept
 * as they are. A one-line `metadata: {…}` of plain entries is read too, and becomes a block when
 * one of the two changes.
 */

/** Who may invoke a skill — the format's two booleans, as the panel names them. */
export type InvocationMode = 'both' | 'user' | 'agent' | 'neither'

/** Where a skill works (`metadata.works_in`): here and in other tools, only here, or only outside. */
export type WorksIn = 'everywhere' | 'app_only' | 'outside_app'
export const WORKS_IN: readonly WorksIn[] = ['everywhere', 'app_only', 'outside_app']

/** How many tags `metadata.tags` may hold. */
export const MAX_TAGS = 3

export interface SkillFields {
    description: string
    argumentHint: string
    mode: InvocationMode
    /** `null` when the skill does not say. */
    worksIn: WorksIn | null
    tags: string[]
    body: string
}

/** The text as read: the head lines (fences excluded) with the values the form found in them. */
export interface SkillDocument {
    readonly head: readonly string[]
    /** The blank line between the closing fence and the body, kept out of `fields.body` and written back. */
    readonly lead: string
    readonly fields: Readonly<SkillFields>
}

const OWNED = ['description', 'argument-hint', 'user-invocable', 'disable-model-invocation'] as const
type OwnedKey = (typeof OWNED)[number]

const KEY_LINE = /^([A-Za-z0-9_-]+):(?:\s+(.*))?$/
const FENCE = '---'

/** A plain YAML scalar as the reader takes it: `"…"` and `'…'` unquoted, otherwise trimmed minus a comment. */
function readScalar(raw: string): string {
    const value = raw.trim()
    if (value.startsWith('"') && value.endsWith('"') && value.length >= 2) {
        try {
            return String(JSON.parse(value))
        } catch {
            return value
        }
    }
    if (value.startsWith("'") && value.endsWith("'") && value.length >= 2) return value.slice(1, -1).replace(/''/g, "'")
    return value.replace(/\s+#.*$/, '')
}

/** A value the reader could not have taken from one line: a block indicator, a flow collection, or nothing at all. */
function isScalarLine(raw: string | undefined, next: string | undefined): boolean {
    const value = (raw ?? '').trim()
    if (value === '') return !(next !== undefined && /^\s/.test(next))
    return !/^[|>[{&*!]/.test(value)
}

/** The scalar as it is written back: plain when YAML reads it back unchanged, JSON-quoted otherwise. */
function writeScalar(value: string): string {
    const plain =
        value !== '' &&
        value === value.trim() &&
        !/^[-?:,[\]{}#&*!|>'"%@`]/.test(value) &&
        !/(:\s|:$|\s#)/.test(value) &&
        !/^(true|false|null|~|yes|no|on|off)$/i.test(value) &&
        !/^[-+.\d][\d.eE_+-]*$/.test(value)
    return plain ? value : JSON.stringify(value)
}

/** The position in `OWNED` of the key this head line sets, `-1` for any other line. */
function ownedRank(line: string): number {
    const key = KEY_LINE.exec(line)?.[1]
    return key === undefined ? -1 : (OWNED as readonly string[]).indexOf(key)
}

function readBool(raw: string): boolean | null {
    const value = readScalar(raw).toLowerCase()
    return value === 'true' ? true : value === 'false' ? false : null
}

function modeOf(userInvocable: boolean, modelInvocable: boolean): InvocationMode {
    if (userInvocable && modelInvocable) return 'both'
    if (userInvocable) return 'user'
    if (modelInvocable) return 'agent'
    return 'neither'
}

type MetadataKey = 'works_in' | 'tags'
const METADATA_KEYS: readonly MetadataKey[] = ['works_in', 'tags']
const CHILD_LINE = /^(\s+)([A-Za-z0-9_-]+):(?:\s+(.*))?$/
const FLOW_ENTRY = /^([A-Za-z0-9_-]+)\s*:\s*(.*)$/

/** Where `metadata` sits in the head, and the raw values of the two keys the form owns there. */
interface Metadata {
    /** The index of the `metadata:` line. */
    line: number
    /** One past the block's last line: the `metadata:` line alone for the one-line form. */
    end: number
    /** The indent of the block's keys; `null` for the one-line form or an empty block. */
    indent: string | null
    /** The one-line form's entries, in order, raw; `null` for a block. */
    flow: [string, string][] | null
    values: Partial<Record<MetadataKey, string>>
}

/** The entries of a one-line `{a: b, c: "d, e"}`, or `null` when it is anything more than plain entries. */
function readFlow(value: string): [string, string][] | null {
    if (!value.startsWith('{') || !value.endsWith('}')) return null
    const parts: string[] = []
    let current = ''
    let quote: string | null = null
    for (const char of value.slice(1, -1)) {
        if (quote) {
            current += char
            if (char === quote) quote = null
        } else if (char === '"' || char === "'") {
            quote = char
            current += char
        } else if ('[]{}'.includes(char)) {
            return null
        } else if (char === ',') {
            parts.push(current)
            current = ''
        } else {
            current += char
        }
    }
    if (quote) return null
    parts.push(current)
    const entries: [string, string][] = []
    for (const part of parts.map((item) => item.trim()).filter((item) => item !== '')) {
        const match = FLOW_ENTRY.exec(part)
        if (!match) return null
        entries.push([match[1], match[2]])
    }
    return entries
}

/** `metadata` in the head: `undefined` when there is none, `null` when the form cannot rewrite its two keys. */
function readMetadata(head: readonly string[]): Metadata | null | undefined {
    const lines = head.flatMap((line, index) => (KEY_LINE.exec(line)?.[1] === 'metadata' ? [index] : []))
    if (lines.length === 0) return undefined
    if (lines.length > 1) return null
    const line = lines[0]
    const value = (KEY_LINE.exec(head[line])?.[2] ?? '').trim()
    const values: Metadata['values'] = {}
    if (value !== '' && !value.startsWith('#')) {
        const flow = readFlow(value)
        if (flow === null) return null
        for (const [key, raw] of flow) {
            if (!(METADATA_KEYS as readonly string[]).includes(key)) continue
            if (Object.hasOwn(values, key) || !isScalarLine(raw, undefined)) return null
            values[key as MetadataKey] = raw
        }
        return { line, end: line + 1, indent: null, flow, values }
    }
    let end = line + 1
    while (end < head.length && (head[end].trim() === '' || head[end].startsWith('#') || /^\s/.test(head[end]))) end += 1
    while (end > line + 1 && (head[end - 1].trim() === '' || head[end - 1].startsWith('#'))) end -= 1
    let indent: string | null = null
    for (let index = line + 1; index < end; index += 1) {
        const match = CHILD_LINE.exec(head[index])
        if (!match) continue
        indent ??= match[1]
        if (match[1] !== indent || !(METADATA_KEYS as readonly string[]).includes(match[2])) continue
        const key = match[2] as MetadataKey
        const next = head.slice(index + 1, end).find((other) => other.trim() !== '' && !other.trimStart().startsWith('#'))
        if (next !== undefined && /^\s/.test(next) && /^\s*/.exec(next)![0].length > indent.length) return null
        if (Object.hasOwn(values, key) || !isScalarLine(match[3], undefined)) return null
        values[key] = match[3] ?? ''
    }
    return { line, end, indent, flow: null, values }
}

function readWorksIn(raw: string | undefined): WorksIn | null {
    const value = raw === undefined ? '' : readScalar(raw)
    return (WORKS_IN as readonly string[]).includes(value) ? (value as WorksIn) : null
}

function readTags(raw: string | undefined): string[] {
    if (raw === undefined) return []
    return readScalar(raw)
        .split(',')
        .map((tag) => tag.trim())
        .filter((tag) => tag !== '')
}

/** `head` with the two metadata keys set to `wanted` (`null` removes one), touching only the keys in `changed`. */
function writeMetadata(head: string[], wanted: Record<MetadataKey, string | null>, changed: readonly MetadataKey[]): string[] {
    if (changed.length === 0) return head
    const metadata = readMetadata(head)
    if (metadata === null) return head
    if (metadata === undefined) {
        const added = METADATA_KEYS.filter((key) => wanted[key] !== null).map((key) => `  ${key}: ${wanted[key]}`)
        return added.length === 0 ? head : [...head, 'metadata:', ...added]
    }
    if (metadata.flow !== null) {
        const kept = metadata.flow.filter(([key]) => !changed.includes(key as MetadataKey)).map(([key, raw]) => `  ${key}: ${raw}`)
        const set = changed.filter((key) => wanted[key] !== null).map((key) => `  ${key}: ${wanted[key]}`)
        const block = [...kept, ...set]
        return [...head.slice(0, metadata.line), ...(block.length > 0 ? ['metadata:', ...block] : []), ...head.slice(metadata.end)]
    }
    const indent = metadata.indent ?? '  '
    const block: string[] = []
    const seen = new Set<MetadataKey>()
    for (const line of head.slice(metadata.line + 1, metadata.end)) {
        const match = CHILD_LINE.exec(line)
        const key = match && match[1] === indent ? (match[2] as MetadataKey) : null
        if (key === null || !METADATA_KEYS.includes(key)) {
            block.push(line)
            continue
        }
        seen.add(key)
        if (!changed.includes(key)) block.push(line)
        else if (wanted[key] !== null) block.push(`${indent}${key}: ${wanted[key]}`)
    }
    for (const key of changed) {
        if (!seen.has(key) && wanted[key] !== null) block.push(`${indent}${key}: ${wanted[key]}`)
    }
    const empty = block.every((line) => line.trim() === '') && (KEY_LINE.exec(head[metadata.line])?.[2] ?? '').trim() === ''
    return [...head.slice(0, metadata.line), ...(empty ? [] : [head[metadata.line], ...block]), ...head.slice(metadata.end)]
}

/**
 * The document behind a `SKILL.md` text, or `null` when an owned field is not one scalar line —
 * the form has no way to rewrite it and the text is the only editor.
 */
export function readSkillMd(text: string): SkillDocument | null {
    // Preserve line endings through the text editor; the form writes LF-only documents.
    if (text.includes('\r')) return null
    const lines = text.split('\n')
    if (lines[0] !== FENCE) {
        return { head: [], lead: '', fields: { description: '', argumentHint: '', mode: 'both', worksIn: null, tags: [], body: text } }
    }
    const close = lines.indexOf(FENCE, 1)
    if (close === -1) return null
    const head = lines.slice(1, close)
    const values: Partial<Record<OwnedKey, string>> = {}
    for (const [index, line] of head.entries()) {
        const rank = ownedRank(line)
        if (rank === -1) continue
        const match = KEY_LINE.exec(line)
        // YAML scalars may continue after blank lines or comments. Never leave a
        // continuation behind when replacing the first line.
        const next = head.slice(index + 1).find((line) => line.trim() !== '' && !line.trimStart().startsWith('#'))
        if (next !== undefined && /^\s/.test(next)) return null
        if (!isScalarLine(match?.[2], next)) return null
        if (Object.hasOwn(values, OWNED[rank])) return null
        values[OWNED[rank]] = match?.[2] ?? ''
    }
    // Unsupported YAML boolean spellings/types belong in the text editor, not
    // silently replaced with the default audience.
    for (const key of ['user-invocable', 'disable-model-invocation'] as const) {
        if (values[key] !== undefined && readBool(values[key]) === null) return null
    }
    const metadata = readMetadata(head)
    if (metadata === null) return null
    const userInvocable = values['user-invocable'] === undefined ? true : (readBool(values['user-invocable']) ?? true)
    const modelInvocable = values['disable-model-invocation'] === undefined ? true : !(readBool(values['disable-model-invocation']) ?? false)
    const after = lines.slice(close + 1).join('\n')
    const lead = after.startsWith('\n') ? '\n' : ''
    return {
        head,
        lead,
        fields: {
            description: readScalar(values.description ?? ''),
            argumentHint: readScalar(values['argument-hint'] ?? ''),
            mode: modeOf(userInvocable, modelInvocable),
            worksIn: readWorksIn(metadata?.values.works_in),
            tags: readTags(metadata?.values.tags),
            body: after.slice(lead.length),
        },
    }
}

/**
 * The text with `fields` applied to `document`: an owned line is rewritten only when its value
 * changed, added in the format's usual order when it is new, and removed when it is back at its
 * default (an empty hint, a flag at the format's default). A body-only file gains a head only
 * when there is something to put in it.
 */
export function writeSkillMd(document: SkillDocument, fields: SkillFields): string {
    const wanted: Record<OwnedKey, string | null> = {
        description: fields.description === '' ? null : writeScalar(fields.description),
        'argument-hint': fields.argumentHint === '' ? null : writeScalar(fields.argumentHint),
        'user-invocable': fields.mode === 'agent' || fields.mode === 'neither' ? 'false' : null,
        'disable-model-invocation': fields.mode === 'user' || fields.mode === 'neither' ? 'true' : null,
    }
    const unchanged: Record<OwnedKey, boolean> = {
        description: fields.description === document.fields.description,
        'argument-hint': fields.argumentHint === document.fields.argumentHint,
        'user-invocable': fields.mode === document.fields.mode,
        'disable-model-invocation': fields.mode === document.fields.mode,
    }
    let head: string[] = []
    const seen = new Set<OwnedKey>()
    for (const line of document.head) {
        const rank = ownedRank(line)
        if (rank === -1) {
            head.push(line)
            continue
        }
        const key = OWNED[rank]
        seen.add(key)
        if (unchanged[key]) head.push(line)
        else if (wanted[key] !== null) head.push(`${key}: ${wanted[key]}`)
    }
    for (const [rank, key] of OWNED.entries()) {
        if (seen.has(key) || wanted[key] === null) continue
        // After the last owned line that comes before it in the format's usual order; at the top otherwise.
        let after = -1
        for (const [index, line] of head.entries()) {
            const other = ownedRank(line)
            if (other !== -1 && other < rank) after = index
        }
        head.splice(after + 1, 0, `${key}: ${wanted[key]}`)
    }
    const sameTags = fields.tags.length === document.fields.tags.length && fields.tags.every((tag, index) => tag === document.fields.tags[index])
    head = writeMetadata(
        head,
        { works_in: fields.worksIn, tags: fields.tags.length === 0 ? null : writeScalar(fields.tags.join(', ')) },
        [...(fields.worksIn === document.fields.worksIn ? [] : (['works_in'] as const)), ...(sameTags ? [] : (['tags'] as const))]
    )
    if (head.length === 0) return fields.body
    return `${FENCE}\n${head.join('\n')}\n${FENCE}\n${document.lead}${fields.body}`
}

/** The index of the top-level `name:` line in the head of `lines`, or `-1`; `end` is the closing fence. */
function nameLine(lines: readonly string[]): { index: number; end: number } {
    if (lines[0] !== FENCE) return { index: -1, end: -1 }
    const end = lines.indexOf(FENCE, 1)
    if (end === -1) return { index: -1, end }
    const index = lines.findIndex((line, at) => at > 0 && at < end && KEY_LINE.exec(line)?.[1] === 'name')
    return { index, end }
}

/** The value of the frontmatter's `name:` line, or `null` when the text has none. */
export function frontmatterName(text: string): string | null {
    const lines = text.split('\n')
    const { index } = nameLine(lines)
    return index === -1 ? null : readScalar(KEY_LINE.exec(lines[index])?.[2] ?? '')
}

/** The text with its `name:` line set to `name`; unchanged when it has no such line. */
export function withFrontmatterName(text: string, name: string): string {
    const lines = text.split('\n')
    const { index } = nameLine(lines)
    if (index === -1 || frontmatterName(text) === name) return text
    lines[index] = `name: ${writeScalar(name)}`
    return lines.join('\n')
}
