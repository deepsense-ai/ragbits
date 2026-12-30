import { createApiTransport, requireApiSuccess } from '@ragbits/agui'
import type { InvocationMode, WorksIn } from './frontmatter'

/**
 * The `/api/skills` client and the `features.skills` parser — the plugin's wiring, kept apart
 * from its rendering so both halves are testable without a fetch.
 */

export interface UnavailableBehaviour {
    kind: string
    detail: string
    executes: boolean
}

export interface BundleFile {
    path: string
    content_type: string
    size: number
}

/** A pull request publishing a skill; `merged` settles and is normally not shown. `remove` is not opened yet. */
export interface Submission {
    state: 'open' | 'changes_requested' | 'checks_failed' | 'closed' | 'merged'
    url: string
    number: number
    kind: 'publish' | 'version' | 'remove'
    notes: string
    /** When it was opened or last changed state; absent from an older server. */
    updated_at?: string | null
}

/** The states in which a pull request is still open: a new Submit updates it. */
export const OPEN_SUBMISSION_STATES: readonly Submission['state'][] = ['open', 'changes_requested', 'checks_failed']

/** Why the server would refuse a Submit (`GET /api/skills/personal/publish/check`). */
export type PublishRefusal = 'publishing_off' | 'not_found' | 'runs_code' | 'nothing_to_submit' | 'name_taken' | 'in_review' | 'merged' | 'not_publishable'

/** Which rule of the company repos a `not_publishable` skill breaks. */
export type PublishRule = 'description_too_long' | 'underscore' | 'double_hyphen' | 'reserved_word'

/** What a Submit of one skill would open, or why it would be refused, with the server's reason. */
export interface PublishCheck {
    kind: 'publish' | 'version' | null
    refusal: PublishRefusal | null
    reason: string | null
    /** For `not_publishable`: the rule it breaks; absent from an older server. */
    rule?: PublishRule | null
    /** The longest description the marketplace takes; absent from an older server. */
    max_description_chars?: number | null
}

/** What the author of a company skill sees about it; anyone else's reads `published`. */
export type AuthorStatus =
    | 'published'
    | 'in_review'
    | 'changes_requested'
    | 'checks_failed'
    | 'not_accepted'
    | 'removal_in_review'

/**
 * One company skill with what the caller has done with it. `counts` is `null` for core skills and from an older
 * server; `counts.votes` and `author.display_name` are `null` until built.
 */
export interface CompanySkill {
    name: string
    description: string
    tier: 'core' | 'contrib'
    version: number
    added: boolean
    mine: boolean
    draft: boolean
    submission: Submission | null
    status: AuthorStatus
    commit: string
    synced_at: string | null
    /** When the skill last changed in the repo; absent or `null` from an older server, then `synced_at` stands in. */
    updated_at?: string | null
    author: { id: string | null; display_name: string | null }
    /** `metadata.tags`; `null` from an older server. */
    tags: string[] | null
    /** `metadata.works_in`; `null` when the skill does not say. */
    works_in?: WorksIn | null
    counts: { votes: number | null; installs: number | null } | null
    /** What the skill page shows for a skill that is not on: the same as a listed skill's; absent from an older server. */
    mode?: SkillSummary['mode']
    argument_hint?: string | null
    unavailable?: UnavailableBehaviour[]
    files?: BundleFile[]
    metadata?: Record<string, unknown>
    /** Where a person reads the source; `null` when the app gave none. */
    source_url?: string | null
}

/** `GET /api/skills/company`: the company's skills, `core` first. */
export interface CompanySkillsListing {
    format: string
    skills: CompanySkill[]
}

/** How the caller's copy of their own company skill relates to its marketplace version. */
export type SyncState = 'in_sync' | 'personal_ahead' | 'marketplace_newer' | 'both_changed'

