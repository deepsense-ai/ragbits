/**
 * GeneratedFileCard — one file the agent produced: its name, size and version, a download
 * button, and its page previews when the server rendered any. Renders the `files.generated`
 * event live and the `GET /api/files` listing afterwards from the one payload shape.
 *
 * Every URL is server-relative and owner-only. In cookie mode a plain `<a download>` and `<img>`
 * work; in bearer (embedded) mode neither can carry `Authorization`, so the bytes are fetched with
 * the headers and shown or saved through an object URL — the same split the core artifact block
 * makes. A page image that fails to load says so rather than leaving a hole.
 */
import { useEffect, useState } from 'react'
import { Icon } from '@ragbits/agui-react'
import { formatSize, type GeneratedFile } from './api'

export interface AssetAccess {
    /** API origin the relative URLs resolve against. */
    baseUrl?: string
    /** Bearer headers in embedded mode; absent means the cookie carries the session. */
    headers?: Record<string, string>
}

const ABSOLUTE = /^(https?:|data:|blob:)/

export function resolveUrl(url: string, baseUrl: string | undefined): string {
    if (!baseUrl || ABSOLUTE.test(url)) return url
    return `${baseUrl.replace(/\/$/, '')}/${url.replace(/^\//, '')}`
}

async function fetchObjectUrl(url: string, headers: Record<string, string>): Promise<string> {
    const res = await fetch(url, { headers, credentials: 'include' })
    if (!res.ok) throw new Error(`asset fetch failed: ${res.status}`)
    return URL.createObjectURL(await res.blob())
}

/** An `<img>` for a private page image: a plain src in cookie mode, an object URL in bearer mode. */
export function PageImage({ url, alt, access }: { url: string; alt: string; access: AssetAccess }) {
    const resolved = resolveUrl(url, access.baseUrl)
    const authFetch = access.headers !== undefined && !ABSOLUTE.test(url)
    const [src, setSrc] = useState<string | null>(authFetch ? null : resolved)
    const [failed, setFailed] = useState(false)

    useEffect(() => {
        if (!authFetch || !access.headers) return
        let objectUrl: string | null = null
        let cancelled = false
        void fetchObjectUrl(resolved, access.headers).then(
            (created) => {
                if (cancelled) URL.revokeObjectURL(created)
                else {
                    objectUrl = created
                    setSrc(created)
                }
            },
            () => {
                if (!cancelled) setFailed(true)
            }
        )
        return () => {
            cancelled = true
            if (objectUrl) URL.revokeObjectURL(objectUrl)
        }
    }, [authFetch, resolved, access.headers])

    if (failed)
        return (
            <span className="agui-image-error" role="alert">
                preview failed to load
            </span>
        )
    if (!src) return null
    return <img src={src} alt={alt} className="agui-image agui-generated-page" onError={() => setFailed(true)} />
}

export interface GeneratedFileCardProps {
    file: GeneratedFile
    access: AssetAccess
    /** Show the page previews inline (the timeline card) or only the file line (the sidebar list). */
    showPages?: boolean
}

export function GeneratedFileCard({ file, access, showPages = true }: GeneratedFileCardProps) {
    const resolved = resolveUrl(file.downloadUrl, access.baseUrl)
    const authFetch = access.headers !== undefined
    const [failed, setFailed] = useState(false)
    const [expanded, setExpanded] = useState(false)

    async function download(): Promise<void> {
        if (!access.headers) return
        setFailed(false)
        try {
            const objectUrl = await fetchObjectUrl(resolved, access.headers)
            const link = document.createElement('a')
            link.href = objectUrl
            link.download = file.name
            document.body.appendChild(link)
            link.click()
            link.remove()
            URL.revokeObjectURL(objectUrl)
        } catch {
            setFailed(true)
        }
    }

    const pages = showPages ? file.pageUrls : []
    const visiblePages = expanded ? pages : pages.slice(0, 1)

    return (
        <div className="agui-generated-file agui-card" data-file-id={file.fileId}>
            <a
                href={resolved}
                download={file.name}
                target="_blank"
                rel="noreferrer"
                onClick={
                    authFetch
                        ? (e) => {
                              e.preventDefault()
                              void download()
                          }
                        : undefined
                }
                className="agui-artifact"
                aria-label={`Download ${file.name}`}
            >
                <span aria-hidden className="agui-artifact-icon">
                    <Icon name="download" />
                </span>
                <span className="agui-artifact-name">{file.name}</span>
                <span className="agui-artifact-type">
                    {formatSize(file.size)}
                    {file.version > 1 ? ` · v${file.version}` : ''}
                    {file.pageCount > 0 ? ` · ${file.pageCount} page${file.pageCount === 1 ? '' : 's'}` : ''}
                </span>
                {failed && (
                    <span className="agui-artifact-error" role="alert">
                        download failed
                    </span>
                )}
            </a>
            {visiblePages.length > 0 && (
                <div className="agui-generated-pages flex flex-col gap-2 px-3 pb-3">
                    {visiblePages.map((url, index) => (
                        <PageImage key={url} url={url} alt={`${file.name}, page ${index + 1}`} access={access} />
                    ))}
                    {pages.length > 1 && (
                        <button
                            type="button"
                            onClick={() => setExpanded((e) => !e)}
                            className="agui-button self-start"
                            data-variant="light"
                            data-size="sm"
                            aria-expanded={expanded}
                        >
                            {expanded ? 'Show first page only' : `Show all ${pages.length} pages`}
                        </button>
                    )}
                </div>
            )}
        </div>
    )
}
