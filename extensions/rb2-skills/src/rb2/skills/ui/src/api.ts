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

export interface SkillSummary {
    namespace: 'shipped' | 'personal'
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

export interface SkillsConfig {
    personal: boolean
    format: string | null
    limits: { max_personal_skills: number; max_bundle_bytes: number; max_bundle_files: number } | null
}

/** `features.skills` — static: that personal skills exist, the format, the limits. Never a name. */
export function parseSkillsConfig(featureConfig: unknown): SkillsConfig | null {
    if (typeof featureConfig !== 'object' || featureConfig === null) return null
    const raw = featureConfig as { personal?: unknown; format?: unknown; limits?: unknown }
    if (raw.personal !== true) return null
    const limits = raw.limits as SkillsConfig['limits'] | undefined
    return {
        personal: true,
        format: typeof raw.format === 'string' ? raw.format : null,
        limits:
            limits && typeof limits === 'object'
                ? {
                      max_personal_skills: Number(limits.max_personal_skills) || 0,
                      max_bundle_bytes: Number(limits.max_bundle_bytes) || 0,
                      max_bundle_files: Number(limits.max_bundle_files) || 0,
                  }
                : null,
    }
}

/** A file picked in the browser, as the import route takes it. */
export interface UploadEntry {
    path: string
    content_base64: string
}

export class SkillsClient {
    constructor(
        private readonly apiUrl: string,
        private readonly headers: Record<string, string> | undefined,
        private readonly onAuthError: () => void
    ) {}

    private url(path: string): string {
        return `${this.apiUrl.replace(/\/$/, '')}${path}`
    }

    private async check(response: Response): Promise<Response> {
        if (response.status === 401) {
            this.onAuthError()
            throw new Error('Your session expired — sign in and try again.')
        }
        if (!response.ok) {
            const detail = await response
                .json()
                .then((body: { detail?: unknown }) => (typeof body.detail === 'string' ? body.detail : null))
                .catch(() => null)
            throw new Error(detail ?? `Request failed (${response.status}).`)
        }
        return response
    }

    async list(): Promise<SkillsListing> {
        const response = await this.check(
            await fetch(this.url('/api/skills'), { credentials: 'include', headers: this.headers })
        )
        return (await response.json()) as SkillsListing
    }

    async get(name: string, namespace?: SkillSummary['namespace']): Promise<SkillDetail> {
        const query = new URLSearchParams({ name, ...(namespace ? { namespace } : {}) })
        const response = await this.check(
            await fetch(this.url(`/api/skills/skill?${query}`), { credentials: 'include', headers: this.headers })
        )
        return (await response.json()) as SkillDetail
    }

    /** The editor's save: `SKILL.md` for a new skill, or the next revision of one, files beside it kept. */
    async save(name: string, skillMd: string): Promise<SkillDetail> {
        const response = await this.check(
            await fetch(this.url('/api/skills/personal'), {
                method: 'PUT',
                credentials: 'include',
                headers: { 'content-type': 'application/json', ...this.headers },
                body: JSON.stringify({ name, skill_md: skillMd }),
            })
        )
        return (await response.json()) as SkillDetail
    }

    async importZip(zipBase64: string, name?: string): Promise<SkillSummary> {
        return this.post({ zip_base64: zipBase64, ...(name ? { name } : {}) })
    }

    async importFiles(name: string, files: UploadEntry[]): Promise<SkillSummary> {
        return this.post({ name, files })
    }

    private async post(body: unknown): Promise<SkillSummary> {
        const response = await this.check(
            await fetch(this.url('/api/skills/import'), {
                method: 'POST',
                credentials: 'include',
                headers: { 'content-type': 'application/json', ...this.headers },
                body: JSON.stringify(body),
            })
        )
        return (await response.json()) as SkillSummary
    }

    async exportZip(name: string): Promise<Blob> {
        const response = await this.check(
            await fetch(this.url(`/api/skills/export?name=${encodeURIComponent(name)}`), {
                credentials: 'include',
                headers: this.headers,
            })
        )
        return response.blob()
    }

    async remove(name: string): Promise<void> {
        await this.check(
            await fetch(this.url(`/api/skills/personal?name=${encodeURIComponent(name)}`), {
                method: 'DELETE',
                credentials: 'include',
                headers: this.headers,
            })
        )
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

/** A fresh `SKILL.md`: the two fields everyone fills, then room for the procedure. */
export const SKILL_TEMPLATE = `---
description: What this skill is for — one line the agent reads when choosing it.
argument-hint: ""
---

## When to use it

## Steps

1.
`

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