export interface SkillSummary {
    namespace: 'shipped' | 'personal' | 'company'
    name: string
    menu_name: string
    description: string
    when_to_use: string | null
    argument_hint: string | null
    arguments: string[]
    mode: 'both' | 'user' | 'agent' | 'neither'
    user_invocable: boolean
    model_invocable: boolean
    unavailable: UnavailableBehaviour[]
    files: BundleFile[]
    unknown_fields: string[]
    /** `metadata.tags`; absent from an older server. */
    tags?: string[]
    /** `metadata.works_in`; `null` when the skill does not say. */
    works_in?: WorksIn | null
    revision: string | null
    revision_number?: number
    updated_at?: string
    source?: Record<string, unknown>
    submission?: Submission | null
    /** For a copy of the caller's own company skill; `null` for any other personal skill. */
    sync?: SyncState | null
    /** The company version a copy was made from. */
    base_version?: number | null
}

/** One skill with its text: `skill_md` as stored for the caller's own, `null` otherwise. */
export interface SkillDetail extends SkillSummary {
    body: string
    skill_md: string | null
    frontmatter: Record<string, unknown>
}

/** One file beside `SKILL.md`, as text (`GET /api/skills/file`). */
export interface SkillFile {
    path: string
    content_type: string
    size: number
    text: string
}

/** Why a personal skill keeps its name, or `null` when it may be renamed; the server applies the same rules. */
export function renameRefusal(skill: SkillSummary, company: readonly CompanySkill[] | null): string | null {
    if (company?.some((entry) => entry.name === skill.name && entry.mine)) return 'A copy keeps the name of its marketplace skill.'
    const state = skill.submission?.state
    if (state === 'merged') return 'It is merged and reaches the marketplace soon, so it keeps its name.'
    if (state === 'open' || state === 'changes_requested' || state === 'checks_failed') return 'You can rename it after the review ends.'
    return null
}

/** The endings of the files the editor can write, as the server types them (`bundle.content_type_for`). */
export const TEXT_FILE_ENDINGS = ['.md', '.markdown', '.txt', '.json', '.yaml', '.yml', '.csv', '.html', '.py', '.sh', '.js', '.ts'] as const

/** Why `path` cannot be added to a skill beside `taken`, or `null` when it can; spaces around `path` are ignored, as it is added trimmed. */
export function newFileProblem(rawPath: string, taken: readonly string[]): string | null {
    const path = rawPath.trim()
    if (path === '') return 'Type a path, such as references/notes.md.'
    const parts = path.split('/')
    if (path.includes('\\') || parts.some((part) => part === '' || part === '.' || part === '..')) {
        return 'Use a path inside the skill, such as references/notes.md.'
    }
    if (path.toLowerCase() === 'skill.md') return 'SKILL.md is the skill itself; pick another name.'
    if (taken.some((other) => other.toLowerCase() === path.toLowerCase())) return 'The skill has a file of this name already.'
    if (!TEXT_FILE_ENDINGS.some((ending) => path.toLowerCase().endsWith(ending))) return `Only text files can be added here: ${TEXT_FILE_ENDINGS.join(', ')}.`
    return null
}

/** Whether the file route sends a file's content: text, JSON and YAML; anything else is refused. */
export function isTextFile(file: BundleFile): boolean {
    return file.content_type.startsWith('text/') || file.content_type === 'application/json' || file.content_type === 'application/yaml'
}

export interface SkillsListing {
    format: string
    skills: SkillSummary[]
    limits: { max_personal_skills: number; max_bundle_bytes: number; max_bundle_files: number }
}

/** Where the chat shows the skills picker: above the composer, in its bar beside the text box, or not at all. */
export type PickerPlacement = 'above' | 'composer' | 'off'

/** Which skills a client row shows on: the company's (core and marketplace), shipped, or the caller's own. */
export type ClientNamespace = 'company' | 'shipped' | 'personal'

/**
 * Another place a skill can be used, a row of the skill page's "Try it out", as the app declares it.
 * `command` is a template with `{name}`, `{tier}` and `{marketplace}` (from `marketplaces` per tier).
 */
export type SkillClientRow = { label: string; text: string; namespaces: ClientNamespace[] } & (
    | { action: 'link'; url: string }
    | { action: 'command'; command: string; marketplaces: Record<string, string> }
    | { action: 'export' }
    | { action: 'soon' }
)

