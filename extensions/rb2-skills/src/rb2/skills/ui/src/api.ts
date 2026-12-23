import { createApiTransport, requireApiSuccess } from '@ragbits/agui'
import type { InvocationMode } from './frontmatter'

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
}

/** What the author of a company skill sees about it; anyone else's reads `published`. */
export type AuthorStatus =
    | 'published'
    | 'in_review'
    | 'changes_requested'
    | 'checks_failed'
    | 'not_accepted'
    | 'removal_in_review'

/** One company skill with what the caller has done with it. `tags`, `counts` and `author.display_name` are `null` until built. */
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
    author: { id: string | null; display_name: string | null }
    tags: string[] | null
    counts: { votes: number | null; installs: number | null } | null
}

/** `GET /api/skills/company`: the company's skills, `core` first. */
export interface CompanySkillsListing {
    format: string
    skills: CompanySkill[]
}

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
    revision: string | null
    revision_number?: number
    updated_at?: string
    source?: Record<string, unknown>
    submission?: Submission | null
}

/** One skill with its text: `skill_md` as stored for the caller's own, `null` for a shipped one. */
export interface SkillDetail extends SkillSummary {
    body: string
    skill_md: string | null
    frontmatter: Record<string, unknown>
}

export interface SkillsListing {
    format: string
    skills: SkillSummary[]
    limits: { max_personal_skills: number; max_bundle_bytes: number; max_bundle_files: number }
}

/** Where the chat shows the skills picker: above the composer, in its bar beside the text box, or not at all. */
export type PickerPlacement = 'above' | 'composer' | 'off'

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
    /** A second sentence for the On/Off tooltip. */
    on_off_note?: string
}

export const DEFAULT_UI_TEXT: SkillsUiText = {
    app_name: 'this app',
    core_owner: 'Core team',
    shipped_owner: 'App team',
    organization: 'your organization',
    review_noun: 'review',
    subtitles: {},
}

const text = (value: unknown, fallback: string): string => (typeof value === 'string' && value.trim() ? value : fallback)

export function parseUiText(raw: unknown): SkillsUiText {
    if (typeof raw !== 'object' || raw === null) return DEFAULT_UI_TEXT
    const ui = raw as Record<string, unknown>
    const subtitles: SkillsUiText['subtitles'] = {}
    if (typeof ui.subtitles === 'object' && ui.subtitles !== null) {
        for (const tab of ['marketplace', 'core', 'personal', 'submissions'] as const) {
            const line = (ui.subtitles as Record<string, unknown>)[tab]
            if (typeof line === 'string' && line.trim()) subtitles[tab] = line
        }
    }
    return {
        app_name: text(ui.app_name, DEFAULT_UI_TEXT.app_name),
        core_owner: text(ui.core_owner, DEFAULT_UI_TEXT.core_owner),
        shipped_owner: text(ui.shipped_owner, DEFAULT_UI_TEXT.shipped_owner),
        organization: text(ui.organization, DEFAULT_UI_TEXT.organization),
        review_noun: text(ui.review_noun, DEFAULT_UI_TEXT.review_noun),
        subtitles,
        ...(typeof ui.on_off_note === 'string' && ui.on_off_note.trim() ? { on_off_note: ui.on_off_note } : {}),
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

    /** The editor's save: `SKILL.md` for a new skill, or the next revision of one, files beside it kept. */
    async save(name: string, skillMd: string): Promise<SkillDetail> {
        return (await this.request('/api/skills/personal', {
            method: 'PUT', headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ name, skill_md: skillMd }),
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

    /** The author's working copy of a company skill: a personal skill of that name. */
    async editCompany(name: string): Promise<SkillSummary> {
        return (await this.postJson('/api/skills/company/edit', { name })).json() as Promise<SkillSummary>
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
