/**
 * The form's view of a `SKILL.md`: the four fields it owns read out of the frontmatter and
 * written back in place, every other line of the head kept byte for byte.
 *
 * Not a YAML parser. The head is a list of lines; an owned key is one `key: scalar` line, and
 * that is all the form ever rewrites — a value that is not a scalar on one line (a block, a list,
 * a mapping) makes the file one the form cannot edit, and the caller falls back to the text. The
 * format's two rules apply as documented: frontmatter only when `---` is the first line, and
 * an unquoted line read with its trailing ` # comment` dropped.
 */

/** Who may invoke a skill — the format's two booleans, as the panel names them. */
export type InvocationMode = 'both' | 'user' | 'agent' | 'neither'

export interface SkillFields {
    description: string
    argumentHint: string
    mode: InvocationMode
    body: string
}

/** The text as read: the head lines (fences excluded) with the values the form found in them. */
export interface SkillDocument {
    readonly head: readonly string[]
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
        !/(:\s|\s#)/.test(value) &&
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

/**
 * The document behind a `SKILL.md` text, or `null` when an owned field is not one scalar line —
 * the form has no way to rewrite it and the text is the only editor.
 */
export function readSkillMd(text: string): SkillDocument | null {
    // Preserve line endings through the text editor; the form writes LF-only documents.
    if (text.includes('\r')) return null
    const lines = text.split('\n')
    if (lines[0] !== FENCE) {
        return { head: [], fields: { description: '', argumentHint: '', mode: 'both', body: text } }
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
    const userInvocable = values['user-invocable'] === undefined ? true : (readBool(values['user-invocable']) ?? true)
    const modelInvocable = values['disable-model-invocation'] === undefined ? true : !(readBool(values['disable-model-invocation']) ?? false)
    return {
        head,
        fields: {
            description: readScalar(values.description ?? ''),
            argumentHint: readScalar(values['argument-hint'] ?? ''),
            mode: modeOf(userInvocable, modelInvocable),
            body: lines.slice(close + 1).join('\n'),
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
    const head: string[] = []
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
    if (head.length === 0) return fields.body
    return `${FENCE}\n${head.join('\n')}\n${FENCE}\n${fields.body}`
}