/** The deployment's words for the panel (`features.skills.ui`); neutral ones when the server sends none. */
export interface SkillsUiText {
    app_name: string
    /** Noun phrases the panel puts after "the": "Core skills come from the <core_owner>". */
    core_owner: string
    shipped_owner: string
    /** Who a published skill is shared with: "Skills shared by people in <organization>". */
    organization: string
    review_noun: string
    subtitles: Partial<Record<'marketplace' | 'core' | 'personal' | 'submissions', string>>
    /** The label of the skill page's button to its source ("GitHub"); "Source" when not given. */
    source_label?: string
    /** Other places a skill can be used; none unless the app declares them. */
    clients?: SkillClientRow[]
    /** A second sentence for the On/Off tooltip. */
    on_off_note?: string
    /** The tags a skill may carry; none (or absent, from an older host) hides the tag picker and the Tags filter. */
    tags?: string[]
}

export const DEFAULT_UI_TEXT: SkillsUiText & Required<Pick<SkillsUiText, 'source_label' | 'clients'>> = {
    app_name: 'this app',
    core_owner: 'Core team',
    shipped_owner: 'App team',
    organization: 'your organization',
    review_noun: 'review',
    subtitles: {},
    source_label: 'Source',
    clients: [],
    tags: [],
}

/**
 * Where a skill works for the filters and its page: what it says, else outside this app when it
 * runs code (this app never runs it), else everywhere.
 */
export function worksInOf(skill: { works_in?: WorksIn | null; unavailable?: UnavailableBehaviour[] }): WorksIn {
    if (skill.works_in) return skill.works_in
    return (skill.unavailable ?? []).some((item) => item.executes) ? 'outside_app' : 'everywhere'
}

/** The label of a "Where it works" choice, in the app's own name. */
export function worksInLabel(value: WorksIn, appName: string): string {
    return value === 'everywhere' ? 'Everywhere' : value === 'app_only' ? `Only in ${appName}` : `Only outside ${appName}`
}

const text = (value: unknown, fallback: string): string => (typeof value === 'string' && value.trim() ? value.trim() : fallback)

const NAMESPACES: ClientNamespace[] = ['company', 'shipped', 'personal']

/** Only http(s) URLs from the server become links: anything else stays text. */
export function isWebUrl(url: string): boolean {
    try {
        return ['http:', 'https:'].includes(new URL(url).protocol)
    } catch {
        return false
    }
}

/** One declared client row, or `null` when it is malformed: a bad row is left out, not guessed at. */
function parseClient(raw: unknown): SkillClientRow | null {
    if (typeof raw !== 'object' || raw === null) return null
    const row = raw as Record<string, unknown>
    if (typeof row.label !== 'string' || !row.label.trim()) return null
    const namespaces = Array.isArray(row.namespaces) ? NAMESPACES.filter((namespace) => (row.namespaces as unknown[]).includes(namespace)) : NAMESPACES
    const base = { label: row.label.trim(), text: typeof row.text === 'string' ? row.text : '', namespaces }
    switch (row.action) {
        case 'link':
            return typeof row.url === 'string' && isWebUrl(row.url) ? { ...base, action: 'link', url: row.url } : null
        case 'command': {
            if (typeof row.command !== 'string' || !row.command.trim()) return null
            const marketplaces: Record<string, string> = {}
            if (typeof row.marketplaces === 'object' && row.marketplaces !== null) {
                for (const [tier, name] of Object.entries(row.marketplaces)) if (typeof name === 'string') marketplaces[tier] = name
            }
            return { ...base, action: 'command', command: row.command.trim(), marketplaces }
        }
        case 'export':
            return { ...base, action: 'export' }
        case 'soon':
            return { ...base, action: 'soon' }
        default:
            return null
    }
}

/**
 * The command of a `command` row for one skill, or `null` when the template needs a marketplace
 * the row does not name for this tier.
 */
export function clientCommand(row: Extract<SkillClientRow, { action: 'command' }>, name: string, tier: string): string | null {
    const marketplace = row.marketplaces[tier]
    if (row.command.includes('{marketplace}') && marketplace === undefined) return null
    return row.command.replaceAll('{name}', name).replaceAll('{tier}', tier).replaceAll('{marketplace}', marketplace ?? '')
}

