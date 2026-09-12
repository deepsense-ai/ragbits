/**
 * The wire shape of a generated file — what the `files.generated` event carries and what
 * `GET /api/files` lists, identical on both so one card renders either — and the calls the plugin
 * makes.
 */

export interface GeneratedFile {
    fileId: string
    name: string
    mimeType: string
    size: number
    pageCount: number
    version: number
    parentId: string | null
    conversationId: string | null
    /** Server-relative: `/api/files/{id}`. Resolve against the API origin before fetching. */
    downloadUrl: string
    pageUrls: string[]
    createdAt: string | null
    metadata: Record<string, unknown>
}

/** The `files.generated` CUSTOM event name — the extension id, prefixed (ADR 0020). */
export const GENERATED_EVENT = 'files.generated'

/** Parse one payload row defensively; `null` for anything that is not a file. */
export function parseGeneratedFile(raw: unknown): GeneratedFile | null {
    if (typeof raw !== 'object' || raw === null) return null
    const value = raw as Record<string, unknown>
    if (typeof value.file_id !== 'string' || typeof value.name !== 'string') return null
    const pageUrls = Array.isArray(value.page_urls)
        ? value.page_urls.filter((u): u is string => typeof u === 'string')
        : []
    return {
        fileId: value.file_id,
        name: value.name,
        mimeType: typeof value.mime_type === 'string' ? value.mime_type : 'application/octet-stream',
        size: typeof value.size === 'number' ? value.size : 0,
        pageCount: typeof value.page_count === 'number' ? value.page_count : pageUrls.length,
        version: typeof value.version === 'number' ? value.version : 1,
        parentId: typeof value.parent_id === 'string' ? value.parent_id : null,
        conversationId: typeof value.conversation_id === 'string' ? value.conversation_id : null,
        downloadUrl: typeof value.download_url === 'string' ? value.download_url : `/api/files/${value.file_id}`,
        pageUrls,
        createdAt: typeof value.created_at === 'string' ? value.created_at : null,
        metadata:
            typeof value.metadata === 'object' && value.metadata !== null
                ? (value.metadata as Record<string, unknown>)
                : {},
    }
}

export interface FilesApiConfig {
    apiUrl: string
    authHeaders?: Record<string, string>
    onAuthError?: () => void
}

/** `GET /api/files?conversation_id=` — the caller's files of one conversation, oldest first. */
export async function listGeneratedFiles(
    config: FilesApiConfig,
    conversationId: string,
    signal?: AbortSignal
): Promise<GeneratedFile[]> {
    const response = await fetch(
        `${config.apiUrl.replace(/\/$/, '')}/api/files?${new URLSearchParams({ conversation_id: conversationId })}`,
        { credentials: 'include', headers: config.authHeaders, signal }
    )
    if (response.status === 401) {
        config.onAuthError?.()
        return []
    }
    if (!response.ok) return []
    const payload = (await response.json()) as { files?: unknown }
    if (!Array.isArray(payload.files)) return []
    return payload.files.map(parseGeneratedFile).filter((f): f is GeneratedFile => f !== null)
}

/** Kilobytes or megabytes, one decimal, the way a file card says it. */
export function formatSize(bytes: number): string {
    if (bytes < 1024) return `${bytes} B`
    if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}