export function parseUiText(raw: unknown): SkillsUiText {
    if (typeof raw !== 'object' || raw === null) return DEFAULT_UI_TEXT
    const ui = raw as Record<string, unknown>
    const subtitles: SkillsUiText['subtitles'] = {}
    if (typeof ui.subtitles === 'object' && ui.subtitles !== null) {
        for (const tab of ['marketplace', 'core', 'personal', 'submissions'] as const) {
            const line = (ui.subtitles as Record<string, unknown>)[tab]
            if (typeof line === 'string' && line.trim()) subtitles[tab] = line.trim()
        }
    }
    return {
        app_name: text(ui.app_name, DEFAULT_UI_TEXT.app_name),
        core_owner: text(ui.core_owner, DEFAULT_UI_TEXT.core_owner),
        shipped_owner: text(ui.shipped_owner, DEFAULT_UI_TEXT.shipped_owner),
        organization: text(ui.organization, DEFAULT_UI_TEXT.organization),
        review_noun: text(ui.review_noun, DEFAULT_UI_TEXT.review_noun),
        subtitles,
        source_label: text(ui.source_label, DEFAULT_UI_TEXT.source_label),
        clients: Array.isArray(ui.clients) ? ui.clients.map(parseClient).filter((row): row is SkillClientRow => row !== null) : [],
        ...(typeof ui.on_off_note === 'string' && ui.on_off_note.trim() ? { on_off_note: ui.on_off_note.trim() } : {}),
        tags: Array.isArray(ui.tags) ? ui.tags.flatMap((tag): string[] => (typeof tag === 'string' && tag.trim() !== '' && !tag.includes(',') ? [tag.trim()] : [])) : [],
    }
}

export interface SkillsConfig {
    personal: boolean
    /** Whether the server can open pull requests: Publish and Edit hide without it. */
    publishing: boolean
    format: string | null
    picker: PickerPlacement
    limits: { max_personal_skills: number; max_bundle_bytes: number; max_bundle_files: number } | null
    ui: SkillsUiText
}

/** `features.skills` — static: that personal skills exist, the format, the limits. Never a name. */
export function parseSkillsConfig(featureConfig: unknown): SkillsConfig | null {
    if (typeof featureConfig !== 'object' || featureConfig === null) return null
    const raw = featureConfig as { personal?: unknown; publishing?: unknown; format?: unknown; picker?: unknown; limits?: unknown; ui?: unknown }
    if (raw.personal !== true) return null
    const limits = raw.limits as SkillsConfig['limits'] | undefined
    return {
        personal: true,
        publishing: raw.publishing === true,
        format: typeof raw.format === 'string' ? raw.format : null,
        // An older server announces no placement: the picker stays where it always was.
        picker: raw.picker === 'composer' || raw.picker === 'off' ? raw.picker : 'above',
        limits:
            limits && typeof limits === 'object'
                ? {
                      max_personal_skills: Number(limits.max_personal_skills) || 0,
                      max_bundle_bytes: Number(limits.max_bundle_bytes) || 0,
                      max_bundle_files: Number(limits.max_bundle_files) || 0,
                  }
                : null,
        ui: parseUiText(raw.ui),
    }
}

/** A file picked in the browser, as the import route takes it. */
export interface UploadEntry {
    path: string
    content_base64: string
}

export class SkillsClient {
    private readonly transport: ReturnType<typeof createApiTransport>

    constructor(apiUrl: string, headers: Record<string, string> | undefined, onAuthError: () => void) {
        this.transport = createApiTransport({ apiUrl, headers, onAuthError })
    }

    private request(path: string, init?: RequestInit): Promise<Response> {
        return this.transport(path, init).then(requireApiSuccess)
    }

    async list(): Promise<SkillsListing> {
        return (await this.request('/api/skills')).json() as Promise<SkillsListing>
    }

    async get(name: string, namespace?: SkillSummary['namespace']): Promise<SkillDetail> {
        const query = new URLSearchParams({ name, ...(namespace ? { namespace } : {}) })
        return (await this.request(`/api/skills/skill?${query}`)).json() as Promise<SkillDetail>
    }

    async getFile(namespace: SkillSummary['namespace'], name: string, path: string): Promise<SkillFile> {
        const query = new URLSearchParams({ namespace, name, path })
        return (await this.request(`/api/skills/file?${query}`)).json() as Promise<SkillFile>
    }

    /**
     * The editor's save: `SKILL.md` for a new skill, or the next revision of one, as one revision.
     * `files` holds the text files that changed (`null` deletes one); the others are kept. `newName`
     * renames the skill in the same save. `baseRevision` is the revision the editor loaded: the
     * server refuses the save (409) when the skill changed, was renamed or was deleted since.
     * `create` is the save of a new skill: refused (409) when the caller already has one of that name.
     */
    async save(name: string, skillMd: string, changes: { files?: Record<string, string | null>; newName?: string; baseRevision?: string | null; create?: boolean } = {}): Promise<SkillDetail> {
        const { files, newName, baseRevision, create } = changes
        return (await this.request('/api/skills/personal', {
            method: 'PUT', headers: { 'content-type': 'application/json' },
            body: JSON.stringify({
                name,
                skill_md: skillMd,
                ...(files && Object.keys(files).length > 0 ? { files } : {}),
                ...(newName !== undefined && newName !== name ? { new_name: newName } : {}),
                ...(baseRevision ? { base_revision: baseRevision } : {}),
                ...(create ? { create } : {}),
            }),
        })).json() as Promise<SkillDetail>
    }

    async importZip(zipBase64: string, name?: string): Promise<SkillSummary> {
        return this.post({ zip_base64: zipBase64, ...(name ? { name } : {}) })
    }

    async importFiles(name: string, files: UploadEntry[]): Promise<SkillSummary> {
        return this.post({ name, files })
    }

    private async post(body: unknown): Promise<SkillSummary> {
        return (await this.request('/api/skills/import', {
            method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body),
        })).json() as Promise<SkillSummary>
    }

    async exportZip(name: string): Promise<Blob> {
        return (await this.request(`/api/skills/export?name=${encodeURIComponent(name)}`)).blob()
    }

    async listCompany(): Promise<CompanySkill[]> {
        return ((await (await this.request('/api/skills/company')).json()) as CompanySkillsListing).skills
    }

    private async postJson(path: string, body: unknown): Promise<Response> {
        return this.request(path, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) })
    }

    /** Open the pull request for a personal skill, or a new version of the caller's company skill. */
    async publish(name: string, notes: string): Promise<Submission> {
        return (await this.postJson('/api/skills/personal/publish', { name, notes })).json() as Promise<Submission>
    }

    /** What a publish of `name` would open, or why it would be refused; opens nothing. */
    async checkPublish(name: string): Promise<PublishCheck> {
        return (await this.request(`/api/skills/personal/publish/check?name=${encodeURIComponent(name)}`)).json() as Promise<PublishCheck>
    }

    /** The author's working copy of a company skill: a personal skill of that name. */
    async editCompany(name: string): Promise<SkillSummary> {
        return (await this.postJson('/api/skills/company/edit', { name })).json() as Promise<SkillSummary>
    }

    /** Replace the author's copy of their company skill with the marketplace version. */
    async pull(name: string): Promise<SkillSummary> {
        return (await this.postJson('/api/skills/company/edit', { name, replace: true })).json() as Promise<SkillSummary>
    }

    /** A new personal skill `newName` made from a company or shipped skill. */
    async fork(namespace: 'company' | 'shipped', name: string, newName: string): Promise<SkillSummary> {
        return (await this.postJson('/api/skills/company/fork', { name, new_name: newName, namespace })).json() as Promise<SkillSummary>
    }

    async setAdded(name: string, added: boolean): Promise<void> {
        await this.request(`/api/skills/company/added?name=${encodeURIComponent(name)}`, { method: added ? 'PUT' : 'DELETE' })
    }

    async remove(name: string): Promise<void> {
        await this.request(`/api/skills/personal?name=${encodeURIComponent(name)}`, { method: 'DELETE' })
    }
}

/** The bytes of a `File` as base64, for the JSON import body. */
export async function fileToBase64(file: Blob): Promise<string> {
    const buffer = await file.arrayBuffer()
    const bytes = new Uint8Array(buffer)
    let binary = ''
    for (let i = 0; i < bytes.length; i += 0x8000) {
        binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000))
    }
    return btoa(binary)
}

/**
 * A directory pick (`webkitdirectory`) gives paths like `my-skill/SKILL.md`: the first segment is
 * the bundle's name, the rest is the path inside it. A flat pick of loose files has no name.
 */
export function bundleFromPicked(files: { relativePath: string; content_base64: string }[]): {
    name: string | null
    entries: UploadEntry[]
} {
    const roots = new Set<string>()
    const entries: UploadEntry[] = []
    let wrapped = true
    for (const file of files) {
        const parts = file.relativePath.split('/').filter((part) => part && part !== '.')
        if (parts.length < 2) wrapped = false
        roots.add(parts[0])
        entries.push({ path: parts.join('/'), content_base64: file.content_base64 })
    }
    if (wrapped && roots.size === 1) {
        const root = [...roots][0]
        return {
            name: root,
            entries: entries.map((entry) => ({ ...entry, path: entry.path.slice(root.length + 1) })),
        }
    }
    return { name: null, entries }
}

/**
 * A fresh skill's steps, one per audience: what a slash command, background knowledge, and a
 * skill for both need said differently. The form supplies the frontmatter. The guidance is in
 * HTML comments — shown while writing, dropped when rendered, harmless if left in.
 */
export function skillTemplate(mode: InvocationMode): string {
    switch (mode) {
        case 'user':
            return `## What to do
<!-- What to answer or produce when you send /name. $ARGUMENTS is everything you typed after the
     name, $0 the first word. Example: "Summarise the $0 project's open tickets for this week." -->

## How to answer
<!-- Shape and tone: a table or bullets, how long, what to leave out, who it is written for. -->
`
        case 'agent':
            return `## What this covers
<!-- Facts, rules or house style the agent should know when the description fits the moment.
     It reads this on its own, so write it as reference, not as a conversation. -->

## Rules
<!-- One per line. Say what must always or never happen — "never quote a price without the
     currency", "escalate anything over €500". -->
-

## Example
<!-- A typical question and the answer you expect, so the tone is unmistakable. -->
`
        default:
            return `## When to use it
<!-- The situation this is for: what the user says or needs that means this skill applies.
     The agent reads it to decide; you send /name to be explicit. -->

## Steps
<!-- What to do, in order: check, ask, look up, then answer. $ARGUMENTS is what was typed after
     /name, $0 the first word. -->
1.

## How to answer
<!-- Tone, what to include, what never to promise. -->
`
    }
}

/**
 * A shipped skill's text reassembled from its frontmatter and body, so "duplicate as mine" seeds
 * the editor with something the parser accepts. Scalars and flat lists only — anything nested is
 * left out, and the editor shows the result before it is saved.
 */
export function composeSkillMd(frontmatter: Record<string, unknown>, body: string): string {
    const lines: string[] = []
    for (const [key, value] of Object.entries(frontmatter)) {
        if (typeof value === 'string') lines.push(`${key}: ${JSON.stringify(value)}`)
        else if (typeof value === 'boolean' || typeof value === 'number') lines.push(`${key}: ${String(value)}`)
        else if (Array.isArray(value) && value.every((item) => typeof item === 'string')) {
            lines.push(`${key}: [${value.map((item) => JSON.stringify(item)).join(', ')}]`)
        }
    }
    const head = lines.length > 0 ? `---\n${lines.join('\n')}\n---\n\n` : ''
    return `${head}${body.replace(/\s+$/, '')}\n`
}

/** The name the format takes: what the user typed, lower-cased, with runs of anything else as `-`. */
export function suggestName(raw: string): string {
    return raw
        .toLowerCase()
        .replace(/\.zip$/, '')
        .replace(/[^a-z0-9_-]+/g, '-')
        .replace(/^[-_]+|[-_]+$/g, '')
        .slice(0, 64)
}
